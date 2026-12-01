"""Condensed timeline over change grids (docs/motion-visibility-spec.md §4.3, §5.3).

Turns a camera's per-frame change records into runs that tile a window
exactly: `change` (every frame worth showing), `static` (one representative
frame) and `unknown` (no grid -- not generated, a recording gap, a frame with no
basis, a whole-frame brightness jump). `unknown` is never folded into `static`:
"nothing moved" and "we don't know" must not look alike.

Reading is the route's job (`scan`); run building (`build_runs`) is pure.
"""

from __future__ import annotations

import math
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from marcellus.scrub import change
from marcellus.scrub.change_pass import _from_le, read_blob

CHANGE = "change"
STATIC = "static"
UNKNOWN = "unknown"
#: A static frame shown because it pads or bridges change (internal only).
_PAD = "pad"
_SHOWN = (CHANGE, _PAD)

#: A regime needs at least this many frames in the rollup window before its
#: noise map is trusted; below it nothing is suppressed for that regime.
MIN_NOISE_BASELINE_FRAMES = 1000


@dataclass(frozen=True)
class Frame:
    t: float
    kind: str
    peak: int = 0


def region_cells(
    regions: Sequence[tuple[float, float, float, float]], gw: int, gh: int
) -> set[int]:
    """Grid cells overlapping any of the normalised (x, y, w, h) rectangles."""
    cells: set[int] = set()
    for x, y, w, h in regions:
        c0, r0 = max(0, math.floor(x * gw)), max(0, math.floor(y * gh))
        c1 = min(gw - 1, math.ceil((x + w) * gw) - 1)
        r1 = min(gh - 1, math.ceil((y + h) * gh) - 1)
        for r in range(r0, r1 + 1):
            for c in range(c0, c1 + 1):
                cells.add(r * gw + c)
    return cells


@dataclass(frozen=True)
class NoiseMap:
    grid_w: int
    grid_h: int
    level: int
    #: regime -> (frames in the window, per-cell share of frames at >= level)
    regimes: dict[str, tuple[int, list[float]]]

    def noisy(self, regime: str, max_share: float) -> set[int]:
        frames, shares = self.regimes.get(regime, (0, []))
        if frames < MIN_NOISE_BASELINE_FRAMES:
            return set()
        return {i for i, s in enumerate(shares) if s > max_share}


def noise_map(
    conn: sqlite3.Connection,
    camera: str,
    interval_s: float,
    level: int,
    *,
    window_d: int,
    now: float | None = None,
) -> NoiseMap | None:
    """Per-regime change share per cell over the trailing window, from
    `change_rollup`. None when the camera has no rollup at this interval."""
    now = now if now is not None else time.time()
    rows = conn.execute(
        "SELECT regime, grid_w, grid_h, levels, frames, counts FROM change_rollup "
        "WHERE camera = ? AND interval_s = ? AND hour_ts >= ? ORDER BY hour_ts DESC",
        (camera, interval_s, now - window_d * 86400),
    ).fetchall()
    if not rows:
        return None
    gw, gh, levels = rows[0]["grid_w"], rows[0]["grid_h"], rows[0]["levels"]
    level = max(1, min(level, levels))
    n = gw * gh
    acc: dict[str, tuple[int, list[int]]] = {}
    for r in rows:
        if (r["grid_w"], r["grid_h"], r["levels"]) != (gw, gh, levels):
            continue  # an older geometry (config change); the newest wins
        counts = _from_le(r["counts"])
        frames, sums = acc.get(r["regime"], (0, [0] * n))
        base = (level - 1) * n
        for i in range(n):
            sums[i] += counts[base + i]
        acc[r["regime"]] = (frames + r["frames"], sums)
    return NoiseMap(
        grid_w=gw,
        grid_h=gh,
        level=level,
        regimes={
            reg: (frames, [s / frames if frames else 0.0 for s in sums])
            for reg, (frames, sums) in acc.items()
        },
    )


def choose_interval(
    conn: sqlite3.Connection, camera: str, start: float, end: float
) -> float | None:
    """The finest tier whose change coverage of the window is at least 90% of
    the best-covered tier's (1 s inside its retention, 5 s beyond it)."""
    rows = conn.execute(
        "SELECT interval_s, SUM(MIN(start_ts + count * interval_s, ?) - MAX(start_ts, ?)) "
        "AS covered FROM change_sheets WHERE camera = ? AND start_ts < ? "
        "AND start_ts + count * interval_s > ? GROUP BY interval_s",
        (end, start, camera, end, start),
    ).fetchall()
    cover = {r["interval_s"]: r["covered"] or 0.0 for r in rows}
    if not cover or max(cover.values()) <= 0:
        return None
    best = max(cover.values())
    return float(min(iv for iv, c in cover.items() if c >= 0.9 * best))


@dataclass(frozen=True)
class ScanResult:
    frames: list[Frame]
    grid_w: int
    grid_h: int


def scan(
    conn: sqlite3.Connection,
    cache_dir: Path,
    camera: str,
    interval_s: float,
    start: float,
    end: float,
    *,
    level: int,
    min_cells: int,
    regions: Sequence[tuple[float, float, float, float]] = (),
    noise: NoiseMap | None = None,
    noise_max_share: float = 0.10,
    exclude_cells: set[int] | frozenset[int] = frozenset(),
) -> tuple[ScanResult, dict[str, int]]:
    """Classify every recorded frame of `interval_s` overlapping [start, end).
    Returns the frames and, per regime, how many noisy cells were left out."""
    rows = conn.execute(
        "SELECT start_ts, count, grid_w, grid_h, path FROM change_sheets "
        "WHERE camera = ? AND interval_s = ? AND start_ts < ? "
        "AND start_ts + count * interval_s > ? ORDER BY start_ts",
        (camera, interval_s, end, start),
    ).fetchall()
    frames: list[Frame] = []
    masks: dict[tuple[int, int], dict[bool, int]] = {}
    ignored: dict[str, int] = {}
    gw = gh = 0
    for row in rows:
        gw, gh = row["grid_w"], row["grid_h"]
        m = masks.get((gw, gh))
        if m is None:
            allowed = set(region_cells(regions, gw, gh)) if regions else set(range(gw * gh))
            m = {}
            for night in (False, True):
                regime = "night" if night else "day"
                drop: set[int] = set()
                if noise is not None and (noise.grid_w, noise.grid_h) == (gw, gh):
                    drop = noise.noisy(regime, noise_max_share) & allowed
                ignored[regime] = len(drop)
                m[night] = change.low_bits_mask(sorted(allowed - drop - set(exclude_cells)))
            masks[(gw, gh)] = m
        try:
            data = read_blob(cache_dir / row["path"])
        except (OSError, EOFError):
            continue  # pruned between query and read: those frames stay unknown
        # Inlined `change.iter_packed`: the grid is only turned into an int
        # for frames whose score can reach `level` -- most frames can't.
        size = change.record_size(gw, gh)
        head = change.RECORD_HEAD_SIZE
        n_rec = min(row["count"], change.header(data)[3])
        t0 = row["start_ts"]
        for i in range(n_rec):
            t = t0 + i * interval_s
            if t + interval_s <= start or t >= end:
                continue
            off = change.HEADER_SIZE + i * size
            status_byte, score = data[off], data[off + 1]
            if status_byte & 0x03 != change.STATUS_OK:
                frames.append(Frame(t, UNKNOWN))
                continue
            if score < level:
                frames.append(Frame(t, STATIC))
                continue
            mask = m[bool(status_byte & change.NIGHT_BIT)]
            bits = int.from_bytes(data[off + head : off + size], "little")
            if change.cells_at_level(bits, level, mask) < min_cells:
                frames.append(Frame(t, STATIC))
                continue
            peak = level
            for lv in range(3, level, -1):
                if change.cells_at_level(bits, lv, mask):
                    peak = lv
                    break
            frames.append(Frame(t, CHANGE, peak))
    return ScanResult(frames, gw, gh), ignored


def build_runs(
    frames: Sequence[Frame],
    start: float,
    end: float,
    interval_s: float,
    *,
    pad_s: float,
    merge_gap_s: float,
) -> list[dict[str, Any]]:
    """Runs tiling [start, end) exactly. Each frame covers [t, t + interval).

    Linear in the number of frames (a 48 h window at 1 s is ~170k of them):
    padding is two sweeps, merging and coalescing one each.
    """
    frames = sorted(frames, key=lambda f: f.t)
    n = len(frames)
    ts = [f.t for f in frames]
    orig = [f.kind for f in frames]
    kinds = list(orig)
    eps = interval_s / 2
    # brk[i]: frame i does not directly follow frame i - 1 on the tier grid.
    brk = [True] + [abs(ts[i] - ts[i - 1] - interval_s) >= eps for i in range(1, n)]
    reach = pad_s + 1e-9

    # Pad: static frames within pad_s of a change frame show too, never across
    # a gap or an unknown frame. Anchors are the original change frames only.
    last: float | None = None
    for i in range(n):
        if brk[i] or orig[i] == UNKNOWN:
            last = None
        if orig[i] == CHANGE:
            last = ts[i]
        elif orig[i] == STATIC and last is not None and ts[i] - last <= reach:
            kinds[i] = _PAD
    nxt: float | None = None
    for i in range(n - 1, -1, -1):
        if orig[i] == UNKNOWN:
            nxt = None
        if orig[i] == CHANGE:
            nxt = ts[i]
        elif orig[i] == STATIC and nxt is not None and nxt - ts[i] <= reach:
            kinds[i] = _PAD
        if brk[i]:
            nxt = None

    # Merge: a short static stretch between two change stretches joins them.
    i = 0
    while i < n:
        if kinds[i] != STATIC:
            i += 1
            continue
        j = i
        while j + 1 < n and kinds[j + 1] == STATIC and not brk[j + 1]:
            j += 1
        before = i > 0 and not brk[i] and kinds[i - 1] in _SHOWN
        after = j + 1 < n and not brk[j + 1] and kinds[j + 1] in _SHOWN
        if before and after and (j - i + 1) * interval_s < merge_gap_s:
            for k in range(i, j + 1):
                kinds[k] = _PAD
        i = j + 1

    runs: list[dict[str, Any]] = []

    def emit(kind: str, a: float, b: float, **extra: Any) -> None:
        a, b = max(a, start), min(b, end)
        if b <= a:
            return
        prev = runs[-1] if runs else None
        if prev is not None and prev["kind"] == kind == UNKNOWN and abs(prev["end"] - a) < 1e-9:
            prev["end"] = b
            return
        runs.append({"kind": kind, "start": a, "end": b, **extra})

    effective = [CHANGE if k in _SHOWN else k for k in kinds]
    cursor = start
    i = 0
    while i < n:
        kind = effective[i]
        j = i
        while j + 1 < n and effective[j + 1] == kind and not brk[j + 1]:
            j += 1
        a, b = ts[i], ts[j] + interval_s
        if a > cursor + 1e-9:
            emit(UNKNOWN, cursor, a)
        if kind == CHANGE:
            peak = max(f.peak for f in frames[i : j + 1])
            emit(CHANGE, a, b, peak=peak, frames=j - i + 1)
        elif kind == STATIC:
            emit(STATIC, a, b, frame=ts[i])
        else:
            emit(UNKNOWN, a, b)
        cursor = max(cursor, b)
        i = j + 1
    if cursor < end - 1e-9:
        emit(UNKNOWN, cursor, end)
    return runs
