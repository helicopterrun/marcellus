"""Automatic detect->record clock offsets, measured from the live tap.

Every event, review segment and tapped scrub cell is moved from the detect
clock onto the record clock by `analysis.clock_offset.ClockShift`: a
per-camera constant plus the segment-clock correction. The correction has
always been automatic; the constant was hand-entered -- Frigate's
`detect.annotation_offset`, or an override applied from the Settings page --
and so only as good as the last time someone measured it.

The live tap reads the same restream as Frigate's detect role, so its frames
arrive on the detect clock, and each one is a direct sample of the constant:
find the recording keyframe that shows the same picture, and

    constant = recording time - arrival - segment term(recording time)

(the segment term is `0.5 - f`, see `analysis.segment_clock`; subtracting it
gives the constant `ClockShift` expects rather than one with that segment's
error folded in). This job takes a few minutes of a camera's tapped
thumbnails, decodes the same minutes' recording keyframes at thumbnail size,
matches them, and stores the median as one measurement
(`clock_auto_measurements`). The effective offset is the median of a camera's
recent measurements, and it outranks the hand-entered values
(`clock_offset.event_clock_offset_s`).

Only frames that are clearly distinguishable from their neighbours count, so
a still scene yields no measurement rather than a wrong one; quiet hours just
keep the previous value.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from marcellus import db
from marcellus.analysis import clock_offset
from marcellus.config import Settings
from marcellus.scrub.live_tap import THUMB_H, THUMB_W, LiveTap
from marcellus.scrub.mapping import map_recording_path

logger = logging.getLogger(__name__)

#: The span measured: thumbnails that arrived between these many seconds ago.
#: The near edge leaves Frigate time to have written the recordings.
WINDOW_FAR_S = 420.0
WINDOW_NEAR_S = 120.0
#: Recording keyframes considered for a frame: within this of where the
#: current offset puts it. Wider than any offset seen here (-0.9 .. -4 s).
SEARCH_S = 4.0
#: The best match must beat the runner-up by this factor (motion present).
MARGIN = 1.5
#: Mean squared difference (0-255 gray) from the previous thumbnail above
#: which a frame counts as "something moved" -- a still frame can't be matched
#: to one keyframe among identical neighbours.
MOTION_MSE = 12.0
#: Acceptance: enough matches, and tight enough that they agree.
MIN_MATCHES = 8
MAX_SPREAD_S = 0.4

_SHOWINFO_PTS = re.compile(rb"pts_time:\s*([0-9]+(?:\.[0-9]+)?)")
_THUMB_BYTES = THUMB_W * THUMB_H


@dataclass
class Measurement:
    camera: str
    offset_ms: int | None
    matches: int = 0
    spread_ms: int = 0
    reason: str = ""


try:  # the annotation/enrich extras; ~100x faster than the fallback
    import numpy as _np
except ImportError:  # pragma: no cover - exercised where numpy is absent
    _np = None


def _mse(a: bytes, b: bytes) -> float:
    if _np is not None:
        d = _np.frombuffer(a, _np.uint8).astype(_np.int32) - _np.frombuffer(b, _np.uint8)
        return float((d * d).mean())
    return sum((x - y) * (x - y) for x, y in zip(a, b, strict=True)) / len(a)


def decode_keyframe_thumbs(
    path: Path, hwaccel_args: Sequence[str] = (), *, timeout_s: float = 30.0
) -> list[tuple[float, bytes]]:
    """`(pts, 64x36 gray)` for every keyframe of one recording segment."""
    try:
        out = subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info", *hwaccel_args,
             "-skip_frame", "nokey", "-vsync", "0", "-i", str(path),
             "-vf", f"scale={THUMB_W}:{THUMB_H},showinfo",
             "-f", "rawvideo", "-pix_fmt", "gray", "-"],
            capture_output=True, check=False, timeout=timeout_s,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("clock auto: decode failed for %s: %s", path, exc)
        return []
    if out.returncode != 0:
        return []
    pts = [float(m.group(1)) for m in _SHOWINFO_PTS.finditer(out.stderr)]
    frames = []
    for i, p in enumerate(pts):
        chunk = out.stdout[i * _THUMB_BYTES:(i + 1) * _THUMB_BYTES]
        if len(chunk) == _THUMB_BYTES:
            frames.append((p, chunk))
    return frames


def match_offsets(
    live: Sequence[tuple[float, bytes]],
    rec: Sequence[tuple[float, bytes]],
    *,
    prior_s: float,
    term: Callable[[float], float],
) -> list[float]:
    """One constant sample per live frame that moved and matched clearly."""
    rec = sorted(rec)
    samples: list[float] = []
    prev: bytes | None = None
    for arrival, img in live:
        moved = prev is not None and _mse(img, prev) >= MOTION_MSE
        prev = img
        if not moved:
            continue
        centre = arrival + prior_s
        near = [(t, b) for t, b in rec if abs(t - centre) <= SEARCH_S]
        if len(near) < 3:
            continue
        scored = sorted((_mse(img, b), t) for t, b in near)
        best, second = scored[0], scored[1]
        if second[0] <= 0 or second[0] / max(best[0], 1e-6) < MARGIN:
            continue
        rec_t = best[1]
        samples.append(rec_t - arrival - term(rec_t))
    return samples


def measure(
    settings: Settings,
    tap: LiveTap,
    camera: str,
    *,
    now: float | None = None,
    hwaccel_args: Sequence[str] = (),
    decode: Callable[[Path, Sequence[str]], list[tuple[float, bytes]]] = decode_keyframe_thumbs,
) -> Measurement:
    now = now if now is not None else time.time()
    t0, t1 = now - WINDOW_FAR_S, now - WINDOW_NEAR_S
    live = tap.thumbs(camera, t0, t1)
    if len(live) < MIN_MATCHES:
        return Measurement(camera, None, reason=f"{len(live)} tapped frames in the window")
    moving = sum(
        1 for (_, a), (_, b) in zip(live, live[1:], strict=False) if _mse(a, b) >= MOTION_MSE
    )
    if moving < MIN_MATCHES:
        # Don't spend a decode on a still scene: it can't be matched.
        return Measurement(camera, None, reason=f"only {moving} frames with motion")

    conn = db.open_frigate_ro(settings.frigate.db_path)
    try:
        rows = conn.execute(
            "SELECT path, start_time FROM recordings WHERE camera = ? AND end_time > ? "
            "AND start_time < ? ORDER BY start_time",
            (camera, t0 - SEARCH_S - 10.0, t1 + SEARCH_S),
        ).fetchall()
    finally:
        conn.close()
    rec: list[tuple[float, bytes]] = []
    for row in rows:
        path = map_recording_path(
            row["path"], settings.frigate.media_path, settings.frigate.recordings_path
        )
        rec.extend((row["start_time"] + pts, img) for pts, img in decode(path, hwaccel_args))
    if not rec:
        return Measurement(camera, None, reason="no recording keyframes in the window")

    shift = clock_offset.event_clock_shift(settings, camera)
    samples = match_offsets(
        live, rec, prior_s=shift.constant_s,
        term=lambda record_t: clock_offset.segment_term_s(settings, camera, record_t),
    )
    if len(samples) < MIN_MATCHES:
        return Measurement(camera, None, matches=len(samples),
                           reason=f"{len(samples)} clear matches")
    samples.sort()
    p10 = samples[int(0.1 * (len(samples) - 1))]
    p90 = samples[int(0.9 * (len(samples) - 1))]
    median = samples[len(samples) // 2]
    spread = p90 - p10
    if spread > MAX_SPREAD_S:
        return Measurement(camera, None, matches=len(samples), spread_ms=round(spread * 1000),
                           reason=f"matches disagree (p10-p90 {spread:.2f}s)")
    return Measurement(camera, round(median * 1000), matches=len(samples),
                       spread_ms=round(spread * 1000))


class AutoClock:
    """Measures each tapped camera every `scrub.clock_auto_interval_s`, one
    camera per `step()`; stores accepted measurements and retires the
    hand-entered values they replace."""

    def __init__(
        self, settings: Settings, tap: LiveTap, *,
        hwaccel_args: Callable[[str], Sequence[str]] = lambda camera: (),
        frigate_writer: Callable[[str, int], None] | None = None,
    ) -> None:
        self.settings = settings
        self.tap = tap
        self._hw = hwaccel_args
        self._write_frigate = frigate_writer
        self._last_try: dict[str, float] = {}
        self.last: dict[str, Measurement] = {}

    def due(self, now: float) -> str | None:
        interval = self.settings.scrub.clock_auto_interval_s
        cams = [c for c in self.tap.cameras()
                if self.tap.status().get(c, {}).get("state") == "running"]
        due = [c for c in cams if now - self._last_try.get(c, -interval) >= interval]
        if not due:
            return None
        return min(due, key=lambda c: self._last_try.get(c, 0.0))

    def step(self, now: float | None = None) -> Measurement | None:
        """Measure the most overdue camera, if any. Blocking (ffmpeg, sqlite):
        call off the event loop."""
        now = now if now is not None else time.time()
        camera = self.due(now)
        if camera is None:
            return None
        self._last_try[camera] = now
        m = measure(self.settings, self.tap, camera, now=now, hwaccel_args=self._hw(camera))
        self.last[camera] = m
        if m.offset_ms is None:
            logger.info("clock auto: %s not measured this time (%s)", camera, m.reason)
            return m
        self._accept(m)
        return m

    def _accept(self, m: Measurement) -> None:
        assert m.offset_ms is not None
        s = self.settings
        conn = db.open_sidecar(s.sidecar.db_path)
        try:
            before = db.clock_auto_offsets(conn).get(m.camera)
            db.add_clock_auto_measurement(
                conn, m.camera, offset_ms=m.offset_ms, matches=m.matches, spread_ms=m.spread_ms
            )
            effective = db.clock_auto_offsets(conn)[m.camera]
            # The automatic value now decides: a hand-entered override would only
            # be shadowed data waiting to confuse someone.
            hand = db.event_clock_offsets(conn).get(m.camera)
            if hand:
                db.set_event_clock_offset(conn, m.camera, 0)
        finally:
            conn.close()
        clock_offset.invalidate()
        logger.info(
            "clock auto: %s measured %+d ms (%d matches, p10-p90 %d ms); offset now %+d ms "
            "(was %s)%s",
            m.camera, m.offset_ms, m.matches, m.spread_ms, effective,
            f"{before:+d} ms" if before is not None else "hand-entered",
            f"; removed hand-entered override {hand:+d} ms" if hand else "",
        )
        if s.scrub.clock_auto_write_frigate and self._write_frigate is not None:
            self._maybe_write_frigate(m.camera, effective)

    def _maybe_write_frigate(self, camera: str, effective_ms: int) -> None:
        from marcellus.faces.crosscam import annotation_offset_ms

        current = annotation_offset_ms(str(self.settings.frigate.config_path), camera)
        if abs(current - effective_ms) < self.settings.scrub.clock_auto_write_min_ms:
            return
        assert self._write_frigate is not None
        try:
            self._write_frigate(camera, effective_ms)
        except Exception:  # noqa: BLE001 -- Frigate's copy is a convenience
            logger.exception("clock auto: writing %s's annotation_offset to Frigate failed",
                             camera)
            return
        logger.info("clock auto: wrote %s annotation_offset %d -> %d ms to Frigate's config "
                    "(applies at Frigate's next restart)", camera, current, effective_ms)


def frigate_writer(settings: Settings) -> Callable[[str, int], None]:
    """Writes `detect.annotation_offset` through Frigate's config API and
    commits the file when it lives in a git repo -- the same path as the
    Settings page's "apply to Frigate"."""
    def _write(camera: str, offset_ms: int) -> None:
        from marcellus.frigate_api import FrigateClient
        from marcellus.routes.analysis import _commit_frigate_config

        with FrigateClient(settings.frigate.base_url, verify_tls=settings.frigate.verify_tls) as fc:
            fc.set_annotation_offset(camera, offset_ms)
        _commit_frigate_config(str(settings.frigate.config_path), camera, offset_ms)
    return _write


def status(settings: Settings, auto: AutoClock | None) -> dict[str, Any]:
    """Per camera: effective automatic offset, recent history, last attempt."""
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        offsets = db.clock_auto_offsets(conn)
        cams = sorted(set(offsets) | set(auto.last if auto else {}))
        out: dict[str, Any] = {}
        for cam in cams:
            last = auto.last.get(cam) if auto else None
            out[cam] = {
                "offset_ms": offsets.get(cam),
                "history": db.clock_auto_history(conn, cam, limit=10),
                "last_attempt": (
                    {"offset_ms": last.offset_ms, "matches": last.matches,
                     "spread_ms": last.spread_ms, "reason": last.reason}
                    if last else None
                ),
            }
        return out
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
