"""Suggested condensed settings per camera (docs/motion-visibility-spec.md §5.4).

The app's condensed scrub takes a `level` and `min_cells`. One pair can't fit
every camera: a street keeps a few percent of frames at 2/2, a walkway full of
wind-blown trees keeps most of them. Rather than the app hard-coding camera
exceptions that go stale when the trees grow or a mask goes in, this replays
each camera's recent grids under a short ladder of settings and measures two
things per setting:

* `kept_share` -- the share of frames `/v1/condensed` would show (after the
  same noise suppression, padding and merging the route applies);
* `event_recall` -- the share of Frigate's events for the guarded labels
  (person/car/motorcycle/bicycle plus the camera's own `objects.track`) whose
  arrival still has at least one change frame.

The suggestion is the most sensitive setting that keeps at most
`change.suggest_target_share` of frames without dropping recall below
`change.suggest_min_recall` of the default's (2/2) recall. When none gets
that low, the one keeping the fewest frames at that recall.

It is computed by the change pass, one stale camera per run, and stored in
`noise_suggestions`. Nothing is suggested until the camera has
`change.noise_window_d` days of rollup (the noise baseline the replay leans
on) and `change.suggest_min_events` events in the replay window.
"""

from __future__ import annotations

import bisect
import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from marcellus import db
from marcellus.analysis import mask_proposals as mp
from marcellus.config import Settings
from marcellus.scrub import change, condensed
from marcellus.scrub.change_pass import read_blob

logger = logging.getLogger(__name__)

#: (level, min_cells), most sensitive first. The first is /v1/condensed's default.
LADDER: tuple[tuple[int, int], ...] = (
    (2, 2), (2, 4), (3, 2), (2, 8), (3, 4), (3, 8), (3, 16),
)

#: An event counts as seen when a change frame falls in
#: [start - BEFORE, min(end, start + AFTER)] -- its arrival, not its whole
#: life: a parked car's hour-long event would otherwise always be "seen".
EVENT_BEFORE_S = 5.0
EVENT_AFTER_S = 30.0

#: /v1/condensed's defaults; the replay measures what the app would get.
PAD_S = 3.0
MERGE_GAP_S = 10.0

# Reasons a suggestion was chosen (`reason`) or withheld (`status`).
TARGET_MET = "target_met"
FEWEST_KEPT = "fewest_kept"
READY = "ready"
NEEDS_HISTORY = "needs_history"
TOO_FEW_EVENTS = "too_few_events"
NO_GRIDS = "no_grids"
ERROR = "error"


@dataclass(frozen=True)
class Trial:
    level: int
    min_cells: int
    kept_share: float
    event_recall: float | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "min_cells": self.min_cells,
            "kept_share": round(self.kept_share, 4),
            "event_recall": None if self.event_recall is None else round(self.event_recall, 4),
        }


def choose(trials: list[Trial], *, target_share: float, min_recall: float) -> tuple[Trial, str]:
    """Pick from `trials` (ladder order, the first being the default). Pure.

    Recall is judged against the default's: some arrivals show no change even
    at 2/2 (an object detected while already standing still), and a setting
    should only answer for the arrivals it loses, not those."""
    base = trials[0].event_recall or 0.0
    holding = [t for t in trials if (t.event_recall or 0.0) >= min_recall * base]
    for t in holding:
        if t.kept_share <= target_share:
            return t, TARGET_MET
    return min(holding, key=lambda t: t.kept_share), FEWEST_KEPT


@dataclass
class _Replay:
    #: Per gridded frame: time, whether it had a usable grid, and the cell
    #: count at each ladder level under that level's (noise-reduced) mask.
    ts: list[float]
    ok: list[bool]
    cells: dict[int, list[int]]


def _replay(
    conn: sqlite3.Connection,
    cache_dir: Path,
    camera: str,
    interval_s: float,
    start: float,
    end: float,
    noise: dict[int, condensed.NoiseMap | None],
    noise_max_share: float,
) -> _Replay:
    """One read of the window, each frame's grid unpacked once."""
    levels = sorted(noise)
    out = _Replay([], [], {lv: [] for lv in levels})
    masks: dict[tuple[int, int], dict[tuple[int, bool], int]] = {}
    rows = conn.execute(
        "SELECT start_ts, count, grid_w, grid_h, path FROM change_sheets "
        "WHERE camera = ? AND interval_s = ? AND start_ts < ? "
        "AND start_ts + count * interval_s > ? ORDER BY start_ts",
        (camera, interval_s, end, start),
    ).fetchall()
    for row in rows:
        gw, gh = row["grid_w"], row["grid_h"]
        m = masks.get((gw, gh))
        if m is None:
            m = {}
            for lv in levels:
                nm = noise[lv]
                for night in (False, True):
                    drop: set[int] = set()
                    if nm is not None and (nm.grid_w, nm.grid_h) == (gw, gh):
                        drop = nm.noisy("night" if night else "day", noise_max_share)
                    m[(lv, night)] = change.low_bits_mask(
                        [i for i in range(gw * gh) if i not in drop]
                    )
            masks[(gw, gh)] = m
        try:
            data = read_blob(cache_dir / row["path"])
        except (OSError, EOFError):
            continue
        size = change.record_size(gw, gh)
        head = change.RECORD_HEAD_SIZE
        n_rec = min(row["count"], change.header(data)[3])
        for i in range(n_rec):
            t = row["start_ts"] + i * interval_s
            if t + interval_s <= start or t >= end:
                continue
            off = change.HEADER_SIZE + i * size
            status_byte, score = data[off], data[off + 1]
            out.ts.append(t)
            ok = status_byte & 0x03 == change.STATUS_OK
            out.ok.append(ok)
            bits = None
            night = bool(status_byte & change.NIGHT_BIT)
            for lv in levels:
                n = 0
                if ok and score >= lv:
                    if bits is None:
                        bits = int.from_bytes(data[off + head : off + size], "little")
                    n = change.cells_at_level(bits, lv, m[(lv, night)])
                out.cells[lv].append(n)
    return out


def _events(
    frigate: sqlite3.Connection, camera: str, labels: set[str], start: float, end: float
) -> list[tuple[float, float]]:
    """(from, to) arrival windows of finished events for `labels`."""
    marks = ",".join("?" * len(labels))
    rows = frigate.execute(
        f"SELECT start_time, end_time FROM event WHERE camera = ? AND label IN ({marks}) "
        "AND start_time >= ? AND start_time < ? AND end_time IS NOT NULL",
        (camera, *sorted(labels), start, end),
    ).fetchall()
    return [
        (s - EVENT_BEFORE_S, min(e, s + EVENT_AFTER_S)) for s, e in rows if e >= s
    ]


def _trial(
    rep: _Replay, level: int, min_cells: int, interval_s: float,
    start: float, end: float, events: list[tuple[float, float]],
) -> Trial:
    counts = rep.cells[level]
    frames = []
    change_ts = []
    for t, ok, n in zip(rep.ts, rep.ok, counts, strict=True):
        if not ok:
            frames.append(condensed.Frame(t, condensed.UNKNOWN))
        elif n >= min_cells:
            frames.append(condensed.Frame(t, condensed.CHANGE, level))
            change_ts.append(t)
        else:
            frames.append(condensed.Frame(t, condensed.STATIC))
    runs = condensed.build_runs(
        frames, start, end, interval_s, pad_s=PAD_S, merge_gap_s=MERGE_GAP_S
    )
    kept = sum(r.get("frames", 0) for r in runs)
    graded = [t for t, ok in zip(rep.ts, rep.ok, strict=True) if ok]
    seen = judged = 0
    for a, b in events:
        lo = bisect.bisect_left(graded, a - interval_s)
        if lo >= len(graded) or graded[lo] > b:
            continue  # no grid covers its arrival: can't judge it
        judged += 1
        j = bisect.bisect_left(change_ts, a - interval_s)
        if j < len(change_ts) and change_ts[j] <= b:
            seen += 1
    return Trial(
        level=level,
        min_cells=min_cells,
        kept_share=kept / len(frames) if frames else 0.0,
        event_recall=seen / judged if judged else None,
    )


def _history_start(conn: sqlite3.Connection, camera: str, interval_s: float) -> float | None:
    row = conn.execute(
        "SELECT MIN(hour_ts) FROM change_rollup WHERE camera = ? AND interval_s = ?",
        (camera, interval_s),
    ).fetchone()
    return row[0] if row else None


def finest_interval(conn: sqlite3.Connection, camera: str) -> float | None:
    """The finest tier with a rollup: what `/v1/motion/{camera}/noise` defaults to."""
    row = conn.execute(
        "SELECT interval_s FROM change_rollup WHERE camera = ? ORDER BY interval_s LIMIT 1",
        (camera,),
    ).fetchone()
    return float(row[0]) if row else None


def compute(
    settings: Settings,
    conn: sqlite3.Connection,
    frigate: sqlite3.Connection,
    camera: str,
    *,
    now: float,
) -> dict[str, Any]:
    """The stored payload for one camera: `status`, and when ready the chosen
    setting, the reason, and every trial."""
    cfg = settings.change
    iv = finest_interval(conn, camera)
    base: dict[str, Any] = {"computed_at": now, "window_h": cfg.suggest_window_h}
    if iv is None:
        return {**base, "status": NO_GRIDS, "interval": None}
    base["interval"] = iv
    since = _history_start(conn, camera, iv)
    history_d = (now - since) / 86400 if since is not None else 0.0
    base["history_d"] = round(history_d, 2)
    if history_d < cfg.noise_window_d:
        return {**base, "status": NEEDS_HISTORY}
    start, end = now - cfg.suggest_window_h * 3600, now
    ladder = [(lv, mc) for lv, mc in LADDER if lv <= len(cfg.levels)]
    levels = sorted({lv for lv, _ in ladder})
    noise = {
        lv: condensed.noise_map(conn, camera, iv, lv, window_d=cfg.noise_window_d, now=now)
        for lv in levels
    }
    rep = _replay(conn, Path(settings.scrub.cache_dir), camera, iv, start, end,
                  noise, cfg.noise_max_share)
    if not rep.ts:
        return {**base, "status": NO_GRIDS}
    cam_cfg = mp.camera_config(settings.frigate.config_path, camera)
    labels = set(mp.CORE_GUARD_LABELS) | set(settings.tuning.extra_guard_labels)
    if cam_cfg is not None:
        labels |= set(cam_cfg.explicit_track)
    events = _events(frigate, camera, labels, start, end)
    trials = [_trial(rep, lv, mc, iv, start, end, events) for lv, mc in ladder]
    judged = _judged(rep, events, iv)
    base["events"] = judged
    base["trials"] = [t.as_dict() for t in trials]
    if judged < cfg.suggest_min_events:
        return {**base, "status": TOO_FEW_EVENTS}
    pick, reason = choose(
        trials, target_share=cfg.suggest_target_share, min_recall=cfg.suggest_min_recall
    )
    return {**base, "status": READY, "reason": reason, **pick.as_dict()}


def _judged(rep: _Replay, events: list[tuple[float, float]], interval_s: float) -> int:
    graded = [t for t, ok in zip(rep.ts, rep.ok, strict=True) if ok]
    n = 0
    for a, b in events:
        lo = bisect.bisect_left(graded, a - interval_s)
        if lo < len(graded) and graded[lo] <= b:
            n += 1
    return n


def store(conn: sqlite3.Connection, camera: str, payload: dict[str, Any]) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO noise_suggestions (camera, computed_at, payload) VALUES (?, ?, ?)",
        (camera, payload["computed_at"], json.dumps(payload)),
    )
    conn.commit()


def load(conn: sqlite3.Connection, camera: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT payload FROM noise_suggestions WHERE camera = ?", (camera,)
    ).fetchone()
    return json.loads(row[0]) if row else None


def refresh_one(
    settings: Settings,
    conn: sqlite3.Connection,
    *,
    cameras: list[str] | None = None,
    now: float | None = None,
) -> str | None:
    """Recompute the stalest camera whose suggestion is older than
    `change.suggest_every_h` (or missing). Returns the camera, or None."""
    now = now if now is not None else time.time()
    have = {
        r[0]: r[1] for r in conn.execute("SELECT camera, computed_at FROM noise_suggestions")
    }
    known = [
        str(r[0]) for r in conn.execute("SELECT DISTINCT camera FROM change_sheets ORDER BY camera")
        if not cameras or r[0] in cameras
    ]
    stale = [c for c in known if now - have.get(c, 0.0) >= settings.change.suggest_every_h * 3600]
    if not stale:
        return None
    camera = min(stale, key=lambda c: have.get(c, 0.0))
    try:
        frigate = db.open_frigate_ro(settings.frigate.db_path)
    except (sqlite3.Error, db.FrigateDBMissingError) as exc:
        logger.warning("suggest: frigate.db unavailable: %s", exc)
        return None
    try:
        payload = compute(settings, conn, frigate, camera, now=now)
    except sqlite3.Error as exc:
        # Stored, so a broken camera waits `suggest_every_h` like the rest
        # instead of costing every run a few seconds.
        logger.warning("suggest: %s failed: %s", camera, exc)
        payload = {"computed_at": now, "status": ERROR}
    finally:
        frigate.close()
    store(conn, camera, payload)
    return camera
