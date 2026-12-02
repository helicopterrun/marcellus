"""The change-grid pass (docs/motion-visibility-spec.md §3.2-§3.3).

Runs as its own process (`marcellus scrub change`, every minute from
contrib/marcellus-change.timer), never inside the generator's tick: the
generator already fills its tick on a contended box, and this work is
optional. It only reads what the generator published:

* every sheet (latest version) of a decode tier whose `.chg` blob covers fewer
  cells than the sheet, newest first, until the run budget is spent;
* for each, the cells not yet covered are cropped from the published sheet
  image, compared with the cell before them, and appended to the blob;
* the same records are added to the hourly `change_rollup`.

A sheet's cell 0 compares against the previous sheet's last cell only when the
two are contiguous on the tier grid; otherwise it is `STATUS_NO_BASIS` -- and
stays so, since records are never rewritten (that is what lets every version
of a sheet serve the first `count` records of one blob).
"""

from __future__ import annotations

import gzip
import logging
import os
import sqlite3
import sys
import tempfile
import time
from array import array
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from marcellus import db
from marcellus.config import Settings
from marcellus.scrub import change, grid

logger = logging.getLogger(__name__)

CHANGE_DIRNAME = ".change"
LOCK_NAME = ".change.lock"
_TMP_PREFIX = ".chg-"
_TMP_MAX_AGE_S = 3600.0
#: uint16 counters in the rollup saturate rather than wrap.
_U16_MAX = 0xFFFF

_PENDING_SQL = """
SELECT s.camera, s.start_ts, s.interval_s, s.cols, s.rows, s.cell_w, s.cell_h,
       s.count, s.path,
       COALESCE(c.count, 0) AS have, c.grid_w AS have_w, c.grid_h AS have_h
FROM scrub_sheets s
JOIN (
    SELECT camera, start_ts, interval_s, MAX(count) AS mc
    FROM scrub_sheets GROUP BY camera, start_ts, interval_s
) m ON m.camera = s.camera AND m.start_ts = s.start_ts
   AND m.interval_s = s.interval_s AND m.mc = s.count
LEFT JOIN change_sheets c
    ON c.camera = s.camera AND c.start_ts = s.start_ts AND c.interval_s = s.interval_s
WHERE COALESCE(c.count, 0) < s.count
ORDER BY s.start_ts DESC
"""


def change_rel_path(camera: str, interval_s: float, start_ts: float) -> str:
    """Blob path under scrub.cache_dir: one per sheet, beside the sheets.

    Stored gzipped: most frames are all-zero grids, so a blob compresses
    6-50x (measured 2026-12-01), and it can be served as-is with
    `Content-Encoding: gzip`.
    """
    return f"{camera}/{interval_s:g}/{CHANGE_DIRNAME}/{grid.fmt_time(start_ts)}.chg.gz"


def read_blob(path: Path) -> bytes:
    """The raw (uncompressed) blob at `path`."""
    return gzip.decompress(path.read_bytes())


def params_from(settings: Settings) -> change.ChangeParams:
    c = settings.change
    return change.ChangeParams(
        grid_w=c.grid_w,
        levels=tuple(c.levels),
        min_fraction=c.min_fraction,
        global_jump_ratio=c.global_jump_ratio,
    )


@dataclass
class PassStats:
    sheets: int = 0
    frames: int = 0
    missing_sheet_files: int = 0
    errors: int = 0
    pending_after: int = 0
    deadline_hit: bool = False
    pruned: dict[str, int] = field(default_factory=dict)
    suggested: str | None = None
    elapsed_s: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "sheets": self.sheets,
            "frames": self.frames,
            "missing_sheet_files": self.missing_sheet_files,
            "errors": self.errors,
            "pending_after": self.pending_after,
            "deadline_hit": self.deadline_hit,
            "pruned": self.pruned,
            "suggested": self.suggested,
            "elapsed_s": round(self.elapsed_s, 2),
        }


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=_TMP_PREFIX)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _previous_last_cell(
    conn: sqlite3.Connection,
    cache_dir: Path,
    row: sqlite3.Row,
    grid_w: int,
    grid_h: int,
    params: change.ChangeParams,
) -> change.Prepared | None:
    """The cell just before this sheet's cell 0, if one exists contiguously on
    the tier grid at the same geometry; else None (cell 0 has no basis)."""
    interval = row["interval_s"]
    prev = conn.execute(
        "SELECT start_ts, cols, cell_w, cell_h, MAX(count) AS count, path FROM scrub_sheets "
        "WHERE camera = ? AND interval_s = ? AND start_ts < ? "
        "GROUP BY start_ts ORDER BY start_ts DESC LIMIT 1",
        (row["camera"], interval, row["start_ts"]),
    ).fetchone()
    if prev is None or (prev["cell_w"], prev["cell_h"]) != (row["cell_w"], row["cell_h"]):
        return None
    last_t = prev["start_ts"] + (prev["count"] - 1) * interval
    if abs(row["start_ts"] - (last_t + interval)) > interval / 2:
        return None
    try:
        for _, im in change.sheet_cells(
            cache_dir / prev["path"], cols=prev["cols"], cell_w=prev["cell_w"],
            cell_h=prev["cell_h"], indices=[prev["count"] - 1],
        ):
            return change.prepare(im, grid_w, grid_h, params)
    except FileNotFoundError:
        return None
    return None


@dataclass
class _Acc:
    frames: int = 0
    global_frames: int = 0
    nobasis_frames: int = 0
    counts: array[int] = field(default_factory=lambda: array("H"))


def _accumulate(
    records: list[change.Record],
    *,
    start_ts: float,
    first_idx: int,
    interval_s: float,
    n_cells: int,
    levels: int,
) -> dict[tuple[float, str], _Acc]:
    acc: dict[tuple[float, str], _Acc] = {}
    for k, r in enumerate(records):
        t = start_ts + (first_idx + k) * interval_s
        key = (t - (t % 3600), "night" if r.night else "day")
        a = acc.get(key)
        if a is None:
            a = acc[key] = _Acc(counts=array("H", bytes(2 * n_cells * levels)))
        if r.status == change.STATUS_OK:
            a.frames += 1
            if r.hot:
                for i, v in enumerate(r.cells):
                    for lv in range(v):
                        j = lv * n_cells + i
                        if a.counts[j] < _U16_MAX:
                            a.counts[j] += 1
        elif r.status == change.STATUS_GLOBAL_CHANGE:
            a.global_frames += 1
        else:
            a.nobasis_frames += 1
    return acc


def _le(counts: array[int]) -> bytes:
    if sys.byteorder == "big":
        counts = array("H", counts)
        counts.byteswap()
    return counts.tobytes()


def _from_le(blob: bytes) -> array[int]:
    a = array("H")
    a.frombytes(blob)
    if sys.byteorder == "big":
        a.byteswap()
    return a


def _merge_rollup(
    conn: sqlite3.Connection,
    camera: str,
    interval_s: float,
    grid_w: int,
    grid_h: int,
    levels: int,
    acc: dict[tuple[float, str], _Acc],
) -> None:
    for (hour, regime), a in acc.items():
        old = conn.execute(
            "SELECT grid_w, grid_h, levels, frames, global_frames, nobasis_frames, counts "
            "FROM change_rollup WHERE camera = ? AND hour_ts = ? AND interval_s = ? AND regime = ?",
            (camera, hour, interval_s, regime),
        ).fetchone()
        if old is not None and (old["grid_w"], old["grid_h"], old["levels"]) == (
            grid_w, grid_h, levels,
        ):
            prev = _from_le(old["counts"])
            for i, v in enumerate(prev):
                a.counts[i] = min(_U16_MAX, a.counts[i] + v)
            a.frames += old["frames"]
            a.global_frames += old["global_frames"]
            a.nobasis_frames += old["nobasis_frames"]
        # A geometry change (config edit) restarts the hour rather than mixing grids.
        conn.execute(
            "INSERT OR REPLACE INTO change_rollup (camera, hour_ts, interval_s, regime, "
            "grid_w, grid_h, levels, frames, global_frames, nobasis_frames, counts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (camera, hour, interval_s, regime, grid_w, grid_h, levels,
             a.frames, a.global_frames, a.nobasis_frames, _le(a.counts)),
        )


def _process_sheet(
    conn: sqlite3.Connection,
    settings: Settings,
    params: change.ChangeParams,
    row: sqlite3.Row,
) -> int:
    """Extend one sheet's blob to the sheet's count. Returns frames added."""
    cache_dir = settings.scrub.cache_dir
    grid_w, grid_h = change.grid_shape(row["cell_w"], row["cell_h"], params.grid_w)
    levels = len(params.levels)
    rel = change_rel_path(row["camera"], row["interval_s"], row["start_ts"])
    path = cache_dir / rel

    have = int(row["have"])
    existing: bytes | None = None
    if have:
        try:
            existing = read_blob(path)
            gw, gh, lv, n, _ = change.header(existing)
            if (gw, gh, lv) != (grid_w, grid_h, levels) or n < have:
                existing = None
        except (OSError, ValueError, EOFError):
            existing = None
        if existing is None:
            have = 0  # geometry changed or blob lost: start the sheet over
        else:
            existing = change.truncate(existing, have)

    count = int(row["count"])
    prev: change.Prepared | None = None
    if have == 0:
        prev = _previous_last_cell(conn, cache_dir, row, grid_w, grid_h, params)
    records: list[change.Record] = []
    for idx, im in change.sheet_cells(
        cache_dir / row["path"], cols=row["cols"], cell_w=row["cell_w"], cell_h=row["cell_h"],
        indices=range(max(have - 1, 0), count),
    ):
        cur = change.prepare(im, grid_w, grid_h, params)
        if idx >= have:
            records.append(change.compare(prev, cur, params))
        prev = cur

    blob = change.append(existing, records, grid_w, grid_h, levels)
    _write_atomic(path, gzip.compress(blob, compresslevel=6, mtime=0))
    conn.execute(
        "INSERT OR REPLACE INTO change_sheets "
        "(camera, start_ts, interval_s, count, grid_w, grid_h, path, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (row["camera"], row["start_ts"], row["interval_s"], have + len(records),
         grid_w, grid_h, rel, time.time()),
    )
    _merge_rollup(
        conn, row["camera"], row["interval_s"], grid_w, grid_h, levels,
        _accumulate(records, start_ts=row["start_ts"], first_idx=have,
                    interval_s=row["interval_s"], n_cells=grid_w * grid_h, levels=levels),
    )
    conn.commit()
    return len(records)


def prune_change(
    conn: sqlite3.Connection, cache_dir: Path, *, now: float, rollup_retention_days: int
) -> dict[str, int]:
    """Drop blobs whose sheet is gone (generator retention/drop), rollup hours
    past retention, and stale temp files from interrupted writes."""
    orphans = conn.execute(
        "SELECT camera, start_ts, interval_s, path FROM change_sheets c WHERE NOT EXISTS ("
        "SELECT 1 FROM scrub_sheets s WHERE s.camera = c.camera AND s.start_ts = c.start_ts "
        "AND s.interval_s = c.interval_s)"
    ).fetchall()
    conn.executemany(
        "DELETE FROM change_sheets WHERE camera = ? AND start_ts = ? AND interval_s = ?",
        [(r["camera"], r["start_ts"], r["interval_s"]) for r in orphans],
    )
    cur = conn.execute(
        "DELETE FROM change_rollup WHERE hour_ts < ?", (now - rollup_retention_days * 86400,)
    )
    conn.commit()
    blobs = 0
    for r in orphans:
        try:
            (cache_dir / r["path"]).unlink()
            blobs += 1
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("change: could not delete %s: %s", r["path"], exc)
    tmp = 0
    for p in cache_dir.glob(f"*/*/{CHANGE_DIRNAME}/{_TMP_PREFIX}*"):
        try:
            if now - p.stat().st_mtime > _TMP_MAX_AGE_S:
                p.unlink()
                tmp += 1
        except OSError:
            pass
    return {"orphan_blobs": len(orphans), "blobs_deleted": blobs,
            "rollup_rows": cur.rowcount, "tmp_deleted": tmp}


def run_change_pass(
    settings: Settings,
    *,
    cameras: list[str] | None = None,
    budget_s: float | None = None,
    now: float | None = None,
) -> PassStats:
    """One run: prune, then extend blobs newest-first until the budget is spent."""
    started = time.monotonic()
    deadline = started + (budget_s if budget_s is not None else settings.change.run_budget_s)
    now = now if now is not None else time.time()
    params = params_from(settings)
    derived = set(settings.scrub.derived_intervals_s)
    stats = PassStats()
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        stats.pruned = prune_change(
            conn, settings.scrub.cache_dir, now=now,
            rollup_retention_days=settings.change.rollup_retention_days,
        )
        rows = [
            r for r in conn.execute(_PENDING_SQL).fetchall()
            if r["interval_s"] not in derived and (not cameras or r["camera"] in cameras)
        ]
        for i, row in enumerate(rows):
            if time.monotonic() >= deadline:
                stats.deadline_hit = True
                stats.pending_after = len(rows) - i
                break
            try:
                stats.frames += _process_sheet(conn, settings, params, row)
                stats.sheets += 1
            except FileNotFoundError:
                # The version this row names was superseded and swept between
                # the query and the read; the next run sees the newer row.
                stats.missing_sheet_files += 1
            except (OSError, ValueError, sqlite3.Error) as exc:
                conn.rollback()
                stats.errors += 1
                logger.warning(
                    "change: %s %gs sheet %s failed: %s",
                    row["camera"], row["interval_s"], grid.fmt_time(row["start_ts"]), exc,
                )
        # After the grids, deadline or not: one camera, a few seconds, daily.
        from marcellus.scrub import suggest

        try:
            stats.suggested = suggest.refresh_one(settings, conn, cameras=cameras, now=now)
        except Exception:  # never let the suggestion cost the grids' run
            logger.exception("change: suggestion refresh failed")
    finally:
        conn.close()
    stats.elapsed_s = time.monotonic() - started
    return stats
