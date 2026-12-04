"""Species for external sources' animal sightings (Bernardo).

Bernardo runs MegaDetector on the device, which says "animal" and nothing
more. Each of its animal boxes comes with the still it was drawn on, so the
finder's own SpeciesNet can name it: fetch the still, classify the box crop,
roll the top-k up with `taxonomy.decide` exactly as the finder does for
Frigate segments, and keep the best animal box as the sighting's species.

Runs inside `marcellus wildlife scan` (its own low-priority, memory-capped
process) before the segment queue -- a handful of sightings a day, a second
or two each. Results live in `external_species`, apart from the journal row,
so the source's re-polls (which rewrite `sighting_json`) never lose them.
"""

from __future__ import annotations

import io
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from marcellus.config import Settings
from marcellus.wildlife import taxonomy
from marcellus.wildlife.engine import Detection, Frame

logger = logging.getLogger(__name__)

DONE = "done"
NO_MEDIA = "no_media"
ERROR = "error"
#: An `error` row is retried on later runs up to this many attempts.
MAX_ATTEMPTS = 3
#: A rolled-up label at or above this summed probability names the subject.
NAME_MIN_SCORE = 0.5


@dataclass(frozen=True)
class Pending:
    source_id: str
    native_key: str
    #: (index into the sighting's boxes, upstream still path, normalised box)
    boxes: list[tuple[int, str, tuple[float, float, float, float]]]


def pending(conn: sqlite3.Connection, *, since: float, limit: int) -> list[Pending]:
    """Final animal sightings with boxed stills and no species yet, newest first."""
    rows = conn.execute(
        "SELECT s.source_id, s.native_key, s.sighting_json FROM external_sightings s "
        "LEFT JOIN external_species x "
        "  ON x.source_id = s.source_id AND x.native_key = s.native_key "
        "WHERE s.subject = 'animal' AND s.final = 1 AND s.start_time >= ? "
        "  AND (x.source_id IS NULL OR (x.status = ? AND x.attempts < ?)) "
        "ORDER BY s.start_time DESC LIMIT ?",
        (since, ERROR, MAX_ATTEMPTS, limit),
    ).fetchall()
    out = []
    for r in rows:
        d = json.loads(r["sighting_json"])
        boxes = [
            (i, str(b["still"]), (float(b["box"][0]), float(b["box"][1]),
                                  float(b["box"][2]), float(b["box"][3])))
            for i, b in enumerate(d.get("boxes") or ())
            if b.get("still") and b.get("label") == "animal"
        ]
        out.append(Pending(r["source_id"], r["native_key"], boxes))
    return out


def _frame(jpeg: bytes) -> Frame:
    """Decode a still the way a viewer shows it. Bernardo stores the IR
    camera's stills unrotated with EXIF Orientation 3 (mounted 180°), and its
    boxes are relative to the *displayed* image -- skipping the transpose
    crops the opposite corner of the frame."""
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(jpeg)) as im:
        rgb = ImageOps.exif_transpose(im).convert("RGB")
    return Frame(pts=0.0, width=rgb.width, height=rgb.height, rgb=rgb.tobytes())


def box_species(
    frame: Frame, box: tuple[float, float, float, float], models: Any, *, reject_score: float
) -> dict[str, Any]:
    """SpeciesNet on one normalised corner box, rolled up the finder's way."""
    (top,) = models.classify(frame, [Detection(*box, score=1.0)])
    v = taxonomy.decide(top, reject_score=reject_score)
    rolled, raw = taxonomy.candidates(top)
    return {
        "verdict": v.verdict,
        "label": v.suggestion if v.verdict == "animal" else None,
        "score": v.suggestion_score,
        "common_name": v.top_class,
        "common_score": v.top_score,
        "candidates": [{"label": k, "score": sc} for k, sc in rolled],
        "top_classes": [{"name": k, "score": sc} for k, sc in raw],
    }


def classify(
    p: Pending,
    fetch: Callable[[str], bytes | None],
    models: Any,
    *,
    reject_score: float,
    model_name: str,
) -> tuple[str, dict[str, Any] | None]:
    """(status, species payload) for one sighting. `fetch` returns a still's
    bytes, or None when the source no longer has it."""
    per_box: list[dict[str, Any]] = []
    frames: dict[str, Frame | None] = {}
    for index, path, box in p.boxes:
        if path not in frames:
            data = fetch(path)
            frames[path] = _frame(data) if data else None
        frame = frames[path]
        if frame is None:
            continue
        per_box.append(
            {"index": index, **box_species(frame, box, models, reject_score=reject_score)}
        )
    if not per_box:
        return NO_MEDIA, None
    animals = [b for b in per_box if b["verdict"] == "animal"]
    best = max(animals, key=lambda b: b["score"]) if animals else per_box[0]
    return DONE, {
        "verdict": best["verdict"],
        "label": best["label"],
        "score": best["score"],
        "common_name": best["common_name"],
        "common_score": best["common_score"],
        "candidates": best["candidates"],
        "top_classes": best["top_classes"],
        "model": model_name,
        "boxes": per_box,
    }


def record(
    conn: sqlite3.Connection, p: Pending, status: str, species: dict[str, Any] | None,
    *, now: float, detail: str = "",
) -> None:
    conn.execute(
        "INSERT INTO external_species "
        "(source_id, native_key, status, species_json, attempts, detail, classified_at) "
        "VALUES (?, ?, ?, ?, 1, ?, ?) "
        "ON CONFLICT(source_id, native_key) DO UPDATE SET status = excluded.status, "
        "species_json = excluded.species_json, attempts = attempts + 1, "
        "detail = excluded.detail, classified_at = excluded.classified_at",
        (p.source_id, p.native_key, status,
         json.dumps(species) if species is not None else None, detail[:300], now),
    )
    conn.commit()


def run(
    settings: Settings,
    conn: sqlite3.Connection,
    load_models: Callable[[], Any],
    *,
    now: float,
    deadline: float,
    client_factory: Callable[[str, float], httpx.Client] | None = None,
) -> dict[str, int]:
    """Classify pending sightings until done or `deadline` (monotonic)."""
    cfg = settings.wildlife
    stats = {"due": 0, "done": 0, "no_media": 0, "error": 0}
    if not cfg.sightings:
        return stats
    sources = {s.id: s for s in settings.external_sources.sources if s.enabled}
    todo = [
        p for p in pending(conn, since=now - cfg.sightings_lookback_d * 86400,
                           limit=cfg.sightings_per_run)
        if p.source_id in sources
    ]
    stats["due"] = len(todo)
    if not todo:
        return stats
    models = load_models()
    make = client_factory or (lambda base, timeout: httpx.Client(base_url=base, timeout=timeout))
    clients: dict[str, httpx.Client] = {}
    try:
        for p in todo:
            if time.monotonic() > deadline:
                break
            src = sources[p.source_id]
            client = clients.get(src.id)
            if client is None:
                client = clients[src.id] = make(src.base_url.rstrip("/"), src.request_timeout_s)

            def fetch(path: str, client: httpx.Client = client) -> bytes | None:
                r = client.get(path)
                if r.status_code == 404:
                    return None
                r.raise_for_status()
                return r.content

            try:
                status, species = classify(
                    p, fetch, models, reject_score=cfg.reject_score,
                    model_name=cfg.classifier_path.stem,
                )
            except (httpx.HTTPError, OSError, ValueError) as exc:
                logger.warning("wildlife: sighting %s:%s failed: %s",
                               p.source_id, p.native_key, exc)
                record(conn, p, ERROR, None, now=now, detail=str(exc))
                stats["error"] += 1
                continue
            record(conn, p, status, species, now=now)
            stats[status] += 1
    finally:
        for c in clients.values():
            c.close()
    return stats
