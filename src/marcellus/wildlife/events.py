"""SpeciesNet's second opinion on Frigate's own animal events.

Frigate's general model names animals itself (raccoon, rodent, dog, ...) and
mixes them up at night. Each finished animal event with a snapshot gets the
snapshot box classified exactly as a wildlife sighting's box is
(`sightings.box_species`), and the result is stored beside the event, never
written back to Frigate.

It is a second opinion, not a replacement. On 304 events (2026-12-03) it was
right where Frigate is weakest -- night "raccoons" that were rats, a pumpkin
tracked as a rabbit for a week -- and wrong on dogs walked past on the street
(called "cat" or "blank"). So:

- `agrees`: SpeciesNet's label is Frigate's (after mapping Frigate's label to
  the finder's rolled-up vocabulary).
- `named`: the event should go by SpeciesNet's label -- it is sure (score >=
  `NAME_MIN_SCORE`) and either agrees or Frigate's label is not one it may not
  overrule (`wildlife.event_keep_labels`). Stored as `named_label`, which is
  what the `species=` filters match (falling back to Frigate's label).

Runs inside `marcellus wildlife scan`, after the external sightings and before
the segment queue: ~20 events a day at ~2 s each.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterable
from typing import Any

import httpx

from marcellus import frigate_tls
from marcellus.config import Settings
from marcellus.wildlife.sightings import (
    DONE,
    ERROR,
    MAX_ATTEMPTS,
    NAME_MIN_SCORE,
    NO_MEDIA,
    _frame,
    box_species,
)

logger = logging.getLogger(__name__)

#: Frigate labels that differ from the finder's rolled-up vocabulary.
_FRIGATE_TO_ROLLED = {"mouse": "rodent", "rat": "rodent", "opossum": "possum"}
#: A rolled-up label too coarse to disagree with these Frigate labels.
_COMPATIBLE = {"canid": {"dog", "fox", "coyote"}}

#: Rows for events Frigate no longer has are dropped once this old.
_PRUNE_AFTER_S = 14 * 86400.0


def rolled(frigate_label: str) -> str:
    """Frigate's label in the finder's vocabulary (raccoon, rodent, possum, ...)."""
    return _FRIGATE_TO_ROLLED.get(frigate_label, frigate_label)


def opinion(
    species: dict[str, Any], frigate_label: str, *, keep_labels: Iterable[str]
) -> dict[str, Any]:
    """`species` plus how it stands against Frigate's label."""
    label = species.get("label")
    mine = rolled(frigate_label)
    animal = species.get("verdict") == "animal" and bool(label)
    agrees = animal and (label == mine or mine in _COMPATIBLE.get(str(label), ()))
    # "animal" is taxonomy's catch-all (e.g. SpeciesNet only got to "mammal"):
    # not a name, so it never replaces Frigate's more specific label.
    sure = (animal and label != "animal"
            and float(species.get("score") or 0.0) >= NAME_MIN_SCORE)
    named = sure and (agrees or frigate_label not in set(keep_labels))
    return {**species, "frigate_label": frigate_label, "agrees": agrees, "named": named}


def pending(
    conn: sqlite3.Connection, *, labels: list[str], since: float, limit: int
) -> list[sqlite3.Row]:
    """Finished animal events with a snapshot and no species yet, newest first.
    `conn` is `db.open_joined` (Frigate as main, the sidecar as `sidecar`)."""
    if not labels:
        return []
    marks = ",".join("?" * len(labels))
    return conn.execute(
        "SELECT e.id, e.camera, e.label, e.start_time, json_extract(e.data, '$.box') AS box "
        "FROM main.event e LEFT JOIN sidecar.event_species x ON x.event_id = e.id "
        f"WHERE e.label IN ({marks}) AND e.end_time IS NOT NULL AND e.has_snapshot = 1 "
        "  AND e.start_time >= ? "
        "  AND (x.event_id IS NULL OR (x.status = ? AND x.attempts < ?)) "
        "ORDER BY e.start_time DESC LIMIT ?",
        (*labels, since, ERROR, MAX_ATTEMPTS, limit),
    ).fetchall()


def _corner_box(raw: Any) -> tuple[float, float, float, float] | None:
    """Frigate's snapshot box [x, y, w, h] (relative) as corners, or None."""
    try:
        x, y, w, h = (float(v) for v in json.loads(raw))
    except (TypeError, ValueError):
        return None
    x1, y1 = max(0.0, x), max(0.0, y)
    x2, y2 = min(1.0, x + w), min(1.0, y + h)
    return (x1, y1, x2, y2) if x2 > x1 and y2 > y1 else None


def record(
    conn: sqlite3.Connection, row: sqlite3.Row, status: str, species: dict[str, Any] | None,
    *, now: float, detail: str = "",
) -> None:
    named = species["label"] if species is not None and species["named"] else None
    conn.execute(
        "INSERT INTO sidecar.event_species (event_id, camera, frigate_label, start_time, "
        "status, species_json, named_label, attempts, detail, classified_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?) "
        "ON CONFLICT(event_id) DO UPDATE SET status = excluded.status, "
        "species_json = excluded.species_json, named_label = excluded.named_label, "
        "attempts = attempts + 1, detail = excluded.detail, "
        "classified_at = excluded.classified_at",
        (row["id"], row["camera"], row["label"], row["start_time"], status,
         json.dumps(species) if species is not None else None, named, detail[:300], now),
    )
    conn.commit()


def prune(conn: sqlite3.Connection, *, now: float) -> int:
    """Drop rows for events Frigate has since deleted (retention, or by hand)."""
    cur = conn.execute(
        "DELETE FROM sidecar.event_species WHERE start_time < ? "
        "AND NOT EXISTS (SELECT 1 FROM main.event e WHERE e.id = event_species.event_id)",
        (now - _PRUNE_AFTER_S,),
    )
    conn.commit()
    return cur.rowcount


def run(
    settings: Settings,
    conn: sqlite3.Connection,
    load_models: Callable[[], Any],
    *,
    now: float,
    deadline: float,
    client_factory: Callable[[], httpx.Client] | None = None,
) -> dict[str, int]:
    """Classify pending events until done or `deadline` (monotonic). `conn`
    is `db.open_joined`."""
    cfg = settings.wildlife
    stats = {"due": 0, "done": 0, "no_media": 0, "error": 0, "pruned": 0}
    if not cfg.events:
        return stats
    stats["pruned"] = prune(conn, now=now)
    todo = pending(
        conn, labels=list(cfg.event_labels), since=now - cfg.events_lookback_d * 86400,
        limit=cfg.events_per_run,
    )
    stats["due"] = len(todo)
    if not todo:
        return stats
    models = load_models()
    make = client_factory or (
        lambda: frigate_tls.sync_client(
            verify_tls=settings.frigate.verify_tls,
            base_url=settings.frigate.base_url.rstrip("/"),
            timeout=20.0,
        )
    )
    with make() as client:
        for row in todo:
            if time.monotonic() > deadline:
                break
            try:
                status, species = classify(
                    row, client, models, reject_score=cfg.reject_score,
                    model_name=cfg.classifier_path.stem,
                    keep_labels=cfg.event_keep_labels,
                )
            except (httpx.HTTPError, OSError, ValueError) as exc:
                logger.warning("wildlife: event %s failed: %s", row["id"], exc)
                record(conn, row, ERROR, None, now=now, detail=str(exc))
                stats["error"] += 1
                continue
            record(conn, row, status, species, now=now)
            stats[status] += 1
    return stats


def classify(
    row: sqlite3.Row,
    client: httpx.Client,
    models: Any,
    *,
    reject_score: float,
    model_name: str,
    keep_labels: Iterable[str],
) -> tuple[str, dict[str, Any] | None]:
    box = _corner_box(row["box"])
    if box is None:
        return NO_MEDIA, None
    # The stored snapshot, unannotated: Frigate's `data.box` is this frame's box.
    r = client.get(
        f"/api/events/{row['id']}/snapshot.jpg",
        params={"bbox": 0, "timestamp": 0, "crop": 0},
    )
    if r.status_code == 404:
        return NO_MEDIA, None
    r.raise_for_status()
    species = box_species(_frame(r.content), box, models, reject_score=reject_score)
    species["model"] = model_name
    return DONE, opinion(species, row["label"], keep_labels=keep_labels)


def wire(species_json: str | None) -> dict[str, Any] | None:
    """The stored payload as `EventSpecies`, or None."""
    if not species_json:
        return None
    sp = json.loads(species_json)
    keys = ("verdict", "label", "score", "common_name", "common_score", "model",
            "frigate_label", "agrees", "named")
    out = {k: sp.get(k) for k in keys}
    out["candidates"] = list(sp.get("candidates") or [])
    out["top_classes"] = list(sp.get("top_classes") or [])
    return out


def for_events(conn: sqlite3.Connection, ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """`{event_id: EventSpecies}` for the classified ones among `ids`, read
    from a plain sidecar connection."""
    out: dict[str, dict[str, Any]] = {}
    ids = list(dict.fromkeys(ids))
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        for r in conn.execute(
            "SELECT event_id, species_json FROM event_species WHERE status = ? "
            f"AND event_id IN ({','.join('?' * len(chunk))})",
            (DONE, *chunk),
        ):
            w = wire(r[1])
            if w is not None:
                out[str(r[0])] = w
    return out
