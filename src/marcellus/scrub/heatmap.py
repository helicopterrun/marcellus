"""Frigate's own per-segment motion heatmaps, bucketed (motion visibility spec §4.4).

Frigate 0.18 stores `recordings.motion_heatmap`: for each recording segment
(~10 s), a sparse JSON map of a 16x16 grid over the detect frame,
`{"<row*16+col>": n}`, where `n` counts the motion boxes overlapping that cell
during the segment (capped at 255 per segment). NULL when nothing moved --
and on every segment recorded before the 0.18 upgrade, which is why the
response carries `heatmap_since`. Frigate 0.17 has no such column at all.

This is the coarse fallback for spans the change grids don't cover (older than
the scrub cache, or a camera not generated): one value per segment, 16x16, and
post-mask -- a masked area never shows motion here.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

GRID = 16
#: A segment is assigned to the bucket holding its midpoint; Frigate segments
#: run ~10 s, so a finer scale would only spread single segments over buckets.
MIN_SCALE_S = 10.0
MAX_BUCKETS = 2000
#: Longest window one request may cover. Measured 2026-12-01: bucketing the
#: busiest camera (~200 cells x ~8,600 segments a day) costs ~0.9 s per day in
#: pure Python, a typical camera ~0.2 s.
MAX_SPAN_S = 86400.0
#: Segments can start before the window and still reach into it.
SEGMENT_LOOKBACK_S = 300.0


def has_heatmap_column(conn: sqlite3.Connection) -> bool:
    """True on Frigate 0.18+ (the column exists), False on 0.17."""
    return any(r[1] == "motion_heatmap" for r in conn.execute("PRAGMA table_info(recordings)"))


_SUPPORT_TTL_S = 3600.0
_support_cache: dict[str, tuple[float, bool]] = {}


def supported(frigate_db_path: Any) -> bool:
    """`has_heatmap_column` for the configured `frigate.db`, cached for an
    hour (it changes only when Frigate is upgraded). Blocking: call it off the
    event loop."""
    from marcellus import db

    key = str(frigate_db_path)
    hit = _support_cache.get(key)
    now = time.monotonic()
    if hit is not None and now - hit[0] < _SUPPORT_TTL_S:
        return hit[1]
    try:
        conn = db.open_frigate_ro(frigate_db_path)
        try:
            ok = has_heatmap_column(conn)
        finally:
            conn.close()
    except sqlite3.Error:
        ok = False
    _support_cache[key] = (now, ok)
    return ok


def heatmap_since(conn: sqlite3.Connection, camera: str) -> float | None:
    """Start of the camera's oldest segment that has a heatmap."""
    row = conn.execute(
        "SELECT MIN(start_time) FROM recordings WHERE camera = ? AND motion_heatmap IS NOT NULL",
        (camera,),
    ).fetchone()
    return float(row[0]) if row and row[0] is not None else None


@dataclass(frozen=True)
class Segment:
    start: float
    end: float
    #: Frigate's JSON text as stored (None = no motion / no heatmap). Parsed
    #: by `bucket`, straight into the bucket's sums.
    raw: str | None


class Overrun(RuntimeError):
    """`bucket` passed its deadline (the read is bounded like `/v1/motion`'s)."""


def read_segments(
    conn: sqlite3.Connection, camera: str, start: float, end: float
) -> list[Segment]:
    rows = conn.execute(
        "SELECT start_time, duration, motion_heatmap FROM recordings "
        "WHERE camera = ? AND start_time >= ? AND start_time < ? ORDER BY start_time",
        (camera, start - SEGMENT_LOOKBACK_S, end),
    ).fetchall()
    out: list[Segment] = []
    for seg_start, duration, raw in rows:
        if seg_start is None or duration is None:
            continue
        seg_start, duration = float(seg_start), float(duration)
        if not duration > 0 or math.isinf(duration):
            continue
        if seg_start + duration <= start:
            continue
        out.append(Segment(seg_start, seg_start + duration, raw or None))
    return out


_VALID_KEYS = frozenset(str(i) for i in range(GRID * GRID))


def bucket(
    segments: list[Segment],
    start: float,
    end: float,
    scale: float,
    *,
    deadline: float | None = None,
) -> list[dict[str, Any]]:
    """One entry per `scale`-second bucket covering [start, end).

    `cells` sums the heatmaps of segments whose midpoint falls in the bucket
    (sparse, string keys like Frigate's own); `recorded` is the fraction of
    the bucket's in-window seconds covered by any segment (overlaps merged),
    so "nothing moved" (`recorded` 1, no cells) differs from "not recorded".

    The hot loop sums Frigate's string keys as they come and validates them
    once per bucket at the end: a busy camera has ~200 cells per segment and
    ~8,600 segments a day, so per-cell parsing dominated (measured 2026-12-01).
    `deadline` is a `time.monotonic()` instant; past it, `Overrun`.
    """
    n = math.ceil((end - start) / scale)
    sums: list[dict[str, Any]] = [{} for _ in range(n)]
    seg_count = [0] * n
    covered = [0.0] * n
    loads = json.loads
    # Merge overlapping segments for `recorded`.
    spans: list[list[float]] = []
    for k, s in enumerate(segments):
        if deadline is not None and k % 256 == 0 and time.monotonic() > deadline:
            raise Overrun(f"heatmap bucketing passed its deadline after {k} segments")
        mid = (s.start + s.end) / 2
        if start <= mid < end:
            i = int((mid - start) // scale)
            seg_count[i] += 1
            if s.raw:
                try:
                    parsed = loads(s.raw)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    acc = sums[i]
                    get = acc.get
                    for c, v in parsed.items():
                        acc[c] = get(c, 0) + v
        a, b = max(s.start, start), min(s.end, end)
        if b <= a:
            continue
        if spans and a <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], b)
        else:
            spans.append([a, b])
    for a, b in spans:
        i = int((a - start) // scale)
        while i < n and a < b:
            edge = min(b, start + (i + 1) * scale)
            covered[i] += edge - a
            a = edge
            i += 1
    out = []
    for i in range(n):
        b0 = start + i * scale
        width = min(scale, end - b0)
        cells = {
            c: v for c, v in sums[i].items()
            if c in _VALID_KEYS and isinstance(v, int) and not isinstance(v, bool) and v > 0
        }
        out.append({
            "start": b0,
            "segments": seg_count[i],
            "recorded": round(min(1.0, covered[i] / width), 4) if width > 0 else 0.0,
            "cells": dict(sorted(cells.items(), key=lambda kv: int(kv[0]))),
        })
    return out
