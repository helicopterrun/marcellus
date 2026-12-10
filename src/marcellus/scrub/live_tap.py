"""Live tap: feed the scrub recent tier from the restream instead of recordings (#219).

The live-edge pass used to spawn one ffmpeg per new 10 s recording segment per
camera and decode the *main* stream's keyframes (mostly 2560x1440) only to
shrink them to a 480x270 cell. Measured on the reference deployment that was
~0.04 core per camera, most of the generator's steady CPU.

This module keeps one long-running ffmpeg per camera reading the go2rtc
restream -- the camera's substream when it has one -- keyframes only, scaled
to the camera's cell size and written to a pipe as raw RGB. Each frame is
stamped with its wall-clock arrival time and written as a JPEG into the
scrub cache's scratch dir, where the generator's live-edge pass picks it
up (`drain`) and hands it to the same tier writer a decoded segment would
feed. Measured: 0.01-0.02 core per camera.

Arrival time is the detect clock: the restream is the one Frigate's detect
role reads. The generator moves it onto the record clock the cells live on
with the same shift events get (`analysis.clock_offset.ClockShift`), so a
tapped cell, a backfilled cell and an event bar agree by construction.

Nothing else changes. When the tap is down (restart, stream drop, a camera
whose restream can't be opened), the recording-based live edge carries on as
before because the tier's `generated_through` stops advancing; anything the
tap missed is a hole that backfill fills from recordings, newest first.

Threads, not asyncio: the readers must outlive any single generation cycle,
and the cycle runs on a private event loop that is torn down each tick
(`server.run_in_worker_loop`). Every method that the generator calls is
non-blocking and lock-protected.
"""

from __future__ import annotations

import collections
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image

from marcellus.config import ScrubSection
from marcellus.scrub import grid

logger = logging.getLogger(__name__)

#: Frames held per camera between generation cycles. A cycle drains every
#: tick (20 s); this only matters when cycles stall, and then the oldest are
#: dropped -- backfill recovers that span from recordings.
_MAX_BUFFERED = 600

#: Restart backoff after a reader exits, doubling to the cap. Reset once a
#: run has delivered frames for `_HEALTHY_RUN_S`.
_BACKOFF_START_S = 2.0
_BACKOFF_MAX_S = 120.0
_HEALTHY_RUN_S = 60.0

#: How far a substream's display aspect may differ from the cell's before the
#: tap refuses it (a 4:3 substream for a 16:9 main would be stretched).
_ASPECT_TOLERANCE = 0.03

#: How long the first frame waits for ffmpeg's stream line on stderr, so the
#: aspect check can run before anything is stored.
_GEOMETRY_WAIT_S = 2.0

#: go2rtc answers an unknown stream name with an RTSP 404.
_NOT_FOUND = re.compile(r"404|Not Found|Stream not found", re.IGNORECASE)
#: First input video stream line, e.g. "Stream #0:0: Video: h264 (Main), yuv420p, 1280x720".
_GEOMETRY = re.compile(r"Stream #0:\d+.*?: Video: .*?(\d{2,5})x(\d{2,5})")
#: ...and its sample aspect ratio when non-square, "[SAR 4:3 DAR 16:9]".
_SAR = re.compile(r"SAR (\d+):(\d+)")

_JPEG_QUALITY = 85

#: Grayscale thumbnail of every stored frame, kept (with its arrival time) for
#: the automatic clock-offset job (`clock_auto`), which matches them against
#: the same minutes' recordings. 64x36 bytes each; 20 minutes at 1 fps.
THUMB_W, THUMB_H = 64, 36
_THUMB_KEEP = 1200

#: Frames that arrive this close together were queued, not captured that close
#: together: go2rtc/ffmpeg hand over the 3-4 keyframes buffered while the
#: stream was being probed in one burst at every (re)connect (measured), and a
#: network stall ends the same way. Arrival time says nothing about when such a
#: frame was captured, so all but the last of a burst are dropped; that last
#: one is current. Keyframes are >= ~1 s apart, so a real frame is never this
#: close to the next.
_BURST_GAP_S = 0.25

class NoTapFrames(RuntimeError):
    """Calibration got (almost) no frames from a restream."""


ArgvBuilder = Callable[[str, int, int, Sequence[str]], list[str]]


def ffmpeg_argv(url: str, cell_w: int, cell_h: int, hwaccel_args: Sequence[str]) -> list[str]:
    """The reader's command line.

    `-skip_frame nokey` makes the decoder drop every non-key frame before
    decoding it, which is where nearly all the saving is; scaling to the cell
    in ffmpeg keeps the pipe at cell size (~0.4 MB a frame at 480x270).
    """
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "info",
        "-rtsp_transport", "tcp", *hwaccel_args,
        "-skip_frame", "nokey", "-vsync", "0", "-i", url,
        "-an", "-vf", f"scale={cell_w}:{cell_h}",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ]


def stream_candidates(scrub: ScrubSection, camera: str) -> list[str]:
    """Restream names to try for `camera`, best first; [] when the tap is off
    for it. An explicit `live_tap_streams` entry is the only candidate (an
    empty string opts the camera out); otherwise `<camera>-sub`, then the
    camera's own stream."""
    if camera in scrub.live_tap_streams:
        name = scrub.live_tap_streams[camera].strip()
        return [name] if name else []
    return [f"{camera}-sub", camera]


def _proc_cpu_s(pid: int) -> float | None:
    """utime+stime of a live child from /proc, or None once it is gone."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    # Field 2 (comm) may contain spaces; everything after its closing paren is fixed.
    fields = raw[raw.rfind(b")") + 2:].split()
    try:
        ticks = int(fields[11]) + int(fields[12])
    except (IndexError, ValueError):
        return None
    return ticks / os.sysconf("SC_CLK_TCK")


@dataclass
class _Reader:
    camera: str
    candidates: list[str]
    cell_w: int
    cell_h: int
    hwaccel_args: list[str]
    work_dir: Path
    lock: threading.Lock = field(default_factory=threading.Lock)
    stop: threading.Event = field(default_factory=threading.Event)
    buffer: collections.deque[grid.Frame] = field(default_factory=collections.deque)
    thumbs: collections.deque[tuple[float, bytes]] = field(
        default_factory=lambda: collections.deque(maxlen=_THUMB_KEEP)
    )
    thread: threading.Thread | None = None
    proc: subprocess.Popen[bytes] | None = None
    proc_started: float = 0.0
    stream: str | None = None
    rejected: set[str] = field(default_factory=set)
    state: str = "starting"
    last_error: str = ""
    # Set by the watchdog when it kills a stalled run; wins over stderr.
    kill_reason: str = ""
    frames_total: int = 0
    dropped: int = 0
    burst_dropped: int = 0
    restarts: int = 0
    last_frame_mono: float | None = None
    last_frame_ts: float | None = None
    seq: int = 0
    # CPU of exited ffmpeg runs, plus the last reading of the live one.
    cpu_done_s: float = 0.0
    cpu_live_s: float = 0.0


class LiveTap:
    """Per-camera restream readers, started lazily by the generator (`ensure`)."""

    def __init__(
        self,
        scrub: ScrubSection,
        work_root: Path,
        *,
        argv_builder: ArgvBuilder = ffmpeg_argv,
        watchdog_interval_s: float = 2.0,
    ) -> None:
        self.scrub = scrub
        self.root = work_root / "tap"
        self._argv = argv_builder
        self._readers: dict[str, _Reader] = {}
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._watchdog = threading.Thread(
            target=self._watch, args=(watchdog_interval_s,), name="scrub-tap-watchdog",
            daemon=True,
        )
        self._watchdog.start()

    # ----- generator-facing API (non-blocking) -----

    def ensure(
        self, camera: str, *, cell_w: int, cell_h: int, hwaccel_args: Sequence[str] = ()
    ) -> bool:
        """Start `camera`'s reader if it isn't running; restart it if the cell
        geometry changed. Returns whether the camera is tapped at all."""
        candidates = stream_candidates(self.scrub, camera)
        if not candidates or self._closed.is_set():
            return False
        with self._lock:
            r = self._readers.get(camera)
            if r is not None and (r.cell_w, r.cell_h) == (cell_w, cell_h):
                return r.state != "unavailable"
            if r is not None:
                logger.info(
                    "scrub tap: %s cell size changed %dx%d -> %dx%d, restarting reader",
                    camera, r.cell_w, r.cell_h, cell_w, cell_h,
                )
                self._stop_reader(r)
            r = _Reader(
                camera=camera, candidates=candidates, cell_w=cell_w, cell_h=cell_h,
                hwaccel_args=list(hwaccel_args),
                # Unique per reader: a replaced reader may still write one
                # last frame while it shuts down.
                work_dir=self.root / camera / str(time.monotonic_ns()),
            )
            self._readers[camera] = r
        # Leftovers of an earlier process or reader are never drained by anyone.
        shutil.rmtree(r.work_dir.parent, ignore_errors=True)
        r.work_dir.mkdir(parents=True, exist_ok=True)
        r.thread = threading.Thread(
            target=self._run, args=(r,), name=f"scrub-tap-{camera}", daemon=True
        )
        r.thread.start()
        return True

    def drain(self, camera: str, before_ts: float) -> list[grid.Frame]:
        """Remove and return `camera`'s buffered frames that arrived before
        `before_ts`, oldest first, stamped with their (detect-clock) arrival.
        Later frames stay for the next cycle. The caller owns the returned
        files: hand them to `release` once the writer has linked them."""
        with self._lock:
            r = self._readers.get(camera)
        if r is None:
            return []
        out: list[grid.Frame] = []
        with r.lock:
            while r.buffer and r.buffer[0].timestamp < before_ts:
                out.append(r.buffer.popleft())
        return out

    def thumbs(self, camera: str, t0: float, t1: float) -> list[tuple[float, bytes]]:
        """`(arrival, 64x36 gray bytes)` for `camera`'s frames that arrived in
        `[t0, t1)`, oldest first. Kept for `_THUMB_KEEP` frames regardless of
        whether the generator has drained them."""
        with self._lock:
            r = self._readers.get(camera)
        if r is None:
            return []
        with r.lock:
            return [(t, b) for t, b in r.thumbs if t0 <= t < t1]

    def cameras(self) -> list[str]:
        with self._lock:
            return sorted(self._readers)

    @staticmethod
    def release(frames: Sequence[grid.Frame]) -> None:
        for f in frames:
            try:
                os.unlink(f.path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.debug("scrub tap: could not remove %s: %s", f.path, exc)

    def cpu_seconds(self) -> float:
        """ffmpeg CPU (user+sys) the readers have used since start. Live
        children aren't reaped, so they never show up in the cycle's
        `child_cpu_s`; this is how their cost stays visible."""
        with self._lock:
            readers = list(self._readers.values())
        return sum(r.cpu_done_s + r.cpu_live_s for r in readers)

    def status(self) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            readers = list(self._readers.values())
        out: dict[str, dict[str, Any]] = {}
        for r in readers:
            with r.lock:
                buffered = len(r.buffer)
            out[r.camera] = {
                "state": r.state,
                "stream": r.stream,
                "frames": r.frames_total,
                "buffered": buffered,
                "dropped": r.dropped,
                "burst_dropped": r.burst_dropped,
                "restarts": r.restarts,
                "last_frame_s_ago": (
                    round(now - r.last_frame_mono, 1) if r.last_frame_mono is not None else None
                ),
                "cpu_s": round(r.cpu_done_s + r.cpu_live_s, 1),
                "last_error": r.last_error,
            }
        return out

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            readers = list(self._readers.values())
        for r in readers:
            self._stop_reader(r)
        for r in readers:
            if r.thread is not None:
                r.thread.join(timeout=5.0)
        self._watchdog.join(timeout=5.0)

    # ----- reader threads -----

    def _stop_reader(self, r: _Reader) -> None:
        r.stop.set()
        proc = r.proc
        if proc is not None and proc.poll() is None:
            proc.terminate()

    def _watch(self, interval_s: float) -> None:
        """Kill readers that stopped delivering frames, and sample their CPU."""
        while not self._closed.wait(interval_s):
            stall_s = self.scrub.live_tap_stall_s
            now = time.monotonic()
            with self._lock:
                readers = list(self._readers.values())
            for r in readers:
                proc = r.proc
                if proc is None or proc.poll() is not None:
                    continue
                cpu = _proc_cpu_s(proc.pid)
                if cpu is not None:
                    r.cpu_live_s = cpu
                since = r.last_frame_mono if r.last_frame_mono is not None else r.proc_started
                if since and now - max(since, r.proc_started) > stall_s:
                    r.kill_reason = f"no frame for {stall_s:g}s"
                    logger.warning(
                        "scrub tap: %s (%s) delivered no frame for %.0fs, restarting it",
                        r.camera, r.stream, stall_s,
                    )
                    proc.kill()

    def _run(self, r: _Reader) -> None:
        backoff = _BACKOFF_START_S
        while not r.stop.is_set():
            usable = [c for c in r.candidates if c not in r.rejected]
            if not usable:
                r.state = "unavailable"
                logger.warning(
                    "scrub tap: no usable restream for %s (tried %s); recordings keep "
                    "feeding its live edge", r.camera, ", ".join(r.candidates),
                )
                return
            stream = usable[0]
            r.stream = stream
            started = time.monotonic()
            outcome = self._run_once(r, stream)
            if r.stop.is_set():
                break
            r.restarts += 1
            if outcome == "reject":
                # Not a transient failure: move on to the next candidate at once.
                r.rejected.add(stream)
                continue
            if r.last_frame_mono is not None and r.last_frame_mono - started >= _HEALTHY_RUN_S:
                backoff = _BACKOFF_START_S
            r.state = "backoff"
            logger.info(
                "scrub tap: %s (%s) reader exited (%s); retrying in %.0fs",
                r.camera, stream, r.last_error or "no error", backoff,
            )
            r.stop.wait(backoff)
            backoff = min(backoff * 2, _BACKOFF_MAX_S)
        r.state = "stopped"

    def _run_once(self, r: _Reader, stream: str) -> str:
        """One ffmpeg run. Returns "reject" when this stream can never work
        (unknown to go2rtc, wrong shape), else "exit"."""
        url = self.scrub.live_tap_url.format(stream=stream, camera=r.camera)
        # Frames still buffered from an earlier run stay valid (and on disk):
        # the generator may be linking ones it drained a moment ago.
        argv = self._argv(url, r.cell_w, r.cell_h, r.hwaccel_args)
        frame_bytes = r.cell_w * r.cell_h * 3
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, bufsize=frame_bytes,
            )
        except OSError as exc:
            r.last_error = f"could not run ffmpeg: {exc}"
            return "exit"
        r.proc = proc
        r.kill_reason = ""
        r.proc_started = time.monotonic()
        r.state = "connecting"

        geometry: dict[str, Any] = {}
        geometry_seen = threading.Event()
        tail: collections.deque[str] = collections.deque(maxlen=8)

        def _stderr() -> None:
            assert proc.stderr is not None
            for raw in proc.stderr:
                line = raw.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                tail.append(line)
                if not geometry_seen.is_set():
                    m = _GEOMETRY.search(line)
                    if m:
                        w, h = int(m.group(1)), int(m.group(2))
                        sar = _SAR.search(line)
                        if sar and int(sar.group(1)) > 0 and int(sar.group(2)) > 0:
                            w = w * int(sar.group(1)) // int(sar.group(2))
                        geometry["aspect"] = w / h
                        geometry["size"] = f"{m.group(1)}x{m.group(2)}"
                        geometry_seen.set()

        err_thread = threading.Thread(target=_stderr, name=f"scrub-tap-{r.camera}-err",
                                      daemon=True)
        err_thread.start()
        outcome = "exit"
        checked = False
        # Each frame is held until the next arrives, to tell whether it was part
        # of a burst (`_BURST_GAP_S`). Costs one keyframe interval of latency.
        pending: tuple[bytes, float] | None = None
        try:
            assert proc.stdout is not None
            while not r.stop.is_set():
                buf = proc.stdout.read(frame_bytes)
                if len(buf) < frame_bytes:
                    break
                arrived = time.time()
                if not checked:
                    checked = True
                    geometry_seen.wait(_GEOMETRY_WAIT_S)
                    aspect = geometry.get("aspect")
                    want = r.cell_w / r.cell_h
                    if aspect is not None and abs(aspect - want) / want > _ASPECT_TOLERANCE:
                        r.last_error = (
                            f"{stream} is {geometry['size']} (aspect {aspect:.3f}), cells are "
                            f"{r.cell_w}x{r.cell_h} (aspect {want:.3f})"
                        )
                        logger.warning(
                            "scrub tap: not using %s for %s: %s", stream, r.camera, r.last_error
                        )
                        outcome = "reject"
                        break
                    logger.info(
                        "scrub tap: %s reading %s (%s) at %dx%d",
                        r.camera, stream, geometry.get("size", "?"), r.cell_w, r.cell_h,
                    )
                    r.last_error = ""
                if pending is not None:
                    if arrived - pending[1] >= _BURST_GAP_S:
                        self._store(r, pending[0], pending[1])
                    else:
                        r.burst_dropped += 1
                pending = (buf, arrived)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            err_thread.join(timeout=2.0)
            r.cpu_done_s += r.cpu_live_s
            r.cpu_live_s = 0.0
            r.proc = None
        if r.kill_reason:
            r.last_error = r.kill_reason
        elif outcome != "reject" and not checked:
            text = " | ".join(tail)
            r.last_error = text[-300:] if text else f"exit {proc.returncode}"
            if _NOT_FOUND.search(text):
                logger.info("scrub tap: %s has no restream %r", r.camera, stream)
                return "reject"
        elif outcome != "reject" and not r.stop.is_set():
            r.last_error = (" | ".join(tail))[-300:] or f"exit {proc.returncode}"
        return outcome

    def _store(self, r: _Reader, buf: bytes, ts: float) -> None:
        r.seq += 1
        path = r.work_dir / f"{r.seq:09d}.jpg"
        try:
            img = Image.frombytes("RGB", (r.cell_w, r.cell_h), buf)
            img.save(path, "JPEG", quality=_JPEG_QUALITY)
        except OSError as exc:
            r.last_error = f"could not write frame: {exc}"
            return
        thumb = img.convert("L").resize((THUMB_W, THUMB_H), Image.Resampling.BILINEAR).tobytes()
        dropped: list[grid.Frame] = []
        with r.lock:
            r.thumbs.append((ts, thumb))
            r.buffer.append(grid.Frame(timestamp=ts, path=str(path)))
            while len(r.buffer) > _MAX_BUFFERED:
                dropped.append(r.buffer.popleft())
                r.dropped += 1
        self.release(dropped)
        r.frames_total += 1
        r.last_frame_mono = time.monotonic()
        r.last_frame_ts = ts
        r.state = "running"


# ----- offset calibration (`marcellus scrub tap-calibrate`) -----

#: Matching resolution. Both sides are scaled to it identically, so a source
#: whose aspect differs is stretched the same way on each.
_CAL_W, _CAL_H = 160, 90
#: A live frame is matched only against recording keyframes this close in time.
_CAL_WINDOW_S = 4.0
#: Best match must beat the runner-up by this factor to count (i.e. there was
#: motion to tell neighbouring keyframes apart).
_CAL_MARGIN = 1.5

_SHOWINFO_PTS = re.compile(rb"pts_time:\s*([0-9]+(?:\.[0-9]+)?)")


def calibrate(
    scrub: ScrubSection,
    *,
    camera: str,
    stream: str,
    recordings: Callable[[float, float], list[tuple[Path, float]]],
    predict: Callable[[float], float] | None = None,
    seconds: float = 150.0,
    settle_s: float = 90.0,
    hwaccel_args: Sequence[str] = (),
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Measure where `stream`'s frames land against `camera`'s recordings.

    Captures the restream exactly as a reader does (same command line, frames
    stamped on arrival), waits for Frigate to move that window's segments out
    of its cache, decodes the same window's keyframes from the recordings
    (`start_time` + pts, the basis every recording-derived cell uses), and
    matches each live frame to the most similar recording keyframe nearby.
    `offset_s` is the median arrival-minus-recording difference. With
    `predict` (arrival -> the record-clock time the generator will give the
    frame), `residual_s` is the median of matched recording time minus
    prediction: what `live_tap_offset_s` should correct, ~0 when the camera's
    clock offset is right. `recordings(t0, t1)` returns (path, start_time) for
    the segments overlapping the window.
    """
    import numpy as np  # the annotation/enrich extras; only this command needs it

    frame_bytes = _CAL_W * _CAL_H * 3

    def _small(buf: bytes) -> Any:
        return np.frombuffer(buf, np.uint8).reshape(_CAL_H, _CAL_W, 3).mean(axis=2)

    url = scrub.live_tap_url.format(stream=stream, camera=camera)
    log(f"capturing {url} for {seconds:.0f}s ...")
    proc = subprocess.Popen(
        ffmpeg_argv(url, _CAL_W, _CAL_H, hwaccel_args),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        bufsize=frame_bytes,
    )
    live: list[tuple[float, Any]] = []
    end = time.time() + seconds
    pending: tuple[float, bytes] | None = None
    try:
        assert proc.stdout is not None
        while time.time() < end:
            buf = proc.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            arrived = time.time()
            # Same burst rule as the readers, or the calibration would measure
            # frames the tap never stores.
            if pending is not None and arrived - pending[0] >= _BURST_GAP_S:
                live.append((pending[0], _small(pending[1])))
            pending = (arrived, buf)
    finally:
        proc.terminate()
        proc.wait()
    if len(live) < 10:
        raise NoTapFrames(f"only {len(live)} frames from {url}; is the stream up?")
    t0, t1 = live[0][0], live[-1][0]
    log(f"{len(live)} live frames; waiting {settle_s:.0f}s for the recordings ...")
    time.sleep(settle_s)

    rec: list[tuple[float, Any]] = []
    segments = recordings(t0 - 10.0, t1 + 10.0)
    for path, start in segments:
        out = subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info", *hwaccel_args,
             "-skip_frame", "nokey", "-vsync", "0", "-i", str(path),
             "-vf", f"scale={_CAL_W}:{_CAL_H},showinfo",
             "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            capture_output=True, check=False,
        )
        pts = [float(m.group(1)) for m in _SHOWINFO_PTS.finditer(out.stderr)]
        for i, p in enumerate(pts):
            chunk = out.stdout[i * frame_bytes:(i + 1) * frame_bytes]
            if len(chunk) == frame_bytes:
                rec.append((start + p, _small(chunk)))
    if not rec:
        raise RuntimeError(f"no recording keyframes for {camera} between {t0:.0f} and {t1:.0f}")

    rt = np.array([t for t, _ in rec])
    offsets: list[float] = []
    residuals: list[float] = []
    for t, img in live:
        near = np.where(np.abs(rt - t) <= _CAL_WINDOW_S)[0]
        if len(near) < 3:
            continue
        d = np.array([np.mean((rec[i][1] - img) ** 2) for i in near])
        order = np.argsort(d)
        if d[order[1]] <= 0 or d[order[1]] / max(d[order[0]], 1e-6) < _CAL_MARGIN:
            continue
        matched = float(rt[near[order[0]]])
        offsets.append(t - matched)
        if predict is not None:
            residuals.append(matched - predict(t))
    result: dict[str, Any] = {
        "camera": camera, "stream": stream, "live_frames": len(live),
        "recording_keyframes": len(rec), "segments": len(segments),
        "distinct_matches": len(offsets),
    }
    if offsets:
        arr = np.array(offsets)
        result.update(
            offset_s=round(float(np.median(arr)), 2),
            p10_s=round(float(np.percentile(arr, 10)), 2),
            p90_s=round(float(np.percentile(arr, 90)), 2),
        )
    if residuals:
        res = np.array(residuals)
        result.update(
            residual_s=round(float(np.median(res)), 2),
            residual_p10_s=round(float(np.percentile(res, 10)), 2),
            residual_p90_s=round(float(np.percentile(res, 90)), 2),
        )
    return result
