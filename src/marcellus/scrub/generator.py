"""Continuous scrub-cache generator orchestration (§5).

Ties together: recording enumeration from `frigate.db`, path mapping (§8.2),
GOP-driven sampling (§5.2), cell assignment with gap/drift splitting
(grid.py), tiling (tiling.py), and persistence to the two sidecar tables
(db.py). Designed to be driven either by the continuous ~60s in-process
asyncio task (server.py lifespan, §5.4a) or the `fsc scrub` CLI (§5.7).

Everything on disk lives under `scrub.cache_dir`, including the per-segment
extraction scratch (`.work/`) and the per-sheet cell store (`.cells/`). Both
used to escape it: extraction staged frames in the system temp dir and left
every frame it didn't use behind, and the cell store was never swept at all --
about a gigabyte a day per camera at 1 fps, on the filesystem §8.3 goes out of
its way to keep free. Keeping the scratch inside `cache_dir` also guarantees
the cell writes are same-filesystem hardlinks; across a device boundary they
failed with EXDEV and were silently swallowed, leaving black sheets.
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import logging
import os
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image

from marcellus import db
from marcellus.analysis import clock_offset
from marcellus.config import ScrubSection, Settings
from marcellus.scrub import ffmpeg_io, grid, tiling
from marcellus.scrub.live_tap import LiveTap
from marcellus.scrub.mapping import map_recording_path
from marcellus.scrub.stats import CycleStats

logger = logging.getLogger(__name__)

#: Busy wait for the generation cycle's connection. The cycle runs on its own
#: thread and event loop (`server.run_in_worker_loop`), so waiting out another
#: writer's commit costs only this cycle's time; failing instead throws away the
#: camera's decode work for the tick. The request-path default stays at 3 s.
SCRUB_BUSY_TIMEOUT_MS = 10_000


def _camera_failed(
    conn: sqlite3.Connection, what: str, camera: str, totals: dict[str, dict[str, Any]]
) -> None:
    """A per-camera pass raised: free the shared connection, log, carry on.

    The rollback is what keeps one failure from becoming the rest of the cycle's
    (`db.rollback_quietly`); a busy lock logs one line, anything else its
    traceback. Call from inside the `except` block.
    """
    db.rollback_quietly(conn)
    db.log_db_failure(logger, "scrub: %s failed for camera %s", what, camera)
    totals[camera]["error"] = True

# GOP-vs-interval tolerance for choosing keyframe-only decode over full-decode
# fps fallback (§5.2): if the measured GOP is within this factor of the target
# interval, keyframe skipping alone gives a close-enough native cadence to
# rely on cell-assignment's own drift check to catch anything that slips.
_GOP_TOLERANCE = 1.3

#: Slack on top of one tick within which the live tap counts as holding a
#: camera's live edge (frames wait up to a tick to be fed, plus one keyframe
#: held back by the burst filter and the detect->record shift).
_TAP_TRUST_S = 10.0

#: How far behind the live edge's resume point remembered segments are kept.
_FED_RETAIN_S = 300.0

#: How long an aged-tier span that decimated to nothing stays skipped. Keeps
#: nearly all of the saving (a dead span is retried 4x a day, not 4,000x)
#: while capping anything wrongly marked dead at hours rather than until the
#: next restart.
_DEAD_SPAN_TTL_S = 6 * 3600.0

#: Consecutive hardware-decode failures (each recovered by a software retry)
#: after which hwaccel is disabled for that camera for the rest of the process.
_HW_DISABLE_AFTER = 3

_WORK_DIRNAME = ".work"
_CELLS_DIRNAME = ".cells"


@dataclass
class _FedSegments:
    """Recordings a live-edge decode has already fed to the tier in full, with
    their `end_time` (path -> end_time).

    `consumed_through` (#112) skips a segment once its end is within one interval
    of the last stored frame, but that is an inequality on a float: prod showed
    margins of +0.000/+0.001 s that landed on the wrong side every tick, and
    cameras whose keyframes are unevenly spaced (last stored keyframe 8.0 s into a
    10.001 s segment) whose newest segment always ends past the criterion. Both
    re-decoded the same segment every tick for nothing. Remembering the exact
    segments that were fed completely settles it without any arithmetic.

    In memory only: a restart empties it, costing at most one extra decode per
    camera.
    """

    ends: dict[str, float] = field(default_factory=dict)
    #: The tier's `generated_through` when `ends` was last used. If it goes
    #: backwards or vanishes, the tier's data was dropped (retention, a manual
    #: `drop_intervals`) and what we remember having fed no longer exists.
    seen_through: float | None = None


@dataclass
class SourceProfile:
    """Generator state that outlives a single cycle.

    Mostly what we've measured about each camera's stream -- keyframe spacing
    and display shape -- probed once per camera per process rather than per
    segment or per cycle, since neither changes unless the camera is
    reconfigured and re-probing every cycle cost two ffprobe calls per camera
    against an ~80s cycle.

    Also carries `backfill_cursor` and `live_edge_cursor`, which are scheduler
    state rather than a stream property: each is the camera the next cycle's
    backfill (resp. live-edge) pass starts from, and they live here because
    this is already the object the generation loop keeps between cycles.
    `decimation_cursor` is the same thing for Pass 3.
    """

    gop_s: dict[str, float]
    aspect: dict[str, float]
    backfill_cursor: int
    live_edge_cursor: int
    decimation_cursor: int
    stats: CycleStats
    canvas_cache: tiling.CanvasCache
    fed_segments: dict[tuple[str, float], _FedSegments]
    dead_aged_spans: dict[str, dict[tuple[float, float], float]]
    cache_sizing_logged: bool
    hw_failures: dict[str, int]
    hwaccel_disabled: set[str]
    live_tap: LiveTap | None

    def __init__(self, live_tap: LiveTap | None = None) -> None:
        self.gop_s = {}
        self.aspect = {}
        self.backfill_cursor = 0
        self.live_edge_cursor = 0
        self.decimation_cursor = 0
        # In-progress sheet canvases (capacity set from `scrub.canvas_cache_sheets`
        # by each writer, so the profile needn't know the settings). Lives here
        # because it must outlive a cycle to be of any use.
        self.canvas_cache = tiling.CanvasCache(0)
        # camera -> {aged-tier span: monotonic time marked} for spans that
        # decimated to nothing with time to spare and no read error (no sheet
        # rows, sheet files gone, or no cell on the aged grid). Old recent-tier
        # data doesn't come back, so `generate_aged_tier` skips them for
        # `_DEAD_SPAN_TTL_S` rather than re-trying them at the head of every
        # cycle's budget. Per-process: a restart re-learns them in a cycle or two.
        self.dead_aged_spans = {}
        # (camera, tier interval) -> segments the live edge has fed completely.
        self.fed_segments = {}
        self.cache_sizing_logged = False
        # camera -> consecutive hardware-decode failures that a software retry
        # then recovered; at `_HW_DISABLE_AFTER` hwaccel is off for THAT camera
        # for the process. Per camera because decode support is per stream: one
        # source the driver can't handle (bernardo-day's Constrained Baseline
        # H.264 fails "Failed to sync surface" on iHD) used to switch every
        # other camera back to software decode within seconds of each start.
        self.hw_failures = {}
        self.hwaccel_disabled = set()
        # Restream readers feeding the live edge (#219), owned by whoever
        # created them (the generation loop); None = recordings only.
        self.live_tap = live_tap
        # Reset by `generate_cycle`; lives here because every generation entry
        # point already takes the profile.
        self.stats = CycleStats()


def _cells_dir(cache_dir: Path, camera: str, interval_s: float, sheet_start: float) -> Path:
    """Per-sheet cell store.

    The sheet start must be rendered losslessly (`grid.fmt_time`, not `%g`):
    at six significant digits every epoch second within the same ~11-day window
    formats to the same string, so *every* sheet of a camera+interval shared one
    directory. Cells are named by their index within a sheet, so sheet N+1's
    cell 000 collided with sheet N's, `_persist_cells` skipped it as already
    present, and the new sheet published the previous sheet's frames.
    """
    return (
        cache_dir
        / camera
        / f"{interval_s:g}"
        / _CELLS_DIRNAME
        / grid.fmt_time(sheet_start)
    )


def _work_root(cache_dir: Path) -> Path:
    work = cache_dir / _WORK_DIRNAME
    work.mkdir(parents=True, exist_ok=True)
    return work


def hwaccel_input_args(
    scrub: ScrubSection, profile: SourceProfile, camera: str = ""
) -> list[str]:
    """ffmpeg input options for hardware decode, or [] when it is off (not
    configured, or disabled for `camera` in this process after repeated
    failures)."""
    if scrub.hwaccel == "none" or camera in profile.hwaccel_disabled:
        return []
    return ["-hwaccel", scrub.hwaccel, "-hwaccel_device", scrub.hwaccel_device]


def _clear_dir(work_dir: Path) -> None:
    for child in work_dir.iterdir():
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


async def _sample_segment(
    seg_path: Path,
    seg_start: float,
    interval_s: float,
    gop_s: float,
    sem: asyncio.Semaphore,
    work_dir: Path,
    *,
    cell_w: int,
    cell_h: int,
    stats: CycleStats | None = None,
    scrub: ScrubSection | None = None,
    profile: SourceProfile | None = None,
    camera: str = "",
) -> list[grid.Frame]:
    """Extract frames from one segment into `work_dir`, returning achieved
    (timestamp, path) pairs. Chooses keyframe-only decode when GOP ~= interval,
    else the full-decode fps fallback (§5.2).

    With hwaccel configured (`scrub` and `profile` given), a hardware decode that
    fails with `FfmpegError` is retried once in software; see `hwaccel_input_args`
    and `_HW_DISABLE_AFTER`.

    The caller owns `work_dir` and deletes it once the frames have been either
    accepted into the cell store or discarded, so nothing survives the cycle.
    """

    async def _extract(hw_args: list[str]) -> list[grid.Frame]:
        # Only passed when set, so extractors without the parameter still work.
        extra: dict[str, Any] = {"hwaccel_args": hw_args} if hw_args else {}
        if gop_s <= interval_s * _GOP_TOLERANCE:
            extracted = await ffmpeg_io.extract_keyframes_with_pts(
                seg_path, work_dir, cell_w=cell_w, cell_h=cell_h, **extra
            )
            frames = [
                grid.Frame(timestamp=seg_start + pts, path=str(path))
                for pts, path in extracted
            ]
            # Keyframes are only guaranteed to be no *sparser* than the GOP, so
            # a tier whose interval is several GOPs wide gets several frames per
            # cell. Thin them to the target cadence here rather than handing
            # colliding frames to cell assignment, which can only respond by
            # splitting the bucket.
            return grid.decimate_to_grid(frames, interval_s)
        jpgs = await ffmpeg_io.extract_fps(
            seg_path, work_dir, interval_s, cell_w=cell_w, cell_h=cell_h, **extra
        )
        return [
            grid.Frame(timestamp=seg_start + i * interval_s, path=str(jpgs[i]))
            for i in range(len(jpgs))
        ]

    async with sem:
        spawned = time.monotonic()
        if stats is not None:
            stats.extraction_started(spawned)
        try:
            hw_args = (
                hwaccel_input_args(scrub, profile, camera)
                if scrub is not None and profile is not None else []
            )
            if not hw_args:
                return await _extract([])
            assert profile is not None
            try:
                frames = await _extract(hw_args)
            except ffmpeg_io.FfmpegInterrupted:
                raise
            except ffmpeg_io.FfmpegError as hw_exc:
                logger.warning(
                    "scrub: hardware decode failed for %s, retrying in software: %s",
                    seg_path, hw_exc,
                )
                # Partial JPEGs from the failed run must not reach the retry.
                await asyncio.to_thread(_clear_dir, work_dir)
                frames = await _extract([])  # failure here: genuine, propagates
                if stats is not None:
                    stats.ffmpeg_hw_fallbacks += 1
                failures = profile.hw_failures.get(camera, 0) + 1
                profile.hw_failures[camera] = failures
                if failures >= _HW_DISABLE_AFTER and camera not in profile.hwaccel_disabled:
                    profile.hwaccel_disabled.add(camera)
                    logger.error(
                        "scrub: hardware decode failed %d times in a row for %s; "
                        "disabling hwaccel for that camera until the process restarts",
                        failures, camera or "<unknown>",
                    )
                return frames
            profile.hw_failures[camera] = 0
            return frames
        finally:
            if stats is not None:
                stats.ffmpeg_spawns += 1
                stats.segments_decoded += 1
                stats.ffmpeg_s += time.monotonic() - spawned
                stats.extraction_finished(time.monotonic())


def _publish_sheet_version(
    cache_dir: Path,
    camera: str,
    interval_s: float,
    sheet_start: float,
    count: int,
    cols: int,
    rows: int,
    cell_w: int,
    cell_h: int,
    fmt: str,
    stats: CycleStats | None = None,
    canvas_cache: tiling.CanvasCache | None = None,
) -> tuple[str, int] | None:
    """Tile the current cell files for this sheet and atomically publish a new
    immutable version (URL includes `count`, §4.3). Returns the on-disk
    relative path stored in scrub_sheets.path and the count actually published,
    or None when there is nothing to publish.

    **The published count is measured from the cell store, never taken from the
    caller**, and the whole grid is scanned rather than the caller's `count`,
    which is only what this pass happened to touch. The tiler composes onto a
    black canvas and places each cell at its own index, so any index inside the
    declared count without a file on disk renders as a black frame -- and the
    count is what tells the client that cell is covered. Deriving the count from
    assignment indices instead meant a cell whose file was never stored (a link
    failure, a segment lost between assignment and persistence) was advertised as
    real imagery and served as black pixels, with nothing in the index saying so.

    Scanning the full grid rather than `count` is what makes a hole recoverable.
    A pass that fills only the missing cell touches one index, so a caller-bounded
    scan would stop one past the hole and never look at the cells beyond it --
    real imagery, already decoded and stored, stranded until retention deleted it.
    Reading the store itself means the sheet extends over everything contiguous
    the moment the hole is filled, at no decode cost.

    Truncating to the contiguous run keeps the sheet consistent with the bucket
    contract it inherits: cell k is `sheet_start + k * interval_s`, which is only
    true while the cells are contiguous from zero. Cells past a hole are kept on
    disk, not discarded.

    With `canvas_cache`, the sheet's canvas is kept in memory between flushes and
    only cells new or changed since the last one are decoded (`tiling.CanvasCache`).
    The generator publishes one sheet from one place at a time, and the cache
    serialises per sheet regardless. A sheet published full is evicted: its cell
    store is dropped right after, so nothing will grow it again.
    """
    cells_dir = _cells_dir(cache_dir, camera, interval_s, sheet_start)
    cells: list[tiling.Cell] = []
    for i in range(cols * rows):
        p = cells_dir / f"{i:03d}.jpg"
        if not p.exists():
            break
        cells.append((i, p))
    published = len(cells)
    if published == 0:
        return None
    if published < count:
        logger.warning(
            "scrub: %s %gs sheet %s has no cell %03d -- publishing %d of %d cells rather than "
            "padding the rest black and claiming them",
            camera, interval_s, grid.fmt_time(sheet_start), published, published, count,
        )
    count = published

    rel = grid.sheet_rel_path(camera, interval_s, sheet_start, count, grid.ext_for_format(fmt))
    out_path = cache_dir / rel
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=out_path.parent, prefix=".publish-")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        tile = tiling.tile_sheet_webp if fmt == "webp" else tiling.tile_sheet
        key: tiling.CanvasKey = (
            camera, interval_s, sheet_start, cols, rows, cell_w, cell_h, fmt
        )
        decoded = tile(
            cells, cols=cols, rows=rows, cell_w=cell_w, cell_h=cell_h, out_path=tmp,
            cache=canvas_cache, cache_key=key,
        )
        if canvas_cache is not None and count >= cols * rows:
            canvas_cache.evict(key)
        if stats is not None:
            stats.pil_decodes += decoded
            stats.pil_sheet_encodes += 1
        os.replace(tmp, out_path)  # atomic publish (mirrors wildlife.py)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return rel, count


def _persist_cells(
    cache_dir: Path, camera: str, interval_s: float, sheet_start: float,
    assignments: list[grid.Assignment],
) -> None:
    cells = _cells_dir(cache_dir, camera, interval_s, sheet_start)
    cells.mkdir(parents=True, exist_ok=True)
    for a in assignments:
        dst = cells / f"{a.idx:03d}.jpg"
        if dst.exists():
            continue
        # Link rather than move: one decode now feeds several tiers, and two of
        # them can pick the same frame for their respective grids. Moving it
        # into the first tier's store left the second with a vanished source, a
        # logged failure and a black cell. The scratch dir lives under
        # `cache_dir` (`_work_root`), so this is a same-filesystem link and the
        # caller's TemporaryDirectory still reclaims the original.
        try:
            os.link(a.path, dst)
        except OSError:
            try:
                shutil.copyfile(a.path, dst)
            except OSError as exc:
                # Never silent: a failure here is a cell the sheet will render
                # black, and it used to be swallowed whole.
                logger.warning("scrub: could not store cell %s -> %s: %s", a.path, dst, exc)


def _commit(conn: sqlite3.Connection, stats: CycleStats | None) -> None:
    """`conn.commit()`, counted in the cycle's stats (count and wall time)."""
    started = time.monotonic()
    conn.commit()
    if stats is not None:
        stats.db_commits += 1
        stats.db_commit_s += time.monotonic() - started


def _retire_overclaiming_sheets(
    conn: sqlite3.Connection,
    cache_dir: Path,
    camera: str,
    interval_s: float,
    sheet_start: float,
    kept_count: int,
    stats: CycleStats | None = None,
) -> None:
    """Delete already-published versions of this sheet that claim more cells
    than the cell store can back.

    §4.3 keeps superseded versions servable forever, and that is still true of
    every version published from real imagery. This removes only versions whose
    count was inflated by the pre-fix publish path -- they advertise cells that
    render black. It has to happen here rather than being left to age out,
    because `db.list_scrub_sheets` picks the *highest* count as a sheet's current
    version: leaving a 45-cell claim in the table would keep it at the head of
    the index no matter how honest the version published beside it.
    """
    rows = conn.execute(
        "SELECT path FROM scrub_sheets "
        "WHERE camera = ? AND interval_s = ? AND start_ts = ? AND count > ?",
        (camera, interval_s, sheet_start, kept_count),
    ).fetchall()
    if not rows:
        return
    conn.execute(
        "DELETE FROM scrub_sheets "
        "WHERE camera = ? AND interval_s = ? AND start_ts = ? AND count > ?",
        (camera, interval_s, sheet_start, kept_count),
    )
    _commit(conn, stats)
    for row in rows:
        with contextlib.suppress(OSError):
            (cache_dir / row["path"]).unlink()


def _drop_cells_dir(cache_dir: Path, camera: str, interval_s: float, sheet_start: float) -> None:
    """Discard a sheet's cell store once it can never be re-tiled."""
    shutil.rmtree(_cells_dir(cache_dir, camera, interval_s, sheet_start), ignore_errors=True)


def _prune_cell_dirs(cache_dir: Path, camera: str | None, cutoff: float, span_cells: int) -> int:
    """Drop cell stores whose sheet ended before `cutoff`.

    Walked from disk rather than from the DB because a cell store outlives the
    row that produced it (rows are deleted first, then their files).

    Also removes now-empty `.cells`/interval/camera parent directories left
    behind once their last sheet dir is gone. `_prune_cell_dirs` runs after
    `prune()` has already unlinked the published sheet files for `cutoff`, so
    by the time this walk finishes an interval/camera dir with nothing left
    really is done, not mid-generation. `os.rmdir` on a directory that still
    has content (a racing generator wrote a new sheet, or the dir predates
    `_CELLS_DIRNAME`) raises OSError, which is suppressed -- leaving it alone
    is the correct outcome there.
    """
    if not cache_dir.is_dir():
        return 0
    removed = 0
    cam_dirs = (
        [cache_dir / camera]
        if camera
        else [d for d in cache_dir.iterdir() if d.is_dir() and not d.name.startswith(".")]
    )
    for cam_dir in cam_dirs:
        if not cam_dir.is_dir():
            continue
        for interval_dir in cam_dir.iterdir():
            if not interval_dir.is_dir():
                continue
            try:
                interval_s = float(interval_dir.name)
            except ValueError:
                continue
            cells_root = interval_dir / _CELLS_DIRNAME
            if cells_root.is_dir():
                for sheet_dir in cells_root.iterdir():
                    try:
                        sheet_start = float(sheet_dir.name)
                    except ValueError:
                        continue
                    if sheet_start + span_cells * interval_s < cutoff:
                        shutil.rmtree(sheet_dir, ignore_errors=True)
                        removed += 1
                with contextlib.suppress(OSError):
                    cells_root.rmdir()
            with contextlib.suppress(OSError):
                interval_dir.rmdir()
        with contextlib.suppress(OSError):
            cam_dir.rmdir()
    return removed


def _unlink_reporting_failures(path: Path, failures: list[tuple[Path, OSError]]) -> bool:
    """Unlink `path`; already-gone is success, any other `OSError` is recorded
    in `failures` (path + error) for the caller to summarize in one log line
    rather than the old blanket `contextlib.suppress(OSError)`, which made a
    permissions/EBUSY problem indistinguishable from a normal race with
    another prune run.
    """
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        failures.append((path, exc))
        return False
    return True


def _log_unlink_failures(context: str, failures: list[tuple[Path, OSError]]) -> None:
    if failures:
        first_path, first_err = failures[0]
        logger.warning(
            "scrub: %s: %d unlink failures, first: %s: %s",
            context, len(failures), first_path, first_err,
        )


_PUBLISH_TMP_MAX_AGE_S = 3600.0


def _reap_orphaned_publish_temp(cache_dir: Path, *, now: float, max_age_s: float) -> int:
    """Unlink `.publish-*` temp files left behind by a hard kill between
    `tempfile.mkstemp` and the `os.replace` that publishes it (see
    `_publish_sheet_version`). Nothing else ever cleans these up, so an
    unattended deployment that takes an OOM kill or a power loss mid-publish
    leaks one forever. Only files older than `max_age_s` are touched -- a
    fresh one may still be mid-write by a live generation pass.
    """
    if not cache_dir.is_dir():
        return 0
    removed = 0
    for interval_dir in cache_dir.glob("*/*"):
        if not interval_dir.is_dir():
            continue
        for tmp in interval_dir.glob(".publish-*"):
            with contextlib.suppress(OSError):
                if not tmp.is_file():
                    continue
                if now - tmp.stat().st_mtime < max_age_s:
                    continue
                tmp.unlink()
                removed += 1
    return removed


def _span_covered_by_aged(
    aged_rows: list[sqlite3.Row],
    start_ts: float,
    end_ts: float,
    tolerance_s: float = 0.0,
) -> bool:
    """Reference (brute-force) coverage check: whether `aged_rows` (sorted by
    `start_ts`) together cover `[start_ts, end_ts)`.

    Adjacent/overlapping rows merge. With `tolerance_s == 0` any gap, or no
    aged coverage at all, means not covered. With `tolerance_s > 0` (the aged
    interval -- the same "a hole narrower than one interval can't hold a
    frame" rule `uncovered_spans` applies) a gap breaks coverage only when
    `next.start > covered_through + tolerance_s`, the span's end is satisfied
    at `covered_through >= end - tolerance_s`, and at least one aged row must
    touch the span's tolerance-widened neighbourhood (so a span narrower than
    the tolerance is never "covered" by nothing at all).
    """
    covered_through = start_ts
    for row in aged_rows:
        if row["start_ts"] > covered_through + tolerance_s:
            break
        covered_through = max(covered_through, row["end_ts"])
    if covered_through < end_ts - tolerance_s:
        return False
    if tolerance_s > 0 and start_ts < end_ts:
        return any(
            r["end_ts"] > start_ts - tolerance_s and r["start_ts"] < end_ts + tolerance_s
            for r in aged_rows
        )
    return True


class _AgedCoverage:
    """`aged_rows` merged once into sorted disjoint intervals, so "is this span
    fully covered" is a `bisect` instead of a scan from the first aged row.

    Same semantics as `_span_covered_by_aged`, including `tolerance_s`: rows
    whose gap is at most the tolerance merge, and the span's end is satisfied
    within the tolerance.
    """

    def __init__(self, aged_rows: Sequence[Any], tolerance_s: float = 0.0) -> None:
        self._tol = tolerance_s
        spans = sorted((r["start_ts"], r["end_ts"]) for r in aged_rows)
        starts: list[float] = []
        ends: list[float] = []
        for s, e in spans:
            if ends and s <= ends[-1] + tolerance_s:
                if e > ends[-1]:
                    ends[-1] = e
            else:
                starts.append(s)
                ends.append(e)
        # Raw (unmerged) extents, for the tolerance>0 "something touches" test.
        self._starts = starts
        self._ends = ends

    def covers(self, start_ts: float, end_ts: float) -> bool:
        tol = self._tol
        i = bisect.bisect_right(self._starts, start_ts + tol) - 1
        covered = start_ts
        if i >= 0:
            covered = max(covered, self._ends[i])
        if covered < end_ts - tol:
            return False
        if tol > 0 and start_ts < end_ts:
            # Some aged data must touch the span's neighbourhood. Merged
            # intervals can be wider than raw rows by up to `tol` only at their
            # joins, which are themselves inside the data's extent, so testing
            # the merged intervals is equivalent to testing the rows.
            j = bisect.bisect_right(self._ends, start_ts - tol)
            return j < len(self._starts) and self._starts[j] < end_ts + tol
        return True


def _retire_stale_recent_buckets(
    sidecar_conn: sqlite3.Connection,
    cache_dir: Path,
    camera: str,
    recent_interval_s: float,
    boundary: float,
    aged_interval_s: float | None = None,
    stats: CycleStats | None = None,
) -> None:
    """Drop any recent-tier bucket/sheet that now falls (even partially)
    before `boundary` (§4.2 non-overlap, §5.5 thinning) -- but only once the
    aged tier already has data covering its span.

    `boundary` (= now - aged_after_h) advances every cycle, so a recent
    bucket created when it was still "recent" eventually ages past it. Once
    that happens the aged tier owns that span at its own coarser interval,
    so the finer recent-tier bucket must be retired rather than left to
    overlap it. A bucket straddling the boundary is retired wholesale too
    (rather than clipped) -- the aged tier will regenerate the whole span
    fresh from the underlying recordings, which is simpler than surgically
    splitting an already-tiled sheet, and correct since the source segments
    are still on disk within retention.

    `aged_interval_s`, when given, gates retirement on the aged tier already
    covering the stale bucket's span -- allowing a gap of at most one aged
    interval, the same tolerance `uncovered_spans` applies (the 5 s tier has a
    ~5 s hole at nearly every 1 s bucket seam because `_decimate_source` keeps
    only the cell exactly on the aged grid; a strict gate never opened: 0 of
    thousands of buckets retirable). Nothing looser than one interval, so the
    original protection holds: backfill runs on its own budget
    and can lag behind the boundary by cycles, and retiring the recent-tier
    data before the aged tier has regenerated it erases that span with
    nothing to refill it from at the finer cadence -- measured live as a
    total loss of the recent tier for cameras whose live edge routinely ate
    the whole tick. Omit it (`None`) to retire unconditionally, e.g. when no
    aged tier is configured for this plan at all.
    """
    stale = sidecar_conn.execute(
        "SELECT start_ts, end_ts FROM scrub_buckets "
        "WHERE camera = ? AND interval_s = ? AND start_ts < ?",
        (camera, recent_interval_s, boundary),
    ).fetchall()
    if not stale:
        return

    if aged_interval_s is not None:
        aged_rows = sidecar_conn.execute(
            "SELECT start_ts, end_ts FROM scrub_buckets "
            "WHERE camera = ? AND interval_s = ? ORDER BY start_ts",
            (camera, aged_interval_s),
        ).fetchall()
        coverage = _AgedCoverage(aged_rows, tolerance_s=aged_interval_s)
        retirable_ranges = [
            (r["start_ts"], r["end_ts"])
            for r in stale
            if coverage.covers(r["start_ts"], r["end_ts"])
        ]
    else:
        retirable_ranges = [(r["start_ts"], r["end_ts"]) for r in stale]
    if not retirable_ranges:
        return
    bucket_starts = [start for start, _ in retirable_ranges]

    # A sheet's own `start_ts` only equals its bucket's `start_ts` for the
    # bucket's *first* sheet -- a bucket ~30 sheets deep (`_TierWriter.feed`)
    # has every sheet after that at `bucket_start + k*cells_per_sheet*interval`,
    # which never matches an `IN (bucket_starts)` filter. Measured on prod: a
    # single 1s bucket spanning ~3.5h held 134 sheets, of which only the
    # first would have been swept -- the other 133 would leak as orphan
    # rows/files the moment retirement actually starts firing (it barely had
    # before, since the aged tier it's gated on was itself barely populated
    # pre-decimation). A sheet belongs to exactly one bucket by construction
    # (its `start_ts` always falls inside that bucket's own span), so
    # matching by range rather than equality is both necessary and correct.
    all_sheets = sidecar_conn.execute(
        "SELECT path, start_ts FROM scrub_sheets WHERE camera = ? AND interval_s = ?",
        (camera, recent_interval_s),
    ).fetchall()
    sheet_rows = [
        r for r in all_sheets
        if any(start <= r["start_ts"] < end for start, end in retirable_ranges)
    ]
    sheet_starts = sorted({r["start_ts"] for r in sheet_rows})

    bucket_placeholders = ",".join("?" for _ in bucket_starts)
    sidecar_conn.execute(
        "DELETE FROM scrub_buckets "
        f"WHERE camera = ? AND interval_s = ? AND start_ts IN ({bucket_placeholders})",
        (camera, recent_interval_s, *bucket_starts),
    )
    if sheet_starts:
        sheet_placeholders = ",".join("?" for _ in sheet_starts)
        sidecar_conn.execute(
            "DELETE FROM scrub_sheets "
            f"WHERE camera = ? AND interval_s = ? AND start_ts IN ({sheet_placeholders})",
            (camera, recent_interval_s, *sheet_starts),
        )
    _commit(sidecar_conn, stats)
    for r in sheet_rows:
        p = cache_dir / r["path"]
        with contextlib.suppress(OSError):
            p.unlink()
        _drop_cells_dir(cache_dir, camera, recent_interval_s, r["start_ts"])


class _TierWriter:
    """Accumulates frames into one tier's buckets, sheets and cell store.

    One writer per decode pass (recent or aged), fed either by ffmpeg-sampled
    frames (`_generate_tier`/`_generate_tiers`) or by decimated cells cropped
    from an already-published finer tier's sheets (`generate_derived_tier`) --
    the bucket-splitting, sheet-publishing and cell-store bookkeeping below
    doesn't care which.
    """

    def __init__(
        self,
        settings: Settings,
        camera: str,
        *,
        interval_s: float,
        window_start: float,
        window_end: float,
        cell_w: int,
        cell_h: int,
        sidecar_conn: sqlite3.Connection,
        stats: CycleStats | None = None,
        canvas_cache: tiling.CanvasCache | None = None,
        use_canvas_cache: bool = False,
    ) -> None:
        self.settings = settings
        self.stats = stats
        # Opt-in per writer: only the tiers that re-flush a growing sheet every
        # tick (ffmpeg-decoded recent, and the aged tier) benefit. Derived tiers
        # flush rarely and would only crowd those out of the LRU.
        if not use_canvas_cache:
            canvas_cache = None
        self.canvas_cache = canvas_cache
        if canvas_cache is not None:
            canvas_cache.set_capacity(settings.scrub.canvas_cache_sheets)
        self.camera = camera
        self.interval_s = interval_s
        self.window_start = window_start
        self.window_end = window_end
        self.cell_w = cell_w
        self.cell_h = cell_h
        self.conn = sidecar_conn
        scrub = settings.scrub
        self.cols, self.rows = scrub.sheet_cols, scrub.sheet_rows
        self.cells_per_sheet = self.cols * self.rows
        self.new_frames = 0
        self._bucket_start: float | None = None
        self._generated_through = 0.0
        self._last_slot: int | None = None
        # Sheets touched this cycle, with their declared cell count. Publishing
        # is deferred to sheet completion or the end of the cycle: every distinct
        # count is its own immutable object (§4.3), so publishing once per
        # *segment* wrote a full sheet image for every couple of cells -- ~30x
        # the bytes of the sheet it was building, all superseded and all kept
        # until retention.
        self._pending_sheets: dict[float, int] = {}
        self._dirty_sheets: set[float] = set()
        # Sheets published full, whose cell store has therefore been dropped:
        # re-tiling one would publish a blank image over it. Tracked separately
        # from `_pending_sheets` reaching `cells_per_sheet`, which is only the
        # highest index *touched* -- a sheet held short of full by a missing cell
        # must keep accepting cells so the hole can still be filled.
        self._sealed: set[float] = set()

    def resume(self, since: float) -> None:
        """Attach to an open bucket only if it ends where this pass begins.

        With live-edge and backfill passes interleaved, the newest incomplete
        bucket is usually the live one; attaching an older backfill pass to it
        would seal it at the wrong end and hand cell assignment negative
        indices. Geometry is part of the match: a bucket recorded at one cell
        size can't be continued at another, or its row would describe cells it
        doesn't contain and re-tiling would stretch the ones already stored.
        """
        open_bucket = self.conn.execute(
            "SELECT * FROM scrub_buckets WHERE camera = ? AND interval_s = ? AND complete = 0 "
            "AND width = ? AND height = ? "
            "AND generated_through BETWEEN ? AND ? ORDER BY start_ts DESC LIMIT 1",
            (self.camera, self.interval_s, self.cell_w, self.cell_h,
             since - self.interval_s * 1.5, since + self.interval_s * 1.5),
        ).fetchone()
        self._bucket_start = open_bucket["start_ts"] if open_bucket else None
        self._generated_through = open_bucket["generated_through"] if open_bucket else since
        # Grid slot of the newest frame actually stored, or None when nothing has
        # been generated for this tier yet. Distinct from `_generated_through`,
        # which falls back to the window edge -- a moment no frame sits behind,
        # and so not a slot anything should be excluded for.
        self._last_slot = (
            round(open_bucket["generated_through"] / self.interval_s) if open_bucket else None
        )

    def _bucket_sealed(self) -> None:
        """A sealed bucket takes no more cells, so its sheets' canvases are dead
        weight (the LRU would get there eventually, at 37 MB apiece)."""
        if self.canvas_cache is not None and self._bucket_start is not None:
            self.canvas_cache.evict_range(
                self.camera, self.interval_s, self._bucket_start, self._generated_through
            )

    async def _flush_sheet(self, sheet_start: float, count: int) -> None:
        """Publish this sheet at whatever count its cell store can actually back.

        `count` is the high-water index touched, an upper bound only; the
        published count comes back from `_publish_sheet_version`, which measures
        the contiguous run of cell files on disk. A sheet whose cells are all
        missing publishes nothing at all rather than an all-black image with a
        row claiming it.
        """
        scrub = self.settings.scrub
        published = await asyncio.to_thread(
            _publish_sheet_version,
            scrub.cache_dir, self.camera, self.interval_s, sheet_start,
            count, self.cols, self.rows, self.cell_w, self.cell_h, scrub.format, self.stats,
            self.canvas_cache,
        )
        if published is None:
            return
        rel, real_count = published
        complete = real_count >= self.cells_per_sheet
        db.upsert_scrub_sheet(
            self.conn, camera=self.camera, start_ts=sheet_start, interval_s=self.interval_s,
            cols=self.cols, rows=self.rows, cell_w=self.cell_w, cell_h=self.cell_h,
            count=real_count, path=rel, complete=complete,
        )
        _commit(self.conn, self.stats)
        _retire_overclaiming_sheets(
            self.conn, scrub.cache_dir, self.camera, self.interval_s, sheet_start, real_count,
            self.stats,
        )
        if complete:
            # Only a sheet published full can lose its cells: a sheet held short
            # by a hole still needs them, so the publish that follows the hole
            # being backfilled can re-tile the cells past it.
            self._sealed.add(sheet_start)
            _drop_cells_dir(scrub.cache_dir, self.camera, self.interval_s, sheet_start)

    async def feed(self, frames: list[grid.Frame]) -> int:
        """Take whatever of `frames` belongs to this tier and store it.

        The caller decodes at the finest interval in play, so a coarser tier
        gets several candidates per slot and has to thin them here -- handing
        colliding frames to `assign_cells` makes it split the bucket on every
        frame.

        Returns how many cells were accepted.
        """
        accepted_total = 0
        scrub = self.settings.scrub
        # Skip anything already represented: compare *grid slots*, not raw
        # timestamps. Each segment is decimated independently, so a slot
        # straddling a segment boundary gets a candidate from both sides, and
        # handing both to cell assignment forces a bucket split at every
        # boundary.
        pending = [
            f
            for f in grid.decimate_to_grid(frames, self.interval_s)
            if (self._last_slot is None or round(f.timestamp / self.interval_s) > self._last_slot)
            and self.window_start <= f.timestamp < self.window_end
        ]
        while pending:
            if self._bucket_start is None:
                self._bucket_start = pending[0].timestamp
            elif (pending[0].timestamp - self._generated_through) > self.interval_s * 1.5 or (
                grid.cell_index(pending[0].timestamp, self._bucket_start, self.interval_s)
                != grid.cell_index(self._generated_through, self._bucket_start, self.interval_s) + 1
            ):
                # Gap since the last accepted frame in THIS bucket (possibly
                # from a prior segment) -- must be caught here too, since
                # assign_cells only sees gaps *within* the frames passed to a
                # single call (§5.2, §11 gap-splits-bucket test).
                #
                # The index comparison catches what the timestamp comparison
                # cannot: a call whose *first* frame lands two or more cells past
                # the bucket's last stored one. `assign_cells` measures
                # contiguity against `accepted[-1]`, which is empty at the start
                # of every call, so a lone frame arriving one slot late was
                # accepted at its own index and the cell between was left with no
                # file -- a black cell in the middle of a sheet the bucket still
                # declares contiguous. Measured on live footage: 9 of 14 sheets
                # in one cycle had exactly this single-slot hole. The rounding
                # boundary is why the timestamp test misses it -- a two-slot jump
                # can achieve a delta just under 1.5x when the frames sit on
                # opposite edges of their cells.
                db.upsert_scrub_bucket(
                    self.conn, camera=self.camera, start_ts=self._bucket_start,
                    end_ts=self._generated_through + self.interval_s,
                    interval_s=self.interval_s,
                    width=self.cell_w, height=self.cell_h,
                    generated_through=self._generated_through, complete=True,
                )
                _commit(self.conn, self.stats)
                self._bucket_sealed()
                self._bucket_start = pending[0].timestamp
            result = grid.assign_cells(pending, self._bucket_start, self.interval_s)
            self.new_frames += len(result.accepted)
            accepted_total += len(result.accepted)

            if result.accepted:
                # Route accepted cells into their sheet (a bucket ~30 sheets deep).
                by_sheet: dict[float, list[grid.Assignment]] = {}
                for a in result.accepted:
                    sheet_idx_start = self._bucket_start + (
                        (a.idx // self.cells_per_sheet) * self.cells_per_sheet * self.interval_s
                    )
                    local = grid.Assignment(
                        idx=a.idx - round((sheet_idx_start - self._bucket_start) / self.interval_s),
                        timestamp=a.timestamp, path=a.path,
                    )
                    by_sheet.setdefault(sheet_idx_start, []).append(local)

                for sheet_start, cell_list in by_sheet.items():
                    if sheet_start not in self._pending_sheets:
                        existing = self.conn.execute(
                            "SELECT COALESCE(MAX(count),0) AS c, "
                            "       COALESCE(MAX(complete),0) AS done FROM scrub_sheets "
                            "WHERE camera=? AND interval_s=? AND start_ts=?",
                            (self.camera, self.interval_s, sheet_start),
                        ).fetchone()
                        self._pending_sheets[sheet_start] = int(existing["c"]) if existing else 0
                        if existing and int(existing["done"]):
                            self._sealed.add(sheet_start)
                    if sheet_start in self._sealed:
                        # Published full in an earlier cycle: its cell store is
                        # gone, so re-tiling would publish a blank sheet over it.
                        continue
                    _persist_cells(
                        scrub.cache_dir, self.camera, self.interval_s, sheet_start, cell_list
                    )
                    new_count = min(
                        self.cells_per_sheet,
                        max(self._pending_sheets[sheet_start],
                            max(a.idx for a in cell_list) + 1),
                    )
                    self._pending_sheets[sheet_start] = new_count
                    self._dirty_sheets.add(sheet_start)
                    if new_count >= self.cells_per_sheet:
                        # Every index this sheet has is now accounted for, so
                        # publish immediately rather than waiting for the cycle
                        # flush. Whether that publish *seals* the sheet depends on
                        # the cell store backing all of them -- a later pass that
                        # fills a hole re-dirties it (`_sealed`).
                        await self._flush_sheet(sheet_start, new_count)
                        self._dirty_sheets.discard(sheet_start)

                self._generated_through = max(a.timestamp for a in result.accepted)
                self._last_slot = round(self._generated_through / self.interval_s)
                db.upsert_scrub_bucket(
                    self.conn, camera=self.camera, start_ts=self._bucket_start,
                    end_ts=self._generated_through + self.interval_s,
                    interval_s=self.interval_s,
                    width=self.cell_w, height=self.cell_h,
                    generated_through=self._generated_through, complete=False,
                )
                _commit(self.conn, self.stats)

            if result.split_at is not None:
                # Seal the current bucket and start a fresh one at split_at.
                db.upsert_scrub_bucket(
                    self.conn, camera=self.camera, start_ts=self._bucket_start,
                    end_ts=self._generated_through + self.interval_s,
                    interval_s=self.interval_s,
                    width=self.cell_w, height=self.cell_h,
                    generated_through=self._generated_through, complete=True,
                )
                _commit(self.conn, self.stats)
                self._bucket_sealed()
                self._bucket_start = None
                pending = result.remaining
            else:
                pending = []
        return accepted_total

    async def flush(self) -> None:
        """One version per still-filling sheet per cycle, not per segment."""
        for sheet_start in sorted(self._dirty_sheets):
            await self._flush_sheet(sheet_start, self._pending_sheets[sheet_start])
        self._dirty_sheets.clear()

    async def close(self) -> None:
        """`flush()`, then seal the trailing open bucket as complete.

        Live-edge and backfill writers leave their newest bucket open on
        purpose -- more frames may arrive for it next cycle. A writer fed
        from a fully-known, already-bounded span (aged-tier decimation over
        a hole the recent tier already covers end-to-end) is done for good
        once that span is exhausted, so its trailing bucket is sealed here
        rather than left `complete=0` forever.
        """
        await self.flush()
        if self._bucket_start is not None:
            db.upsert_scrub_bucket(
                self.conn, camera=self.camera, start_ts=self._bucket_start,
                end_ts=self._generated_through + self.interval_s,
                interval_s=self.interval_s,
                width=self.cell_w, height=self.cell_h,
                generated_through=self._generated_through, complete=True,
            )
            _commit(self.conn, self.stats)
            self._bucket_sealed()
            self._bucket_start = None


async def _tier_writer(
    settings: Settings,
    camera: str,
    *,
    interval_s: float,
    window_start: float,
    window_end: float,
    frigate_conn: sqlite3.Connection,
    sidecar_conn: sqlite3.Connection,
    profile: SourceProfile,
) -> _TierWriter:
    cell_w, cell_h = await camera_cell_size(
        settings, camera, frigate_conn=frigate_conn, profile=profile
    )
    return _TierWriter(
        settings, camera,
        interval_s=interval_s, window_start=window_start, window_end=window_end,
        cell_w=cell_w, cell_h=cell_h, sidecar_conn=sidecar_conn,
        stats=profile.stats, canvas_cache=profile.canvas_cache, use_canvas_cache=True,
    )


async def _generate_tier(
    settings: Settings,
    camera: str,
    *,
    interval_s: float,
    window_start: float,
    window_end: float,
    since: float,
    budget: int,
    frigate_conn: sqlite3.Connection,
    sidecar_conn: sqlite3.Connection,
    profile: SourceProfile,
    sem: asyncio.Semaphore,
    deadline: float | None = None,
    newest_first: bool = False,
    consumed_through: float | None = None,
    min_segments: int = 0,
    fed: _FedSegments | None = None,
    derived_writers: Sequence[_TierWriter] = (),
) -> dict[str, Any]:
    """Sample `[since, window_end)` for one thinning tier, never emitting frames
    outside `[window_start, window_end)` (§4.2 non-overlap, §5.5 thinning tiers).

    `since` is the caller's, not derived from MAX(generated_through) here: the
    scheduler runs this against the live edge and against holes behind it in the
    same cycle, and those passes have entirely different resume points.

    `deadline` (a `time.monotonic()` instant), when given, is checked between
    segments -- see `_generate_tiers`.

    `newest_first`, when set, picks the *newest* `budget` segments of
    `[since, window_end)` rather than the oldest -- see `_generate_tiers`.

    `consumed_through`, `min_segments`, `fed`, `derived_writers` -- see
    `_generate_tiers`.
    """
    if window_end <= window_start or budget <= 0:
        return {"camera": camera, "segments": 0, "new_frames": 0}
    writer = await _tier_writer(
        settings, camera, interval_s=interval_s,
        window_start=window_start, window_end=window_end,
        frigate_conn=frigate_conn, sidecar_conn=sidecar_conn, profile=profile,
    )
    return await _generate_tiers(
        settings, camera,
        writer=writer,
        drive_interval_s=interval_s,
        window_end=window_end, since=max(min(since, window_end), window_start),
        budget=budget,
        frigate_conn=frigate_conn, sidecar_conn=sidecar_conn,
        profile=profile, sem=sem, deadline=deadline, newest_first=newest_first,
        consumed_through=consumed_through, min_segments=min_segments, fed=fed,
        derived_writers=derived_writers,
    )


async def _feed_live_derived(
    live_derived: list[_TierWriter],
    frames: list[grid.Frame],
    drive_interval_s: float,
    camera: str,
    stats: CycleStats,
) -> None:
    """Hand the live edge's frames to every derived writer still in
    `live_derived`, dropping a writer from the list on a DB failure."""
    for dw in list(live_derived):
        # Only frames on the derived grid *as the drive tier sees
        # it* -- exactly the cells Pass 3's `_decimate_source`
        # would pick. Without this a writer takes the first frame
        # of the slot's half-interval window it is handed (decoded
        # segments are ~10s long), which for an hourly tier is up
        # to half an hour before the slot, and `_last_slot` then
        # refuses the frame that sits on it.
        ratio = round(dw.interval_s / drive_interval_s)
        on_grid = [
            f for f in frames
            if round(f.timestamp / drive_interval_s) % ratio == 0
        ]
        if not on_grid:
            continue
        try:
            accepted = await dw.feed(on_grid)
        except Exception:
            # Same connection as the drive tier: end the failed
            # write's transaction or the next write fails too.
            db.rollback_quietly(dw.conn)
            db.log_db_failure(
                logger,
                "scrub: feeding derived %gs tier for %s from the live edge "
                "failed; Pass 3 will carry on from what it stored",
                dw.interval_s, camera, level=logging.WARNING,
            )
            live_derived.remove(dw)
            continue
        stats.derived_live_cells += accepted


async def _generate_tiers(
    settings: Settings,
    camera: str,
    *,
    writer: _TierWriter,
    drive_interval_s: float,
    window_end: float,
    since: float,
    budget: int,
    frigate_conn: sqlite3.Connection,
    sidecar_conn: sqlite3.Connection,
    profile: SourceProfile,
    sem: asyncio.Semaphore,
    deadline: float | None = None,
    newest_first: bool = False,
    consumed_through: float | None = None,
    min_segments: int = 0,
    fed: _FedSegments | None = None,
    derived_writers: Sequence[_TierWriter] = (),
) -> dict[str, Any]:
    """Open each segment in `[since, window_end)` and feed it to `writer`.

    `deadline`, when given, is checked before each segment -- not just between
    camera calls in the caller's own loop. Without this, a single camera's
    whole `budget` (a segment *count*, unbounded in wall time) could still run
    to completion after the caller's deadline had already passed: measured
    live, one camera's 12-segment backfill batch took ~13s on its own, which
    blew straight through a 5s budget floor reserved for the derived-tier pass
    that runs after it in the same cycle -- checking wall clock only between
    cameras was too coarse to protect that floor.

    `newest_first` picks the newest `budget` segments of the span instead of
    the oldest, then still feeds them to `writer` oldest-to-newest (bucket
    assembly is order-dependent). This is what `generate_live_edge` sets when
    a busy span has more segments than the live-edge budget: taking the
    oldest `budget` of them, as the default query does, never reaches the
    handful nearest "now" -- exactly the span the client scrubs blind into --
    and only closes the gap once the resume cursor crawls up to it over
    several cycles. Skipping straight to the newest segments leaves a hole
    behind them instead, which `_backfill_tier` already fills newest-first
    (§5.4), so nothing is left permanently uncovered.

    `consumed_through`, when given, is the timestamp of the last frame the
    tier has stored. A segment is a closed file once it has a row, so one
    that was fed in full has no frame later than that, and the grid keeps one
    frame per slot, so nothing further than one interval past it either.
    Skipping `end_time <= consumed_through + drive_interval_s` stops the
    segment holding the last stored frame being ffmpeg-decoded again every
    tick only to have `_TierWriter.feed` discard all of it. The criterion is
    per frame, not per segment: one that failed to decode, was cut off by the
    deadline or budget, or has frames past the last stored one ends later
    than that and still matches.

    `min_segments` segments are processed even when `deadline` has already
    passed. The deadline is otherwise checked before the *first* segment too, so
    a pass that starts late does nothing at all -- the live edge uses this to
    guarantee that the first camera of a cycle advances by at least its newest
    segment however far behind the cycle is.

    `fed`, when given, is exact memory of segments this tier has already
    consumed in full, and rows in it are skipped regardless of the arithmetic in
    `consumed_through`. A segment goes in only once its frames were all handed to
    the writer: a failed or missing file, a decode cut off by the deadline or
    budget, or one extending past `window_end` (frames beyond it were dropped,
    and a later tick has a wider window) is not remembered and is retried.
    """
    scrub = settings.scrub
    if budget <= 0:
        return {"camera": camera, "segments": 0, "new_frames": 0}
    min_end = since
    if consumed_through is not None:
        min_end = max(min_end, consumed_through + drive_interval_s)

    # Oldest-first and budgeted: a cold start has no resume point, so `since` is
    # the far edge of the retention window and this query would otherwise return
    # days of segments to chew through before the loop yields.
    order = "start_time DESC" if newest_first else "start_time"
    if fed is not None:
        if consumed_through is None or (
            fed.seen_through is not None and consumed_through < fed.seen_through
        ):
            fed.ends.clear()
        fed.seen_through = consumed_through
    # Remembered rows still occupy LIMIT slots, so over-fetch by their number and
    # trim after filtering; otherwise `budget` rows that are all skippable would
    # hide the one new segment behind them.
    limit = max(1, budget) + (len(fed.ends) if fed is not None else 0)
    rows_ = frigate_conn.execute(
        f"SELECT path, start_time, end_time FROM recordings "
        f"WHERE camera = ? AND end_time > ? AND start_time < ? ORDER BY {order} LIMIT ?",
        (camera, min_end, window_end, limit),
    ).fetchall()
    if fed is not None:
        rows_ = [r for r in rows_ if fed.ends.get(r["path"]) != r["end_time"]][: max(1, budget)]
    if newest_first:
        rows_ = list(reversed(rows_))
    if not rows_:
        return {"camera": camera, "segments": 0, "new_frames": 0}

    # `camera_gop_seconds` (called by every caller of `_generate_tier` before
    # it, via `generate_live_edge`/`generate_backfill`) always populates this
    # first -- re-probing here would just repeat that call against the same
    # segment.
    gop_s = profile.gop_s[camera]

    writer.resume(since)

    frames_before = writer.new_frames
    cell_w, cell_h = writer.cell_w, writer.cell_h
    missing_segments = 0
    processed = 0
    # Decode in windows of `ffmpeg_concurrency` segments: the ffmpeg children of
    # one window run side by side (`sem` is what actually bounds them), then the
    # frames are fed in segment order. Only the *decode* is concurrent -- cell
    # assignment is order-dependent, and the writer, the DB, `fed` and the stats
    # all stay on one task in row order, exactly as when this was serial.
    window_size = max(1, scrub.ffmpeg_concurrency)
    live_derived = list(derived_writers)
    idx = 0
    while idx < len(rows_):
        size = window_size
        if deadline is not None and time.monotonic() >= deadline:
            if processed >= min_segments:
                break
            # Past the deadline, run only what `min_segments` still owes rather
            # than a whole window: a late pass should do the minimum, not the
            # maximum parallelism.
            size = min(size, min_segments - processed)
        window = rows_[idx:idx + size]
        idx += len(window)
        processed += len(window)

        runnable: list[tuple[sqlite3.Row, Path]] = []
        for row in window:
            seg_path = map_recording_path(
                row["path"], settings.frigate.media_path, settings.frigate.recordings_path
            )
            if not seg_path.exists():
                missing_segments += 1
                continue
            runnable.append((row, seg_path))

        # One scratch dir per in-flight segment, inside cache_dir: concurrent
        # extractions would otherwise collide on `%06d.jpg`. The frames must
        # outlive their decode (the writer reads them in `feed`), so the dirs
        # are only removed when the whole window has been fed -- or discarded,
        # on any exit path -- so nothing accumulates.
        with contextlib.ExitStack() as stack:
            work_dirs = [
                Path(stack.enter_context(
                    tempfile.TemporaryDirectory(
                        prefix="extract-", dir=_work_root(scrub.cache_dir)
                    )
                ))
                for _ in runnable
            ]
            results = await asyncio.gather(
                *(
                    _sample_segment(
                        seg_path, row["start_time"], drive_interval_s, gop_s, sem, work_dir,
                        cell_w=cell_w, cell_h=cell_h, stats=profile.stats,
                        scrub=scrub, profile=profile, camera=camera,
                    )
                    for (row, seg_path), work_dir in zip(runnable, work_dirs, strict=True)
                ),
                return_exceptions=True,
            )
            for (row, seg_path), result in zip(runnable, results, strict=True):
                if isinstance(result, ffmpeg_io.FfmpegInterrupted):
                    # Shutdown took the child with it; not a fault of the segment,
                    # and the hole-finder picks it up next cycle.
                    logger.debug("scrub: sampling interrupted for %s: %s", seg_path, result)
                    continue
                if isinstance(result, ffmpeg_io.FfmpegError):
                    logger.warning("scrub: sampling failed for %s: %s", seg_path, result)
                    continue
                if isinstance(result, BaseException):
                    raise result
                if result:
                    await writer.feed(result)
                    await _feed_live_derived(
                        live_derived, result, drive_interval_s, camera, profile.stats
                    )
                if fed is not None and row["end_time"] <= window_end:
                    fed.ends[row["path"]] = row["end_time"]

    await writer.flush()
    for dw in live_derived:
        try:
            await dw.flush()
        except Exception:
            db.rollback_quietly(dw.conn)
            db.log_db_failure(
                logger, "scrub: flushing derived %gs tier for %s failed", dw.interval_s, camera,
                level=logging.WARNING,
            )
    if fed is not None:
        # Anything this far behind the tier's frontier can never match the query
        # again (`min_end` only moves forward), so don't let the memory grow.
        horizon = min_end - _FED_RETAIN_S
        for path in [p for p, end in fed.ends.items() if end < horizon]:
            del fed.ends[path]

    if missing_segments:
        logger.warning(
            "scrub: %d/%d segment file(s) for %s did not resolve under "
            "frigate.recordings_path (%s) -- check the recordings mount (§8.2)",
            missing_segments, processed, camera, settings.frigate.recordings_path,
        )
    return {
        "camera": camera,
        "segments": processed,
        "new_frames": writer.new_frames - frames_before,
    }


#: How many holes a single cycle will look at before giving up. A span with no
#: recordings behind it (camera offline, motion-only retention) yields nothing
#: and must not stall every older span behind it forever.
_MAX_HOLES_PER_CYCLE = 50


def uncovered_spans(
    sidecar_conn: sqlite3.Connection,
    camera: str,
    interval_s: float,
    window_start: float,
    window_end: float,
) -> list[tuple[float, float]]:
    """Spans of `[window_start, window_end)` with no bucket behind them.

    Holes narrower than one interval are ignored -- they can't hold a frame.
    """
    rows = sidecar_conn.execute(
        "SELECT start_ts, end_ts FROM scrub_buckets "
        "WHERE camera = ? AND interval_s = ? AND end_ts > ? AND start_ts < ? ORDER BY start_ts",
        (camera, interval_s, window_start, window_end),
    ).fetchall()
    spans: list[tuple[float, float]] = []
    cursor = window_start
    for row in rows:
        if row["start_ts"] > cursor + interval_s:
            spans.append((cursor, min(row["start_ts"], window_end)))
        cursor = max(cursor, row["end_ts"])
        if cursor >= window_end:
            break
    if cursor < window_end - interval_s:
        spans.append((cursor, window_end))
    return spans


def _subtract_covered(
    holes: list[tuple[float, float]],
    covered: list[tuple[float, float]],
    min_width_s: float,
) -> list[tuple[float, float]]:
    """`holes` with every part inside `covered` removed.

    Remainders narrower than `min_width_s` are dropped, as `uncovered_spans`
    does: they can't hold a frame.

    `covered` is sorted once and each hole only visits the rows that can touch
    it (found by bisect). Re-sorting and walking every row for every hole cost
    holes x rows: a camera with thousands of aged-tier holes and thousands of
    finer-tier rows spent seconds here, inside backfill's turn, before its
    per-segment deadline check is ever reached.
    """
    rows = sorted(covered)
    starts = [c_start for c_start, _ in rows]
    # Running maximum of the row ends: every row before the first index whose
    # running end passes `h_start` ends at or before the hole, so the loop
    # below would skip it anyway.
    reach = _running_max([c_end for _, c_end in rows])
    out: list[tuple[float, float]] = []
    for h_start, h_end in holes:
        cursor = h_start
        lo = bisect.bisect_right(reach, h_start)
        hi = bisect.bisect_left(starts, h_end)
        for c_start, c_end in rows[lo:hi]:
            if c_end <= cursor or c_start >= h_end:
                continue
            if c_start - cursor >= min_width_s:
                out.append((cursor, c_start))
            cursor = max(cursor, c_end)
            if cursor >= h_end:
                break
        if h_end - cursor >= min_width_s:
            out.append((cursor, h_end))
    return out


def _intersect_spans(
    holes: Sequence[tuple[float, float]],
    rows: Sequence[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Every positive-width `(max(h_start, r_start), min(h_end, r_end))` over
    all hole x row pairs, sorted -- what `generate_aged_tier` decimates.

    The same list the nested comprehension over every pair produced, without
    visiting pairs that cannot overlap: rows (sorted by start) join an active
    set when they start before a hole's end and leave it once they end at or
    before a hole's start, which no later hole can then reach either. The full
    cross product was the whole of Pass 3's turn on production: 2,878 aged
    holes x 15,000 finer rows is 43 million pairs -- about 3 s on a fast
    desktop, and that box runs such loops ~8x slower -- against a ~17 s pass,
    before a single span was tried. The sweep takes under a millisecond.
    """
    ordered = sorted(rows)
    out: list[tuple[float, float]] = []
    active: list[tuple[float, float]] = []
    j = 0
    for h_start, h_end in sorted(holes):
        while j < len(ordered) and ordered[j][0] < h_end:
            active.append(ordered[j])
            j += 1
        active = [r for r in active if r[1] > h_start]
        for r_start, r_end in active:
            lo, hi = max(h_start, r_start), min(h_end, r_end)
            if hi > lo:
                out.append((lo, hi))
    out.sort()
    return out


def _running_max(values: Sequence[float]) -> list[float]:
    out: list[float] = []
    for v in values:
        out.append(v if not out or v > out[-1] else out[-1])
    return out


def _overlaps_any(
    key: tuple[float, float], starts: Sequence[float], reach: Sequence[float]
) -> bool:
    """Whether some span `(a, b)` has `a < key[1] and key[0] < b`, given the
    spans' sorted starts and the running maximum of their ends."""
    i = bisect.bisect_left(starts, key[1])
    return i > 0 and reach[i - 1] > key[0]


def _live_aged_spans(
    spans: list[tuple[float, float]],
    dead: dict[tuple[float, float], float],
    mono: float,
) -> list[tuple[float, float]]:
    """Expire `dead` marks (TTL, or no longer overlapping any span) in place
    and return the spans no remaining mark contains.

    Equivalent to testing every span against every mark, by bisect over sorted
    starts and running maxima of ends instead: a camera with thousands of
    spans and as many marks would otherwise pay spans x marks here, the same
    class of setup cost as the hole x row cross product.
    """
    span_starts = [a for a, _ in spans]
    span_reach = _running_max([b for _, b in spans])
    for key, marked_at in list(dead.items()):
        if mono - marked_at >= _DEAD_SPAN_TTL_S or not _overlaps_any(
            key, span_starts, span_reach
        ):
            del dead[key]
    if not dead:
        return list(spans)
    marks = sorted(dead)
    mark_starts = [d0 for d0, _ in marks]
    mark_reach = _running_max([d1 for _, d1 in marks])
    live: list[tuple[float, float]] = []
    for sp in spans:
        i = bisect.bisect_right(mark_starts, sp[0])
        if i > 0 and mark_reach[i - 1] >= sp[1]:
            continue  # some mark with d0 <= start also reaches past its end
        live.append(sp)
    return live


async def _backfill_tier(
    settings: Settings,
    camera: str,
    *,
    interval_s: float,
    window_start: float,
    window_end: float,
    budget: int,
    frigate_conn: sqlite3.Connection,
    sidecar_conn: sqlite3.Connection,
    profile: SourceProfile,
    sem: asyncio.Semaphore,
    deadline: float | None = None,
    decimated_from: float | None = None,
) -> dict[str, int]:
    """Fill holes in one tier, newest first, each from its newest end.

    §5.4's "backfill fills in behind the live edge": coverage should grow
    backwards from now, contiguously, so a user scrubbing an hour ago is served
    before one scrubbing three days ago. Generation within a hole still runs
    forward (cells accumulate forward), so each pass starts at the oldest of the
    hole's newest `budget` segments and the hole shrinks from the right.

    That start point comes from the recordings table rather than from arithmetic
    on the hole's width: a hole's newest end is frequently dead air (camera
    offline, motion-only retention past the continuous window), and a pass
    aimed there samples nothing and leaves the hole exactly as it found it.

    `deadline`, when given, is passed all the way down to `_generate_tiers`'
    per-segment check -- see there for why the per-camera check alone isn't
    tight enough.

    `decimated_from`, when given, is the interval of a finer tier whose
    published buckets this tier is cropped from by `generate_aged_tier`
    (Pass 3 of every cycle). Parts of a hole that tier already covers are not
    ffmpeg-decoded here: backfill runs *before* that pass, so a span that
    has just aged out of the recent tier -- a segment straddling the
    boundary included -- would otherwise be decoded for the aged tier even
    though its cells are already on disk. Only what the finer tier doesn't
    cover (nothing to decimate from) is left to decode.
    """
    segments = 0
    frames = 0
    spans = uncovered_spans(sidecar_conn, camera, interval_s, window_start, window_end)
    if decimated_from is not None and spans:
        finer = sidecar_conn.execute(
            "SELECT start_ts, end_ts FROM scrub_buckets "
            "WHERE camera = ? AND interval_s = ? AND end_ts > ? AND start_ts < ?",
            (camera, decimated_from, window_start, window_end),
        ).fetchall()
        spans = _subtract_covered(
            spans, [(r["start_ts"], r["end_ts"]) for r in finer], interval_s
        )
    for hole_start, hole_end in list(reversed(spans))[:_MAX_HOLES_PER_CYCLE]:
        if budget <= 0 or (deadline is not None and time.monotonic() >= deadline):
            break
        newest = frigate_conn.execute(
            "SELECT start_time FROM recordings "
            "WHERE camera = ? AND end_time > ? AND start_time < ? "
            "ORDER BY start_time DESC LIMIT 1 OFFSET ?",
            (camera, hole_start, hole_end, budget - 1),
        ).fetchone()
        result = await _generate_tier(
            settings, camera,
            interval_s=interval_s,
            window_start=hole_start, window_end=hole_end,
            # Fewer segments in the hole than the budget -> take it whole.
            since=newest["start_time"] if newest else hole_start,
            budget=budget,
            frigate_conn=frigate_conn, sidecar_conn=sidecar_conn,
            profile=profile, sem=sem, deadline=deadline,
        )
        segments += result["segments"]
        frames += result["new_frames"]
        budget -= result["segments"]
    return {"segments": segments, "new_frames": frames}


def _newest_segment(
    settings: Settings, camera: str, frigate_conn: sqlite3.Connection
) -> Path | None:
    """A segment to probe this camera's stream properties from."""
    row = frigate_conn.execute(
        "SELECT path FROM recordings WHERE camera = ? ORDER BY end_time DESC LIMIT 1",
        (camera,),
    ).fetchone()
    if row is None:
        return None
    seg = map_recording_path(
        row["path"], settings.frigate.media_path, settings.frigate.recordings_path
    )
    return seg if seg.exists() else None


#: Segments pooled to measure a camera's keyframe spacing. One is not enough:
#: a 10s segment holding a 5s GOP contains two keyframes, so it offers a single
#: spacing sample that reads 4.5 or 5.0 purely by where the segment was cut.
#: Measured on this deployment, one camera produced both from consecutive
#: segments -- and since the interval keys every bucket, sheet and directory,
#: that spawned a second tier for the same camera.
_GOP_PROBE_SEGMENTS = 5


async def camera_gop_seconds(
    settings: Settings,
    camera: str,
    *,
    frigate_conn: sqlite3.Connection,
    profile: SourceProfile,
) -> float | None:
    """Median keyframe spacing for `camera`, pooled across recent segments."""
    if camera in profile.gop_s:
        return profile.gop_s[camera]

    rows = frigate_conn.execute(
        "SELECT path FROM recordings WHERE camera = ? ORDER BY end_time DESC LIMIT ?",
        (camera, _GOP_PROBE_SEGMENTS),
    ).fetchall()
    deltas: list[float] = []
    fallback: float | None = None
    for row in rows:
        seg = map_recording_path(
            row["path"], settings.frigate.media_path, settings.frigate.recordings_path
        )
        if not seg.exists():
            continue
        profile.stats.ffprobe_calls += 1
        try:
            found = await ffmpeg_io.probe_keyframe_deltas(seg)
        except ffmpeg_io.FfmpegError:
            continue
        if found:
            deltas.extend(found)
        elif fallback is None:
            # No keyframe pair anywhere in the segment: one per segment at most.
            profile.stats.ffprobe_calls += 1
            with contextlib.suppress(ffmpeg_io.FfmpegError):
                fallback = await ffmpeg_io.probe_gop_seconds(seg)

    if not deltas:
        if fallback is None:
            return None
        profile.gop_s[camera] = fallback
        return fallback

    deltas.sort()
    gop = deltas[len(deltas) // 2]
    profile.gop_s[camera] = gop
    return gop


async def camera_cell_size(
    settings: Settings,
    camera: str,
    *,
    frigate_conn: sqlite3.Connection,
    profile: SourceProfile,
) -> tuple[int, int]:
    """Cell dimensions for `camera`: `cell_w` wide, height from the source shape.

    Scaling every camera to a fixed `cell_w x cell_h` squeezes anything whose
    aspect ratio isn't that of the configured cell -- a 4:3 camera rendered into
    a 16:9 cell comes out anamorphically narrowed, and nothing downstream can
    undo it because the pixels are already wrong. The height is therefore
    derived from the source's display aspect, and travels per sheet in the
    `cell_w`/`cell_h` metadata clients already read.

    Falls back to the configured `cell_h` when the shape can't be measured.
    """
    scrub = settings.scrub
    if not scrub.preserve_source_aspect:
        return scrub.cell_w, scrub.cell_h

    aspect = profile.aspect.get(camera)
    if aspect is None:
        seg = _newest_segment(settings, camera, frigate_conn)
        if seg is not None:
            profile.stats.ffprobe_calls += 1
            try:
                measured = await ffmpeg_io.probe_display_aspect(seg)
            except ffmpeg_io.FfmpegError:
                measured = None
            if measured:
                profile.aspect[camera] = aspect = measured
    if not aspect:
        return scrub.cell_w, scrub.cell_h

    height = round(scrub.cell_w / aspect)
    height += height % 2  # even dimensions keep the scaler on its fast path
    return scrub.cell_w, max(2, height)


def tier_plan(
    settings: Settings, now: float, gop_s: float | None
) -> list[tuple[float, float, float]]:
    """`[(interval, window_start, window_end), ...]`, newest tier first.

    Normally two tiers: `recent_interval_s` within `aged_after_h` of now, the
    coarser `aged_interval_s` behind it (§5.5).

    When the camera's own keyframe spacing is coarser than `recent_interval_s`,
    the recent tier uses the keyframe cadence instead. Forcing a finer interval
    than the source provides means decoding every frame -- about five times the
    cost of keyframe extraction -- to synthesise stills the encoder never made
    distinct. If that lands at or past `aged_interval_s` the two tiers would
    describe the same cadence, so they collapse into one covering the whole
    retention window; there is nothing left for thinning to save.

    Returns only decode tiers -- at most `(recent, ...)` or `(recent, ...),
    (aged, ...)`. Derived tiers (`scrub.derived_intervals_s`) are not decode
    tiers at all: they're generated afterwards by decimating already-published
    sheets from whichever of these tiers is finest over a given span, and
    never appear in this plan (see `generate_derived_tier`).
    """
    scrub = settings.scrub
    retention_cutoff = now - scrub.retention_days * 86400
    boundary = max(now - scrub.aged_after_h * 3600, retention_cutoff)

    recent = scrub.recent_interval_s
    if scrub.match_keyframe_cadence and gop_s and gop_s > recent * _GOP_TOLERANCE:
        # Snapped to a half-second grid, never used raw. A measured GOP is a
        # median of observed spacings, so it comes out as 4.995056 rather than
        # 5.0 -- and the interval is part of every bucket key, sheet filename
        # and cache directory name. An unsnapped value would put that noise in
        # the URLs, and re-measuring slightly differently later would strand
        # everything generated under the previous one as a separate tier.
        recent = max(recent, round(gop_s * 2.0) / 2.0)

    if recent >= scrub.aged_interval_s:
        plan = [(recent, retention_cutoff, now)]
    else:
        plan = [(recent, boundary, now)]
        if boundary > retention_cutoff:
            plan.append((scrub.aged_interval_s, retention_cutoff, boundary))

    return plan


async def generate_camera(
    settings: Settings,
    camera: str,
    *,
    frigate_conn: sqlite3.Connection,
    sidecar_conn: sqlite3.Connection,
    now: float,
    profile: SourceProfile,
    sem: asyncio.Semaphore,
) -> dict[str, Any]:
    """Advance `camera`'s scrub cache by one generation cycle (§5.4), across
    both thinning tiers (§5.5).

    Spans within `aged_after_h` of `now` are generated at the recent tier's
    `recent_interval_s`; older spans (down to `retention_days`) at the
    coarser `aged_interval_s`. The two tiers never overlap (§4.2): a recent
    bucket that ages past the boundary is retired (`_retire_stale_recent_buckets`)
    rather than left to coexist with the aged bucket that now covers its
    span, and a segment straddling the boundary is naturally split between
    the two tier passes below (each pass only accepts frames inside its own
    `[window_start, window_end)`).

    **The live edge is serviced first, out of its own budget.** Walking each
    tier forward from the far edge of its window -- which is what "resume from
    MAX(generated_through)" amounts to on a cold cache -- meant the recent tier
    started 24h back and advanced 20 min of footage per cycle while a cycle cost
    ~36 min of wall clock across ten cameras. It lost ground continuously and
    never reached now, so `generated_through` sat a day in the past and the
    client's "is this generated?" check answered no for the one window people
    actually scrub. Holding the edge costs ~6 segments per camera per minute;
    everything left over goes to backfill, which fills in behind it.
    """
    scrub = settings.scrub
    retention_cutoff = now - scrub.retention_days * 86400
    aged_boundary = now - scrub.aged_after_h * 3600
    # Clamp: if aged_after_h is large enough to push the boundary before the
    # retention cutoff, there's no aged window at all -- everything in
    # retention is "recent".
    effective_boundary = max(aged_boundary, retention_cutoff)

    live = await generate_live_edge(
        settings, camera, frigate_conn=frigate_conn, sidecar_conn=sidecar_conn,
        now=now, profile=profile, sem=sem,
    )
    back = await generate_backfill(
        settings, camera, budget=scrub.backfill_segments_per_cycle,
        frigate_conn=frigate_conn, sidecar_conn=sidecar_conn,
        now=now, profile=profile, sem=sem,
    )
    # Decimate the aged tier from the recent tier before retiring anything --
    # it's the source of the aged coverage retirement is gated on, and a
    # cheap PIL pass, not ffmpeg (see `generate_aged_tier`). Falls back to
    # nothing for spans `back` above just backfilled by decode instead.
    aged = await generate_aged_tier(
        settings, camera, frigate_conn=frigate_conn, sidecar_conn=sidecar_conn,
        now=now, profile=profile,
    )
    # Retire after both backfill and aged decimation, not before: retirement
    # is gated on the aged tier already covering the stale span, and it's
    # this same cycle's calls above that are most likely to have just
    # produced it.
    _retire_stale_recent_buckets(
        sidecar_conn, scrub.cache_dir, camera, scrub.recent_interval_s,
        effective_boundary, aged_interval_s=scrub.aged_interval_s, stats=profile.stats,
    )
    return {
        "camera": camera,
        "segments": live["segments"] + back["segments"],
        "new_frames": live["new_frames"] + back["new_frames"] + aged["new_frames"],
        "backfilled": back["backfilled"],
    }


async def generate_live_edge(
    settings: Settings,
    camera: str,
    *,
    frigate_conn: sqlite3.Connection,
    sidecar_conn: sqlite3.Connection,
    now: float,
    profile: SourceProfile,
    sem: asyncio.Semaphore,
    deadline: float | None = None,
    min_segments: int = 0,
) -> dict[str, Any]:
    """Hold `camera`'s recent tier against wall clock. Cheap and always first.

    The reel opens at the live edge, so that is where sprites have to exist:
    `generated_through` sitting in the past means a client's "is this
    generated?" check answers no for the one window people actually scrub.

    `deadline` (a `time.monotonic()` instant), when given, is threaded
    through to `_generate_tier`/`_generate_tiers`, which check it between
    segments -- never mid-segment. `generate_cycle` sets this so a slow live
    edge stops with time left for backfill's own guaranteed share, rather
    than consuming the whole tick and leaving backfill nothing (see
    `scrub.backfill_min_share_s`). `min_segments` is how many segments are
    decoded regardless of the deadline (see `_generate_tiers`).
    """
    scrub = settings.scrub
    gop_s = await camera_gop_seconds(
        settings, camera, frigate_conn=frigate_conn, profile=profile
    )
    plan = tier_plan(settings, now, gop_s)
    interval_s, window_start, window_end = plan[0]
    # Retirement of stale recent-tier buckets does NOT happen here. It used
    # to, gated on a coarser aged tier existing at all -- but that ran this
    # pass *before* this same cycle's backfill/aged-decimation passes, which
    # are what actually produce the aged coverage retirement depends on. A
    # bucket only became retirable a full cycle later than it could have
    # been. Callers now retire once, after the aged tier has had its own
    # chance to run this cycle (`generate_camera`, `generate_cycle` Pass 3).

    # Live tap first (#219). While it keeps the tier within a tick of now, the
    # recording pass below is skipped outright: a freshly written segment is
    # often newer than the tap's last batch (frames are fed once per tick), so
    # letting recordings go first meant decoding them every tick anyway and
    # throwing away the tap frames behind them -- measured, 31 of 164 tapped
    # frames kept and ~28 segment decodes per cycle. When the tap stalls the
    # tier ages past `_TAP_TRUST_S` and the recording pass takes over again;
    # a span the tap missed is a hole for backfill.
    tapped = 0
    if profile.live_tap is not None:
        tapped = await _feed_from_tap(
            settings, camera, profile.live_tap,
            interval_s=interval_s, window_start=window_start, window_end=window_end,
            frigate_conn=frigate_conn, sidecar_conn=sidecar_conn, now=now, profile=profile,
        )
        through = db.latest_generated_through(sidecar_conn, camera, interval_s)
        if through is not None and through >= now - (scrub.live_edge_interval_s + _TAP_TRUST_S):
            profile.stats.tap_covered += 1
            return {"camera": camera, "segments": 0, "new_frames": tapped}

    # Resume from where the recent tier actually reaches, but
    #    never crawl up from further back than `live_edge_lookback_s` -- a
    #    stale cache jumps to the edge and lets backfill close the gap behind
    #    it, rather than making every recent scrub wait for a day of history.
    recent_through = db.latest_generated_through(sidecar_conn, camera, interval_s)
    live_since = max(window_start, now - scrub.live_edge_lookback_s)
    if recent_through is not None and recent_through > live_since:
        live_since = recent_through
    derived_writers: list[_TierWriter] = []
    if scrub.derived_from_live_edge:
        derived_writers = await _open_derived_writers(
            settings, camera, drive_interval_s=interval_s, live_since=live_since,
            frigate_conn=frigate_conn, sidecar_conn=sidecar_conn, now=now, profile=profile,
        )
    result = await _generate_tier(
        settings, camera,
        interval_s=interval_s,
        window_start=window_start, window_end=window_end,
        since=live_since,
        budget=max(1, scrub.live_edge_segments),
        frigate_conn=frigate_conn, sidecar_conn=sidecar_conn,
        profile=profile, sem=sem, newest_first=True, deadline=deadline,
        consumed_through=recent_through, min_segments=min_segments,
        fed=profile.fed_segments.setdefault((camera, interval_s), _FedSegments()),
        derived_writers=derived_writers,
    )
    result["new_frames"] += tapped
    return {"camera": camera, **result}


async def _feed_from_tap(
    settings: Settings,
    camera: str,
    tap: LiveTap,
    *,
    interval_s: float,
    window_start: float,
    window_end: float,
    frigate_conn: sqlite3.Connection,
    sidecar_conn: sqlite3.Connection,
    now: float,
    profile: SourceProfile,
) -> int:
    """Feed the restream frames buffered since last cycle to the recent tier
    (and the caught-up derived tiers), after the recording-based pass above.

    Running after that pass rather than instead of it is what makes the tap
    safe to lose: while the tap is healthy the tier's `generated_through` sits
    ahead of the newest recording, so the recording pass finds nothing to
    decode and costs nothing; while it is down, the frontier stops moving and
    the recording pass takes the edge back on its own. A span the tap missed
    while the recording pass had already moved past it is a hole for backfill.

    Starts the camera's reader on first use (lazily, because the cell size is
    only known once the camera's recordings have been probed). Returns the
    number of cells stored in the recent tier.
    """
    scrub = settings.scrub
    cell_w, cell_h = await camera_cell_size(
        settings, camera, frigate_conn=frigate_conn, profile=profile
    )
    if not tap.ensure(
        camera, cell_w=cell_w, cell_h=cell_h,
        hwaccel_args=hwaccel_input_args(scrub, profile, camera),
    ):
        return 0
    # Arrival is the detect clock; cells live on the record clock. Same shift
    # as events, so cells and event bars agree (see `live_tap`).
    shift = clock_offset.event_clock_shift(settings, camera)
    # Frames whose shifted time would land past the window wait for the next
    # cycle rather than being dropped by the writer's window check.
    ahead = max(0.0, shift.constant_s + shift.max_dev_s - scrub.live_tap_offset_s)
    frames = tap.drain(camera, before_ts=window_end - ahead)
    if not frames:
        return 0
    profile.stats.tap_frames += len(frames)
    try:
        through = db.latest_generated_through(sidecar_conn, camera, interval_s)
        on_grid = grid.decimate_to_grid(
            [
                grid.Frame(
                    timestamp=shift.shift(f.timestamp) - scrub.live_tap_offset_s, path=f.path
                )
                for f in frames
            ],
            interval_s,
        )
        writer = _TierWriter(
            settings, camera,
            interval_s=interval_s, window_start=window_start, window_end=window_end,
            cell_w=cell_w, cell_h=cell_h, sidecar_conn=sidecar_conn,
            stats=profile.stats, canvas_cache=profile.canvas_cache, use_canvas_cache=True,
        )
        writer.resume(through if through is not None else on_grid[0].timestamp)
        live_derived: list[_TierWriter] = []
        if scrub.derived_from_live_edge:
            live_derived = await _open_derived_writers(
                settings, camera, drive_interval_s=interval_s,
                live_since=through if through is not None else on_grid[0].timestamp,
                frigate_conn=frigate_conn, sidecar_conn=sidecar_conn, now=now, profile=profile,
            )
        accepted = await writer.feed(on_grid)
        profile.stats.tap_cells += accepted
        await writer.flush()
        await _feed_live_derived(live_derived, on_grid, interval_s, camera, profile.stats)
        for dw in live_derived:
            try:
                await dw.flush()
            except Exception:
                db.rollback_quietly(dw.conn)
                db.log_db_failure(
                    logger, "scrub: flushing derived %gs tier for %s failed",
                    dw.interval_s, camera, level=logging.WARNING,
                )
        return accepted
    finally:
        # Accepted frames are hard-linked into the cell store by now; the
        # scratch copies go either way.
        tap.release(frames)


async def generate_backfill(
    settings: Settings,
    camera: str,
    *,
    budget: int,
    frigate_conn: sqlite3.Connection,
    sidecar_conn: sqlite3.Connection,
    now: float,
    profile: SourceProfile,
    sem: asyncio.Semaphore,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Fill history behind the live edge with whatever budget is left.

    Recent tier first -- it is what someone scrubbing the last day sees -- then
    the coarser aged tier.

    Every tier gets a guaranteed slice of the budget rather than drawing from one
    shared pool. Under the shared pool the tiers after the first hungry one were
    never reached at all: on this deployment the aged tier had tens of hours of
    holes on nine of ten cameras and consumed the whole budget every cycle, so a
    second tier could sit empty indefinitely. Unused slices roll forward, so a
    tier with no holes still donates its share to the next.

    `deadline` (a `time.monotonic()` instant) is checked per-segment, not just
    once per camera in the caller's own loop -- a single tier's segment budget
    is otherwise unbounded in wall time, and measured live, one 12-segment
    batch alone took ~13s, which blew straight through a floor reserved for
    the pass that runs after backfill in the same cycle.
    """
    gop_s = await camera_gop_seconds(
        settings, camera, frigate_conn=frigate_conn, profile=profile
    )
    plan = [(i, ws, we) for i, ws, we in tier_plan(settings, now, gop_s) if we > ws]
    if not plan or budget <= 0:
        return {"camera": camera, "segments": 0, "new_frames": 0, "backfilled": False}

    per_tier = max(1, budget // len(plan))
    segments = 0
    frames = 0
    remaining = budget
    # Two rounds. The first hands every tier a floor, so no tier can be starved
    # by a hungrier one ahead of it. The second offers whatever nobody needed
    # back in plan order, so an idle tier still donates to the recent tier --
    # a floor alone would have permanently halved the live tier's share on a
    # deployment whose aged window holds no recordings at all.
    for floor_only in (True, False):
        for interval_s, w_start, w_end in plan:
            if remaining <= 0 or (deadline is not None and time.monotonic() >= deadline):
                break
            alloc = min(remaining, per_tier) if floor_only else remaining
            result = await _backfill_tier(
                settings, camera,
                interval_s=interval_s,
                window_start=w_start, window_end=w_end,
                budget=alloc,
                frigate_conn=frigate_conn, sidecar_conn=sidecar_conn,
                profile=profile, sem=sem, deadline=deadline,
                # Every tier after the first is cropped from the recent
                # tier's sheets where those exist (`generate_aged_tier`).
                decimated_from=plan[0][0] if (interval_s, w_start, w_end) != plan[0] else None,
            )
            segments += result["segments"]
            frames += result["new_frames"]
            remaining -= result["segments"]

    return {
        "camera": camera,
        "segments": segments,
        "new_frames": frames,
        # Used its whole share: there is more history behind this camera, so the
        # loop shouldn't sit idle for a full interval before the next cycle.
        "backfilled": budget > 0 and remaining <= 0,
    }


def _is_whole_multiple(numerator: float, denominator: float) -> bool:
    if denominator <= 0:
        return False
    ratio = numerator / denominator
    return abs(ratio - round(ratio)) < 1e-6 and round(ratio) >= 1


@dataclass
class _ScanResult:
    """How a `_decimate_source` call ended, for callers that must tell "this
    span holds nothing" from "the deadline stopped the scan"."""

    #: Every source sheet in the window was looked at (no deadline stop).
    complete: bool = False


async def _decimate_source(
    sidecar_conn: sqlite3.Connection,
    cache_dir: Path,
    camera: str,
    *,
    finer_interval_s: float,
    derived_interval_s: float,
    window_start: float,
    window_end: float,
    work_dir: Path,
    deadline: float | None = None,
    stats: CycleStats | None = None,
    read_errors: list[Path] | None = None,
    min_sheets: int = 0,
    scan: _ScanResult | None = None,
) -> list[grid.Frame]:
    """Select every Nth already-published cell of `finer_interval_s`'s sheets
    landing on `derived_interval_s`'s epoch grid, cropped to its own temp file.

    A sheet that can't be read (truncated, briefly locked, out of file
    handles) is logged and skipped; when `read_errors` is given its path is
    appended there too, so a caller can tell "nothing here" from "couldn't
    look".

    No ffmpeg involved -- the source is a finer decode tier's own published
    sheet image, sliced with PIL. Grid alignment is exact: a finer tier's
    sheet `start_ts` is itself epoch-grid-aligned (bucket contiguity
    guarantees it), so cell k's timestamp is exactly
    `start_ts + k * finer_interval_s`, and it lands on the derived grid iff
    `round(cell_t / finer_interval_s) % ratio == 0`.

    `deadline`, when given, is checked once per source sheet. A single call
    can otherwise cover thousands of sheets (a coarse derived interval
    decimating from the whole retention window on its first-ever run) and
    run for as long as opening and cropping every one of them takes, with no
    regard for the caller's own budget -- the same class of problem the
    per-segment backfill deadline check exists to fix, one level up.

    `min_sheets` source sheets are opened regardless of the deadline (sheets
    holding no wanted cell cost nothing and don't count). Pass 3 sets it for
    the first span of a camera's turn, so a turn whose setup used up its
    share still decimates something: without it such a camera logged
    `tried=0` every cycle and never moved. `scan`, when given, records
    whether every sheet was looked at.
    """
    ratio = round(derived_interval_s / finer_interval_s)
    sheets = db.list_scrub_sheets(
        sidecar_conn, camera, window_start, window_end, interval=finer_interval_s
    )
    frames: list[grid.Frame] = []
    opened = 0
    for sheet in sheets:
        if opened >= min_sheets and deadline is not None and time.monotonic() >= deadline:
            break
        img_path = cache_dir / sheet["path"]
        cols = sheet["cols"]
        cell_w, cell_h = sheet["cell_w"], sheet["cell_h"]
        wanted: list[tuple[int, float]] = []
        for k in range(sheet["count"]):
            cell_t = sheet["start_ts"] + k * finer_interval_s
            if not (window_start <= cell_t < window_end):
                continue
            if round(cell_t / finer_interval_s) % ratio:
                continue
            wanted.append((k, cell_t))
        # Decided before the image is touched: most sheets overlapping the
        # window hold no cell on the derived grid, and opening one costs a full
        # decode of a multi-megapixel image.
        if not wanted or not img_path.exists():
            continue

        def _slice_sheet(
            img_path: Path = img_path,
            wanted: list[tuple[int, float]] = wanted,
            cols: int = cols,
            cell_w: int = cell_w,
            cell_h: int = cell_h,
            base: int = len(frames),
        ) -> list[grid.Frame]:
            # PIL decode + N crops + N JPEG encodes per sheet is real CPU and
            # disk time; on a worker thread so the event loop (proxy video
            # range requests included) keeps serving while a derived tier
            # catches up.
            out_frames: list[grid.Frame] = []
            if stats is not None:
                stats.pil_decodes += 1
            with Image.open(img_path) as im:
                rgb = im.convert("RGB")
                for k, cell_t in wanted:
                    row, col = divmod(k, cols)
                    crop = rgb.crop(
                        (col * cell_w, row * cell_h, (col + 1) * cell_w, (row + 1) * cell_h)
                    )
                    out = work_dir / f"{k:06d}-{base + len(out_frames):06d}.jpg"
                    crop.save(out, format="JPEG", quality=90)
                    if stats is not None:
                        stats.pil_cell_encodes += 1
                    out_frames.append(grid.Frame(timestamp=cell_t, path=str(out)))
            return out_frames

        opened += 1
        try:
            frames.extend(await asyncio.to_thread(_slice_sheet))
        except OSError as exc:
            logger.warning(
                "scrub: could not read source sheet %s for decimation: %s", img_path, exc
            )
            if read_errors is not None:
                read_errors.append(img_path)
            continue
    else:
        if scan is not None:
            scan.complete = True
    frames.sort(key=lambda f: f.timestamp)
    return frames


async def _open_derived_writer(
    settings: Settings,
    camera: str,
    *,
    interval_s: float,
    frigate_conn: sqlite3.Connection,
    sidecar_conn: sqlite3.Connection,
    now: float,
    profile: SourceProfile,
) -> tuple[_TierWriter, float | None, float]:
    """Build and resume the writer for one derived tier.

    The single place a derived writer is constructed -- Pass 3
    (`generate_derived_tier`) and the live edge (`_open_derived_writers`) must
    agree on window, geometry, canvas-cache use and resume point, or they would
    fight over the same buckets. Returns `(writer, since, resume_since)`: the
    tier's `latest_generated_through` (None when it has no data) and where the
    writer was resumed.
    """
    retention_cutoff = now - settings.scrub.retention_days * 86400
    cell_w, cell_h = await camera_cell_size(
        settings, camera, frigate_conn=frigate_conn, profile=profile
    )
    writer = _TierWriter(
        settings, camera, interval_s=interval_s,
        window_start=retention_cutoff, window_end=now,
        cell_w=cell_w, cell_h=cell_h, sidecar_conn=sidecar_conn, stats=profile.stats,
    )
    since = db.latest_generated_through(sidecar_conn, camera, interval_s)
    resume_since = since if since is not None else retention_cutoff
    writer.resume(resume_since)
    return writer, since, resume_since


async def _open_derived_writers(
    settings: Settings,
    camera: str,
    *,
    drive_interval_s: float,
    live_since: float,
    frigate_conn: sqlite3.Connection,
    sidecar_conn: sqlite3.Connection,
    now: float,
    profile: SourceProfile,
) -> list[_TierWriter]:
    """Writers for the derived tiers the live edge can feed.

    A derived interval qualifies when Pass 3 would build it from the recent
    tier (`_is_whole_multiple`) and the tier's next slot is at or after where
    the live edge resumes. The second condition matters: a writer drops everything
    at or behind the newest slot it holds, and Pass 3 resumes from the tier's
    `generated_through`, so feeding frames from the edge into a tier that is
    still behind (cold start, restart, Pass 3 starved by a deadline) would
    jump it forward and strand the span in between for good. Such a tier is
    left to Pass 3 until it catches up.
    """
    writers: list[_TierWriter] = []
    for interval_s in settings.scrub.derived_intervals_s:
        if not _is_whole_multiple(interval_s, drive_interval_s):
            continue
        through = db.latest_generated_through(sidecar_conn, camera, interval_s)
        # `through` is the last stored cell's timestamp; its next slot must not
        # fall before the live edge, or it sits in segments Pass 1 already
        # consumed -- only Pass 3 can still fill it, and feeding a later slot
        # first would strand it.
        if through is None or (round(through / interval_s) + 1) * interval_s < live_since:
            continue
        writer, _since, _resume = await _open_derived_writer(
            settings, camera, interval_s=interval_s,
            frigate_conn=frigate_conn, sidecar_conn=sidecar_conn, now=now, profile=profile,
        )
        writers.append(writer)
    return writers


async def generate_derived_tier(
    settings: Settings,
    camera: str,
    *,
    interval_s: float,
    frigate_conn: sqlite3.Connection,
    sidecar_conn: sqlite3.Connection,
    now: float,
    profile: SourceProfile,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Advance one derived tier for `camera` by decimating already-published
    decode-tier sheets (recent/aged) rather than sampling ffmpeg.

    Records buckets/sheets exactly like a decode tier, via the same
    `_TierWriter` -- the only difference is where the frames come from.
    """
    scrub = settings.scrub
    retention_cutoff = now - scrub.retention_days * 86400
    gop_s = profile.gop_s.get(camera)
    if gop_s is None:
        # Decimation runs after live-edge/backfill in generate_cycle, which
        # always probe first -- but a direct caller (CLI, test) can hit this
        # against a cold profile, so fall back rather than assume it's set.
        gop_s = await camera_gop_seconds(
            settings, camera, frigate_conn=frigate_conn, profile=profile
        )
    decode_plan = [
        (iv, ws, we)
        for iv, ws, we in tier_plan(settings, now, gop_s)
        if we > ws and iv <= interval_s and _is_whole_multiple(interval_s, iv)
    ]
    if not decode_plan:
        return {"camera": camera, "interval_s": interval_s, "new_frames": 0}

    writer, since, resume_since = await _open_derived_writer(
        settings, camera, interval_s=interval_s,
        frigate_conn=frigate_conn, sidecar_conn=sidecar_conn, now=now, profile=profile,
    )
    # Where decimation starts reading. `since` is the last derived cell
    # already stored, so a source window opening *at* it selects that cell
    # again -- and `_decimate_source` decodes the whole source sheet around it
    # to do so, only for `feed` to discard the result as seen. Start half a
    # derived interval later instead: the next wanted cell is a full interval
    # on, and half an interval is slack against float noise in cell
    # timestamps (`start_ts + k * finer`).
    read_from = resume_since + interval_s / 2 if since is not None else resume_since

    new_frames = 0
    with tempfile.TemporaryDirectory(prefix="derive-", dir=_work_root(scrub.cache_dir)) as td:
        work_dir = Path(td)
        for finer_interval, seg_ws, seg_we in decode_plan:
            span_start = max(seg_ws, retention_cutoff, read_from)
            span_end = min(seg_we, now)
            if span_end <= span_start:
                continue
            frames = await _decimate_source(
                sidecar_conn, scrub.cache_dir, camera,
                finer_interval_s=finer_interval, derived_interval_s=interval_s,
                window_start=span_start, window_end=span_end, work_dir=work_dir,
                deadline=deadline, stats=profile.stats,
            )
            if frames:
                await writer.feed(frames)
                new_frames += len(frames)
            if deadline is not None and time.monotonic() >= deadline:
                break
    await writer.flush()
    return {"camera": camera, "interval_s": interval_s, "new_frames": new_frames}


async def generate_aged_tier(
    settings: Settings,
    camera: str,
    *,
    frigate_conn: sqlite3.Connection,
    sidecar_conn: sqlite3.Connection,
    now: float,
    profile: SourceProfile,
    deadline: float | None = None,
    min_sheets: int = 0,
) -> dict[str, Any]:
    """Produce aged-tier buckets/sheets by decimating the recent tier's
    already-published sheets, rather than decoding them with ffmpeg
    (`generate_backfill`).

    The recent tier already holds every frame the aged tier needs -- the
    live-edge pass fills it at `recent_interval_s`, finer than
    `aged_interval_s` by construction (`tier_plan`) -- and on a box with no
    decode headroom to spare (measured on prod: backfill reserving the aged
    tier its own slice starved the live edge, lag climbing 20 s/cycle every
    cycle), a PIL crop-and-retile off cells already on disk is free by
    comparison. Reuses `_decimate_source`, the same machinery
    `generate_derived_tier` uses for `scrub.derived_intervals_s`.

    Only spans that are (a) inside the aged window (`retention_cutoff` to
    the aged boundary), (b) covered by a recent-tier bucket row, and (c) not
    yet covered by an existing aged bucket are decimated -- matched against
    each recent-tier bucket individually rather than requiring one row to
    cover a whole hole, since the aged window is usually far wider than
    anything the recent tier has ever actually recorded. The remainder of a
    hole -- genuinely no recent-tier data behind it, e.g. older than the
    recent tier has ever reached -- is left alone entirely: there is
    nothing here to decimate from, so `generate_backfill`'s own aged-tier
    pass remains the only way it ever gets covered.

    Registers each decimated span as an ordinary aged bucket/sheet set --
    same `scrub_buckets`/`scrub_sheets` rows a backfill pass would have
    written, `interval_s == aged_interval_s`.

    Every span goes through **one** writer, left open at the end (`flush`,
    never `close`) -- the shape `generate_derived_tier` already uses. A
    writer per span, sealed with `close()`, looked safe ("the span is
    bounded, nothing more will arrive") and was wrong at the trailing edge:
    `_TierWriter.resume` attaches only to a bucket with `complete = 0`, and
    the recent tier's live bucket grows by about `live_edge_interval_s`
    every tick, so each tick opened a *new* hole immediately after the one
    just sealed. Unable to attach, it started a fresh bucket at its own
    span start -- and since sheet starts derive from the bucket start, the
    tier published one sheet per tick instead of growing one sheet to
    `sheet_cols * sheet_rows`. Measured on prod before this fix: 16,057
    sheets on one camera's 5s tier where an aligned grid needs ~1,260,
    13,169 of them holding 4 cells on a 96-cell canvas -- 27.8 KB/cell
    against the 1s tier's 12.9, and 24x the sheet requests a drag costs.

    Interior buckets still get sealed, by `feed`'s own gap detection when a
    later non-contiguous span arrives (§5.2) -- which is where that decision
    belongs, since it is the only place that knows whether two spans are
    actually adjacent on the grid.

    `min_sheets` > 0 makes the first live span run even if `deadline` has
    already passed, opening that many source sheets (see `_decimate_source`):
    Pass 3 sets it so every camera's turn moves its tier forward, however
    little time setup left. The result reports `tried` and `spans` (live
    spans) so the cycle can log a turn that ran out of time.
    """
    scrub = settings.scrub
    setup_started = time.monotonic()
    gop_s = profile.gop_s.get(camera)
    if gop_s is None:
        # generate_cycle's Pass 1 always probes first, via generate_live_edge
        # -> camera_gop_seconds; a direct caller (generate_camera, CLI,
        # tests) can still hit this against a cold profile.
        gop_s = await camera_gop_seconds(
            settings, camera, frigate_conn=frigate_conn, profile=profile
        )
    plan = tier_plan(settings, now, gop_s)
    if len(plan) < 2:
        # Collapsed plan (§ tier_plan): no separate aged tier exists at all.
        return {"camera": camera, "new_frames": 0}
    recent_interval_s = plan[0][0]
    aged_interval_s, retention_cutoff, boundary = plan[1]
    if boundary <= retention_cutoff:
        return {"camera": camera, "new_frames": 0}

    holes = uncovered_spans(sidecar_conn, camera, aged_interval_s, retention_cutoff, boundary)
    if not holes:
        return {"camera": camera, "new_frames": 0}
    hole_desc = f"{len(holes)} hole(s) first={holes[0][0]:.2f}-{holes[0][1]:.2f}"

    # Not filtered on the bucket-row `complete` flag: that marks a bucket as
    # sealed (never receiving more frames), which the live-edge's own
    # trailing recent-tier bucket usually isn't -- it keeps extending toward
    # now every cycle and would otherwise never qualify. What decimation
    # actually needs is real cells on disk behind the span, which a bucket
    # row's `[start_ts, end_ts)` describes regardless of the flag.
    recent_rows = sidecar_conn.execute(
        "SELECT start_ts, end_ts FROM scrub_buckets WHERE camera = ? AND interval_s = ? "
        "ORDER BY start_ts",
        (camera, recent_interval_s),
    ).fetchall()
    if not recent_rows:
        logger.info(
            "scrub: aged tier %s: %s but no %gs recent-tier buckets to decimate from",
            camera, hole_desc, recent_interval_s,
        )
        return {"camera": camera, "new_frames": 0}

    cell_w, cell_h = await camera_cell_size(
        settings, camera, frigate_conn=frigate_conn, profile=profile
    )

    # A hole is matched against each recent-tier bucket row rather than
    # requiring one row to cover it whole: the aged window
    # (retention_cutoff .. boundary) is usually far wider than anything the
    # recent tier has ever actually recorded, e.g. on a deployment still
    # inside its first retention_days -- most of that width has no data at
    # all (recent tier included) and must stay a genuine hole for backfill,
    # but the sub-span that a recent bucket *does* cover should still be
    # decimated instead of ffmpeg-decoded.
    #
    # Materialised and sorted up front rather than streamed from the nested
    # loop, because one writer now spans them all and `feed` drops anything
    # at or behind the newest slot it has stored: fed out of order, a span
    # would be silently discarded instead of bucketed. Built by a sweep, not a
    # hole x row comprehension: see `_intersect_spans`.
    spans = _intersect_spans(holes, [(r["start_ts"], r["end_ts"]) for r in recent_rows])
    if not spans:
        logger.info(
            "scrub: aged tier %s: %s but none overlap a %gs recent-tier bucket "
            "(%d recent rows, first=%.2f last_end=%.2f)",
            camera, hole_desc, recent_interval_s, len(recent_rows),
            recent_rows[0]["start_ts"], recent_rows[-1]["end_ts"],
        )
        return {"camera": camera, "new_frames": 0}

    # Spans that already decimated to nothing are skipped: left in, they sit
    # at the head of the sorted list and re-spend the budget every cycle.
    # Measured on prod (street, 2026-10-24..28): 116 such spans tried per
    # cycle, zero frames, deadline -- the tier made no progress for 4 days.
    # Matched by containment, not equality: the oldest span starts at the
    # retention cutoff, which moves every cycle, so an exact tuple never
    # matches again. Marks expire after `_DEAD_SPAN_TTL_S`, and ones that no
    # longer overlap any span are dropped, so the map can't outgrow the window.
    dead = profile.dead_aged_spans.setdefault(camera, {})
    live_spans = _live_aged_spans(spans, dead, time.monotonic())

    # Window is the whole aged tier, not one span: this writer outlives each
    # of them, and `feed`'s own bounds check would otherwise throw away every
    # span but the first.
    writer = _TierWriter(
        settings, camera, interval_s=aged_interval_s,
        window_start=retention_cutoff, window_end=boundary,
        cell_w=cell_w, cell_h=cell_h, sidecar_conn=sidecar_conn, stats=profile.stats,
        canvas_cache=profile.canvas_cache, use_canvas_cache=True,
    )
    # Resumed at the first span that actually yields frames, not at spans[0]:
    # last cycle's open bucket ends where the last FED span did, and a dead
    # span ahead of it made `resume` miss it -- so every cycle opened a fresh
    # bucket and left a part-filled sheet behind (6 adjacent open buckets in
    # 6 cycles on prod's street camera).
    resumed = False
    resume_before = attached = None

    new_frames = 0
    spans_tried = spans_with_frames = frames_in = accepted_total = 0
    deadline_hit = False
    setup_s = time.monotonic() - setup_started
    with tempfile.TemporaryDirectory(prefix="age-", dir=_work_root(scrub.cache_dir)) as td:
        work_dir = Path(td)
        for span in live_spans:
            span_start, span_end = span
            # The first span of a guaranteed turn runs regardless (see
            # `min_sheets` above); every later one only with time left.
            guaranteed = spans_tried == 0 and min_sheets > 0
            if not guaranteed and deadline is not None and time.monotonic() >= deadline:
                deadline_hit = True
                break
            spans_tried += 1
            read_errors: list[Path] = []
            scan = _ScanResult()
            frames = await _decimate_source(
                sidecar_conn, scrub.cache_dir, camera,
                finer_interval_s=recent_interval_s, derived_interval_s=aged_interval_s,
                window_start=span_start, window_end=span_end, work_dir=work_dir,
                deadline=deadline, stats=profile.stats, read_errors=read_errors,
                min_sheets=min_sheets if guaranteed else 0, scan=scan,
            )
            if not frames:
                # Empty because the deadline cut the source scan short, or
                # because a sheet couldn't be read, says nothing about the
                # span; only a fully scanned, error-free empty one is dead.
                past = deadline is not None and time.monotonic() >= deadline
                if not read_errors and (scan.complete or not past):
                    dead[span] = time.monotonic()
                if past:
                    deadline_hit = True
                    break
                continue
            if not resumed:
                writer.resume(span_start)
                resume_before = writer._generated_through
                attached = writer._bucket_start is not None
                resumed = True
            spans_with_frames += 1
            frames_in += len(frames)
            accepted_total += await writer.feed(frames)
            new_frames += len(frames)
    # Publishes the still-filling sheet and leaves its bucket open, including
    # when the loop stopped on the deadline: cells live under `cache_dir`, not
    # `work_dir`, so this is safe outside the temp directory.
    await writer.flush()
    # One line per camera per cycle that had aged-tier work (a non-empty span
    # list), which is also every cycle a tier is stuck: `frames_in` > 0 with
    # `accepted` == 0 means `feed` is rejecting what the source returns
    # (resume slot / window), `frames_in` == 0 means the source sheets are
    # missing or off the grid.
    # `setup_s` is the time spent before the first span and `turn_s` what the
    # deadline allowed from the start: setup_s close to turn_s is a camera
    # whose turn goes on bookkeeping rather than decimation.
    logger.info(
        "scrub: aged tier %s: %s spans=%d dead=%d first=%.2f-%.2f tried=%d with_frames=%d "
        "source_frames=%d fed_accepted=%d resume_attached=%s resume_before=%s "
        "resume_after=%s setup_s=%.2f turn_s=%s%s",
        camera, hole_desc, len(spans), len(spans) - len(live_spans),
        spans[0][0], spans[0][1], spans_tried, spans_with_frames, frames_in,
        accepted_total, attached,
        f"{resume_before:.2f}" if resume_before is not None else "-",
        f"{writer._generated_through:.2f}" if resumed else "-",
        setup_s,
        f"{deadline - setup_started:.2f}" if deadline is not None else "-",
        " deadline" if deadline_hit else "",
    )
    # Starved = had live work but no time to try any of it, which a turn with
    # `min_sheets` > 0 can no longer be.
    return {
        "camera": camera,
        "new_frames": new_frames,
        "starved": deadline_hit and spans_tried == 0,
        "deadline_hit": deadline_hit,
        "tried": spans_tried,
        "spans": len(live_spans),
    }


async def generate_derived(
    settings: Settings,
    camera: str,
    *,
    frigate_conn: sqlite3.Connection,
    sidecar_conn: sqlite3.Connection,
    now: float,
    profile: SourceProfile,
    deadline: float,
) -> dict[str, Any]:
    """Advance every configured derived tier for `camera`, stopping at `deadline`.

    Runs last in a generation cycle (after live-edge and backfill), consuming
    only whatever's left of the tick's deadline -- decimation is cheap PIL
    crops off already-published sheets, not ffmpeg, so it never competes with
    the two decode passes for the concurrency-limited resource.
    """
    total_frames = 0
    tiers_touched = 0
    for interval_s in settings.scrub.derived_intervals_s:
        if time.monotonic() >= deadline:
            break
        result = await generate_derived_tier(
            settings, camera, interval_s=interval_s,
            frigate_conn=frigate_conn, sidecar_conn=sidecar_conn,
            now=now, profile=profile, deadline=deadline,
        )
        total_frames += result["new_frames"]
        tiers_touched += 1
    return {"camera": camera, "new_frames": total_frames, "tiers_touched": tiers_touched}


async def generate_cycle(
    settings: Settings,
    *,
    now: float | None = None,
    profile: SourceProfile | None = None,
    backfill_deadline: float | None = None,
) -> list[dict[str, Any]]:
    """One generation pass across all opted-in cameras (§5.4).

    Pass a `profile` to keep measured stream properties between cycles; without
    one every cycle re-probes each camera's GOP and aspect, which is two ffprobe
    calls per camera against an ~80s cycle. Callers that want isolation (tests,
    one-shot CLI runs) simply omit it.

    `backfill_deadline` is a `time.monotonic()` instant the backfill phase must
    stop by, on top of its own `backfill_time_budget_s`. The generation loop
    passes its next tick, which is what keeps the trailing-window pass on cadence:
    backfill gets the time left in the tick rather than the tick getting whatever
    is left after backfill. Omit it and the phase is bounded by its own budget
    alone, which is what the CLI's one-shot run wants.
    """
    import time as _time

    now = now if now is not None else _time.time()
    started = _time.monotonic()
    scrub = settings.scrub
    sem = asyncio.Semaphore(scrub.ffmpeg_concurrency)
    profile = profile if profile is not None else SourceProfile()
    profile.stats = stats = CycleStats()
    tap_cpu0 = profile.live_tap.cpu_seconds() if profile.live_tap is not None else 0.0

    conn = db.open_joined(
        settings.frigate.db_path, settings.sidecar.db_path,
        busy_timeout_ms=SCRUB_BUSY_TIMEOUT_MS,
    )
    try:
        cameras = list(scrub.cameras) or [
            r["camera"] for r in conn.execute("SELECT DISTINCT camera FROM recordings").fetchall()
        ]
        if not scrub.cameras:
            # Renamed cameras leave recordings rows under the old name for the
            # whole retention window; don't generate for ghosts.
            from marcellus.zones import configured_camera_names

            configured = configured_camera_names(settings.frigate.config_path)
            if configured is not None:
                cameras = [c for c in cameras if c in configured]
        if not cameras:
            return []

        if not profile.cache_sizing_logged:
            profile.cache_sizing_logged = True
            if 0 < scrub.canvas_cache_sheets < 2 * len(cameras):
                logger.info(
                    "scrub: canvas_cache_sheets=%d is below 2 x %d cameras (recent + aged "
                    "sheets grow every tick); the cache will thrash -- raise it to %d "
                    "(about 37 MB per sheet at 480x270 cells)",
                    scrub.canvas_cache_sheets, len(cameras), 2 * len(cameras),
                )

        totals: dict[str, dict[str, Any]] = {
            c: {"camera": c, "segments": 0, "new_frames": 0, "backfilled": False}
            for c in cameras
        }

        def _merge(camera: str, result: dict[str, Any]) -> None:
            totals[camera]["segments"] += result.get("segments", 0)
            totals[camera]["new_frames"] += result.get("new_frames", 0)
            totals[camera]["backfilled"] |= result.get("backfilled", False)

        # Pass 1: every camera's live edge, before any camera's history. Doing
        # both per camera meant the last camera in the list waited out every
        # earlier camera's backfill before its edge was touched at all.
        #
        # Bounded by `live_edge_deadline`, checked between cameras and between
        # segments (never mid-segment -- an ffmpeg child is not interrupted) so
        # that even a live edge slow enough to eat the whole tick (measured
        # live: 16-20s cycles against a 20s tick, decoding every frame for
        # cameras whose GOP is coarser than `recent_interval_s`) still leaves
        # `backfill_min_share_s` on the clock for Pass 2. Without this, the
        # 1s cameras never got their aged tier: backfill's window had always
        # already closed by the time Pass 1 finished.
        #
        # Uses the caller's tick (`backfill_deadline`) when given, else this
        # cycle's own `live_edge_interval_s` from now -- deliberately *not*
        # `backfill_time_budget_s`, which is a separate, much shorter knob
        # that must not also throttle the live edge.
        tick_end = (
            backfill_deadline if backfill_deadline is not None
            else started + scrub.live_edge_interval_s
        )
        # Subtract Pass 3's reserve too: backfill's own floor sits at
        # `deadline - reserve`, so a live edge that stops only
        # `backfill_min_share_s` before the tick end would still hand backfill
        # almost nothing (measured on prod: 20 s tick, 5 s reserve -> 1 s).
        pass3_reserve = min(scrub.derive_time_reserve_s, scrub.backfill_time_budget_s / 2)
        # `backfill_min_share_s <= 0` switches the live-edge deadline off
        # entirely (the pre-#85 behaviour): on a box with no decode headroom
        # (prod: 4 cores shared with Frigate, cycles already fill the tick)
        # any slice carved out here starves the live edge -- measured lag
        # climbing ~20 s per cycle -- so the operator must be able to hand the
        # whole tick back to the edge while the aged tier is produced another
        # way (decimation of the recent tier, see `generate_derived_tier`).
        #
        # With the share at 0 the edge is still bounded by the tick, less
        # `decimation_min_share_s`: no deadline at all let a contended box run
        # Pass 1 for 90-170 s against a 20 s tick (every segment of every camera
        # decoded at the pace the box allowed), and Pass 2/3 started long past
        # their own deadlines. Cut-off cameras rotate to the front via
        # `live_edge_cursor`, so none starves; throughput per wall second is
        # unchanged, the work just arrives in tick-sized instalments.
        live_edge_deadline: float | None
        if scrub.backfill_min_share_s > 0:
            live_edge_deadline = tick_end - pass3_reserve - scrub.backfill_min_share_s
        elif scrub.decimation_min_share_s > 0:
            live_edge_deadline = tick_end - scrub.decimation_min_share_s
        else:
            live_edge_deadline = None
        pass1_started = _time.monotonic()
        start_le = profile.live_edge_cursor % len(cameras)
        order_le = cameras[start_le:] + cameras[:start_le]
        served_le = 0
        for camera in order_le:
            # Always run at least one camera per cycle, even past the
            # deadline, so the live edge itself can never be starved -- and give
            # that camera at least its newest segment below, since the segment
            # loop checks the deadline before its first segment too.
            if (
                live_edge_deadline is not None
                and served_le > 0
                and _time.monotonic() >= live_edge_deadline
            ):
                break
            served_le += 1
            try:
                _merge(camera, await generate_live_edge(
                    settings, camera, frigate_conn=conn, sidecar_conn=conn,
                    now=now, profile=profile, sem=sem, deadline=live_edge_deadline,
                    min_segments=1 if served_le == 1 else 0,
                ))
            except Exception:
                _camera_failed(conn, "live edge", camera, totals)
        profile.live_edge_cursor = start_le + served_le
        stats.pass1_s = _time.monotonic() - pass1_started
        if served_le < len(cameras):
            logger.info(
                "scrub: live-edge cut short (%d/%d cameras done)", served_le, len(cameras)
            )

        # Pass 2: backfill on genuine leftovers. Bounded by wall clock as well
        # as segment count -- how long a segment takes depends on the box, and
        # an over-long cycle delays the next live-edge pass, which is what let
        # the edge slip behind in the first place.
        pass2_started = _time.monotonic()
        share = max(1, scrub.backfill_segments_per_cycle // len(cameras))
        deadline = _time.monotonic() + scrub.backfill_time_budget_s
        if backfill_deadline is not None:
            deadline = min(deadline, backfill_deadline)
        # Backfill gets everything up to `deadline` minus a reserved floor for
        # Pass 3 below -- without this, backfill's own demand doesn't reliably
        # hit zero (a couple of cameras can have a persistent small trickle of
        # real holes every cycle) and it consumes the whole shared deadline
        # every time, so decimation never runs at all. Measured live: backfill
        # alone burned the full 22s default on 4 of 10 cameras, and derived-tier
        # generation got zero cycles across several minutes of real operation.
        # Capped at half of backfill's own budget: a reserve configured larger
        # than the budget itself (or a test/deployment with a tiny budget)
        # must not eliminate backfill's own cushion entirely, which would
        # break its "the first camera in rotation is always attempted" floor
        # -- clamping `max(monotonic(), ...)` to "now" collapses that cushion
        # to zero and races the very next statement's own clock read.
        reserve = min(scrub.derive_time_reserve_s, scrub.backfill_time_budget_s / 2)
        backfill_deadline_own = deadline - reserve
        # Start where the last cycle stopped. The deadline below routinely cuts
        # this loop off part-way -- one camera spending its whole share can take
        # half the budget -- and restarting at cameras[0] every cycle meant the
        # tail was never reached at all: measured on this deployment, four of ten
        # cameras had never been backfilled once, each still sitting behind a
        # single untouched 72h hole.
        start = profile.backfill_cursor % len(cameras)
        order = cameras[start:] + cameras[:start]
        served = 0
        for camera in order:
            if _time.monotonic() >= backfill_deadline_own:
                break
            served += 1
            try:
                _merge(camera, await generate_backfill(
                    settings, camera, budget=share, frigate_conn=conn, sidecar_conn=conn,
                    now=now, profile=profile, sem=sem, deadline=backfill_deadline_own,
                ))
            except Exception:
                _camera_failed(conn, "backfill", camera, totals)
        profile.backfill_cursor = start + served
        stats.pass2_s = _time.monotonic() - pass2_started

        # Pass 3: aged-tier decimation, then derived tiers, both decimated
        # from already-published decode-tier sheets -- no ffmpeg, so this
        # eats whatever live-edge+backfill left of the tick's deadline, plus
        # the floor reserved above (priority: live-edge > backfill >
        # decimation, but decimation is guaranteed to run every cycle rather
        # than only when backfill happens to idle).
        #
        # Retirement of stale recent-tier buckets runs here too, once per
        # camera, after this camera's own aged-tier decimation -- not in
        # Pass 1 (`generate_live_edge` no longer retires at all). Retirement
        # is gated on the aged tier already covering the stale span, and it's
        # this pass's own decimation call that most often just produced it;
        # retiring in Pass 1 would defer every retirement to the cycle after
        # the one that actually earned it, and with `retention_days` at 7 and
        # the recent tier at ~8 GB/day, an un-retired recent tier piles up
        # forever.
        pass3_started = _time.monotonic()
        # Pass 3 shares backfill's `deadline`, which a late cycle has already
        # passed by the time it gets here: the check below then skipped every
        # camera, every cycle (measured on prod: pass3=0.00s for as long as the
        # box was contended, aged and derived tiers stalled outright). Floor it
        # at `decimation_min_share_s` from now; when the cycle is on time the
        # normal deadline is later than that and nothing changes.
        pass3_deadline = deadline
        if scrub.decimation_min_share_s > 0:
            pass3_deadline = max(deadline, pass3_started + scrub.decimation_min_share_s)
        retention_cutoff = now - scrub.retention_days * 86400
        effective_boundary = max(now - scrub.aged_after_h * 3600, retention_cutoff)
        # Start where the last cycle stopped, like the other two passes: a floor
        # of a few seconds covers only a camera or two, and restarting at
        # cameras[0] every cycle would let the tail starve.
        #
        # Each camera's turn gets a share of what is left -- the remaining time
        # over the cameras still to go -- not the whole pass deadline, and every
        # camera that got a turn counts as served whether or not it made
        # progress. Before, one camera's setup could use the entire pass: on
        # production a camera with 2,878 aged-tier holes spent every cycle
        # building its span list, logged tried=0, was treated as "not served"
        # and so led the next cycle too -- for days no camera after it in the
        # rotation was decimated at all. A turn's unused share flows to the
        # cameras after it, and a second round hands whatever is still left to
        # the cameras whose turn ran out, so a camera with a backlog still gets
        # the idle time the others don't need. (The "not served" rule existed
        # because a camera reached after a hungry one had no time left at all
        # and was rotated to the back; with shares no turn starts empty.)
        start_d = profile.decimation_cursor % len(cameras)
        order_d = cameras[start_d:] + cameras[:start_d]
        served_d = 0
        # camera -> (turns, spans tried, live spans at the last turn), for
        # turns that ran out of time with work left; logged with the cycle.
        out_of_time: dict[str, tuple[int, int, int]] = {}

        async def _pass3_turn(camera: str, turn_deadline: float, min_sheets: int) -> bool:
            """One camera's aged/derived/retire turn. True when it stopped on
            its own `turn_deadline` with work left (worth a second round)."""
            try:
                aged_started = _time.monotonic()
                try:
                    aged_result = await generate_aged_tier(
                        settings, camera, frigate_conn=conn, sidecar_conn=conn,
                        now=now, profile=profile, deadline=turn_deadline,
                        min_sheets=min_sheets,
                    )
                finally:
                    stats.pass3_aged_s += _time.monotonic() - aged_started
                totals[camera]["new_frames"] += aged_result["new_frames"]
                derived_started = _time.monotonic()
                try:
                    derived_result = await generate_derived(
                        settings, camera, frigate_conn=conn, sidecar_conn=conn,
                        now=now, profile=profile, deadline=turn_deadline,
                    )
                finally:
                    stats.pass3_derived_s += _time.monotonic() - derived_started
                totals[camera]["new_frames"] += derived_result["new_frames"]
                _retire_stale_recent_buckets(
                    conn, scrub.cache_dir, camera, scrub.recent_interval_s,
                    effective_boundary, aged_interval_s=scrub.aged_interval_s,
                    stats=stats,
                )
            except Exception:
                _camera_failed(conn, "aged/derived-tier generation", camera, totals)
                return False
            ran_out = _time.monotonic() >= turn_deadline
            if ran_out and aged_result.get("deadline_hit"):
                turns, tried, _spans = out_of_time.get(camera, (0, 0, 0))
                out_of_time[camera] = (
                    turns + 1, tried + aged_result.get("tried", 0),
                    aged_result.get("spans", 0),
                )
            return ran_out

        unfinished: list[str] = []
        for i, camera in enumerate(order_d):
            turn_started = _time.monotonic()
            if turn_started >= pass3_deadline:
                break
            served_d += 1
            turn_share = (pass3_deadline - turn_started) / (len(order_d) - i)
            # `min_sheets=1`: a turn always decimates at least one source sheet
            # even when setup used its whole share, so no camera can sit at
            # tried=0 forever; the overrun is bounded by one sheet per turn.
            if await _pass3_turn(camera, turn_started + turn_share, min_sheets=1):
                unfinished.append(camera)
        for j, camera in enumerate(unfinished):
            turn_started = _time.monotonic()
            if turn_started >= pass3_deadline:
                break
            turn_share = (pass3_deadline - turn_started) / (len(unfinished) - j)
            await _pass3_turn(camera, turn_started + turn_share, min_sheets=0)
        # Past every camera that had a turn, so the next cycle starts with the
        # first one this cycle didn't reach. When all were reached, still move
        # on by one, so the same camera isn't always first to take a share.
        cursor_from = profile.decimation_cursor
        profile.decimation_cursor = start_d + (served_d if served_d < len(cameras) else 1)
        stats.pass3_s = _time.monotonic() - pass3_started
        # Which cameras ran out of time and how far they got, and that the
        # cursor moved: a camera stuck at the head of the rotation shows up
        # here as the same name with tried=0 and an unchanged cursor.
        pass3_note = (
            f"pass3 cursor {cursor_from % len(cameras)}->"
            f"{profile.decimation_cursor % len(cameras)} "
            f"turns={served_d}/{len(cameras)} second_round={len(unfinished)} out_of_time="
            + (
                ",".join(
                    f"{cam}(turns={t} tried={n} spans={s})"
                    for cam, (t, n, s) in out_of_time.items()
                )
                or "none"
            )
        )

        # One line per cycle. Whether the edge is being held is otherwise only
        # visible by querying the DB and inferring it from timestamps, and the
        # cycle's own duration is the floor on how stale the edge can get: a
        # camera is only touched once per cycle.
        elapsed = _time.monotonic() - started
        live_total = sum(r["segments"] for r in totals.values())
        # Worst across cameras of each camera's *newest* bucket. Taking the max
        # over every row instead measures the oldest backfill bucket in the
        # table, which has nothing to do with whether the edge is being held.
        # Across every interval, not just the configured one: a camera whose
        # source is coarser generates at its own cadence, so filtering on
        # `recent_interval_s` would read its stale rows from before that and
        # report a lag that only ever grows.
        # Only the cameras this cycle generates for: rows cached under a
        # camera's pre-rename name freeze at the rename and would otherwise
        # report a phantom ever-growing lag.
        placeholders = ",".join("?" for _ in cameras)
        lag_row = conn.execute(
            "SELECT MIN(newest) AS furthest FROM ("
            "  SELECT camera, MAX(generated_through) AS newest FROM scrub_buckets"
            f"  WHERE camera IN ({placeholders}) GROUP BY camera"
            ")",
            cameras,
        ).fetchone()
        # Against wall clock at log time, not the cycle's own `now`: a camera
        # serviced at the start of a 500s cycle is 500s stale by the end, and
        # measuring from `now` would report it as current.
        worst_lag = (
            _time.time() - lag_row["furthest"]
            if lag_row and lag_row["furthest"] is not None
            else float("nan")
        )
        # Per-tier coverage, so a tier that has stopped filling is visible in the
        # log rather than only by querying the DB -- which is how the coarse
        # tiers were found sitting empty for a day after they shipped.
        tier_rows = conn.execute(
            "SELECT interval_s, COUNT(*) AS buckets, "
            "       SUM(end_ts - start_ts) / 3600.0 AS hours "
            "FROM scrub_buckets GROUP BY interval_s ORDER BY interval_s"
        ).fetchall()
        tiers = " ".join(
            f"{grid.fmt_time(r['interval_s'])}s={r['hours'] or 0:.1f}h" for r in tier_rows
        )
        if profile.live_tap is not None:
            stats.tap_cpu_s = profile.live_tap.cpu_seconds() - tap_cpu0
        logger.info(
            "scrub: cycle %.0fs, %d cameras (%d backfilled), %d segments, %d frames; "
            "coverage %s; worst live-edge lag %.0fs; %s; %s",
            elapsed, len(cameras), served, live_total,
            sum(r["new_frames"] for r in totals.values()), tiers or "none", worst_lag,
            stats.summary(), pass3_note,
        )
        if worst_lag > elapsed * 3 and elapsed > 0:
            logger.warning(
                "scrub: live edge is %.0fs behind after a %.0fs cycle -- generation is not "
                "keeping up. Narrow scrub.cameras, or raise scrub.recent_interval_s to at "
                "least the cameras' GOP so keyframe extraction is used instead of a full "
                "decode (see the cycle cost in this log).",
                worst_lag, elapsed,
            )
        return list(totals.values())
    finally:
        conn.close()


def sweep_superseded_versions(
    conn: sqlite3.Connection,
    cache_dir: Path,
    *,
    camera: str | None,
    grace_s: float,
    now: float | None = None,
) -> int:
    """Drop still-filling sheet versions that a larger version has replaced.

    A sheet is published once per generation tick while it fills, and every
    version is its own immutable object (§4.3), so the intermediate ones pile up
    until retention removes them days later -- roughly three times the tier's
    steady-state size at the default tick, measured on real footage. Only
    versions that are *both* superseded (a larger count exists for the same
    camera/interval/start) and older than `grace_s` are removed, so a URL from a
    client's most recent index fetch still resolves.

    Complete sheets are never touched: nothing can supersede a full sheet, and
    they are the versions clients keep longest.

    **The grace runs from when a version stopped being current, not from when it
    was published**, and those are far apart whenever a sheet sits as the only
    version of its span for a while -- which is normal, since backfill's
    round-robin may not return to a given hole for many cycles. Measuring from
    the version's own mtime made a sheet that had been current for two hours
    instantly sweepable the moment something superseded it, so a client that
    indexed it a minute earlier got a 404: precisely the case the grace exists
    to prevent.

    There is no supersession timestamp in the schema, but there doesn't need to
    be one. A version stops being current when the version that replaced it is
    published, so the test is simply **how long the current version has been
    current** -- once that exceeds the grace, every index fetch within the grace
    window returned the current URL and nobody can still be holding an older one.
    That is read from the current version's file mtime, which is written exactly
    once, at publication.

    A row whose file has already gone is swept regardless -- it can serve
    nothing, and leaving it would keep it in the index as a 404.
    """
    now = now if now is not None else time.time()
    # The camera filter is applied inside the grouped subquery as well as
    # outside it, so both halves see the same rows.
    inner_filter = "WHERE camera = ?" if camera is not None else ""
    outer_filter = "AND s.camera = ?" if camera is not None else ""
    params: list[Any] = [camera, camera] if camera is not None else []
    rows = conn.execute(
        f"""
        SELECT s.camera, s.start_ts, s.interval_s, s.count, s.path,
               current.path AS current_path
        FROM scrub_sheets s
        JOIN (
            SELECT camera, interval_s, start_ts, MAX(count) AS max_count
            FROM scrub_sheets
            {inner_filter}
            GROUP BY camera, interval_s, start_ts
        ) latest
        ON s.camera = latest.camera AND s.interval_s = latest.interval_s
           AND s.start_ts = latest.start_ts
        JOIN scrub_sheets current
        ON current.camera = s.camera AND current.interval_s = s.interval_s
           AND current.start_ts = s.start_ts AND current.count = latest.max_count
        WHERE s.count < latest.max_count AND s.complete = 0 {outer_filter}
        """,
        params,
    ).fetchall()

    # Decide first, then delete the rows in one short transaction, then unlink.
    # Deleting row by row with each file's stat and unlink in between held the
    # write lock for the whole sweep (1,300-3,000 versions an hour on
    # production), and every other writer's busy wait ran against it.
    victims: list[tuple[Path, tuple[Any, ...]]] = []
    for row in rows:
        path = cache_dir / row["path"]
        if path.exists():
            try:
                superseded_for = now - (cache_dir / row["current_path"]).stat().st_mtime
            except OSError:
                # The current version's file is gone, so this span is already
                # serving 404s and the grace protects nothing.
                superseded_for = float("inf")
            if superseded_for < grace_s:
                continue
        victims.append(
            (path, (row["camera"], row["start_ts"], row["interval_s"], row["count"]))
        )
    if not victims:
        return 0
    conn.executemany(
        "DELETE FROM scrub_sheets WHERE camera = ? AND start_ts = ? AND interval_s = ? "
        "AND count = ?",
        [key for _, key in victims],
    )
    conn.commit()
    # Files go only once their rows are committed, the order the other retire
    # paths use: a row whose delete failed must not be left pointing at nothing.
    failures: list[tuple[Path, OSError]] = []
    for path, _ in victims:
        _unlink_reporting_failures(path, failures)
    _log_unlink_failures("sweep_superseded_versions", failures)
    return len(victims)


def prune(
    settings: Settings, *, camera: str | None = None, now: float | None = None
) -> dict[str, Any]:
    """Drop sheets/buckets past retention_days, oldest-first (§5.5, §5.7), and
    sweep superseded still-filling sheet versions (`sweep_superseded_versions`).
    """
    import time as _time

    now = now if now is not None else _time.time()
    cutoff = now - settings.scrub.retention_days * 86400
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        paths = db.delete_scrub_sheets_before(camera, cutoff, conn)
        n_buckets = db.delete_scrub_buckets_before(conn, camera, cutoff)
        conn.commit()
        n_superseded = sweep_superseded_versions(
            conn, settings.scrub.cache_dir, camera=camera,
            grace_s=settings.scrub.sheet_version_grace_s, now=now,
        )
    finally:
        conn.close()

    n_files = 0
    unlink_failures: list[tuple[Path, OSError]] = []
    for rel in paths:
        p = settings.scrub.cache_dir / rel
        if _unlink_reporting_failures(p, unlink_failures):
            n_files += 1
    _log_unlink_failures("prune", unlink_failures)
    n_cell_dirs = _prune_cell_dirs(
        settings.scrub.cache_dir,
        camera,
        cutoff,
        settings.scrub.sheet_cols * settings.scrub.sheet_rows,
    )
    n_publish_tmp = _reap_orphaned_publish_temp(
        settings.scrub.cache_dir, now=now, max_age_s=_PUBLISH_TMP_MAX_AGE_S
    )
    return {
        "sheets_deleted": len(paths),
        "files_deleted": n_files,
        "buckets_deleted": n_buckets,
        "cell_dirs_deleted": n_cell_dirs,
        "superseded_versions_deleted": n_superseded,
        "publish_tmp_deleted": n_publish_tmp,
        "unlink_failures": len(unlink_failures),
    }


def drop_intervals(
    settings: Settings, intervals: Sequence[float], *, camera: str | None = None
) -> dict[str, Any]:
    """One-shot sweep: unconditionally delete every bucket/sheet at exactly
    the given `interval_s` value(s), regardless of retention.

    For migrating a deployment off an interval that no longer means anything
    -- e.g. old `coarse_intervals_s` data (the whole-window-overlap piggyback
    mechanism this replaced) at defaults like 10.0/60.0 that either have no
    successor in `derived_intervals_s` or would carry data that doesn't obey
    the new decimation tier's grid-alignment invariants. Reachable as
    `fsc scrub prune --drop-interval`.
    """
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        paths: list[str] = []
        n_buckets = 0
        cell_dir_rows: list[tuple[str, float, float]] = []
        for interval_s in intervals:
            if camera is None:
                sheet_rows = conn.execute(
                    "SELECT path, camera, start_ts FROM scrub_sheets WHERE interval_s = ?",
                    (interval_s,),
                ).fetchall()
                conn.execute("DELETE FROM scrub_sheets WHERE interval_s = ?", (interval_s,))
                cur = conn.execute("DELETE FROM scrub_buckets WHERE interval_s = ?", (interval_s,))
            else:
                sheet_rows = conn.execute(
                    "SELECT path, camera, start_ts FROM scrub_sheets "
                    "WHERE camera = ? AND interval_s = ?",
                    (camera, interval_s),
                ).fetchall()
                conn.execute(
                    "DELETE FROM scrub_sheets WHERE camera = ? AND interval_s = ?",
                    (camera, interval_s),
                )
                cur = conn.execute(
                    "DELETE FROM scrub_buckets WHERE camera = ? AND interval_s = ?",
                    (camera, interval_s),
                )
            n_buckets += cur.rowcount
            paths.extend(r["path"] for r in sheet_rows)
            cell_dir_rows.extend((r["camera"], r["start_ts"], interval_s) for r in sheet_rows)
        conn.commit()
    finally:
        conn.close()

    n_files = 0
    for rel in paths:
        p = settings.scrub.cache_dir / rel
        with contextlib.suppress(OSError):
            p.unlink()
            n_files += 1
    for cam, start_ts, interval_s in cell_dir_rows:
        shutil.rmtree(
            _cells_dir(settings.scrub.cache_dir, cam, interval_s, start_ts), ignore_errors=True
        )
    return {
        "intervals": list(intervals),
        "sheets_deleted": len(paths),
        "files_deleted": n_files,
        "buckets_deleted": n_buckets,
    }
