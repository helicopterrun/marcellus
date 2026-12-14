"""In-process live feed for the `ObjectTracker`.

`/v1/push/map/live` only computes positions when somebody polls it, which is
no way to keep object ids stable. This module runs one tracker for the whole
process and feeds it from the push engine's `TrackStore` every `TICK_S`,
whether or not anyone is looking. It does nothing unless a site pack is
loaded, and a failing tick is logged and skipped, never raised.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from typing import Any

from marcellus.push import fusion, ground, policy_settings, site_pack
from marcellus.push.objects import FusedObject, ObjectTracker

logger = logging.getLogger(__name__)

_lost_warned = False
TICK_S = 0.5
#: The tracker counts as running while it was fed this recently.
FRESH_S = 5.0
#: `GET /v1/site/objects/live`: how long a dropped object stays listed, and
#: the most that are kept (a busy minute is a handful; this is a safety cap).
LOST_WINDOW_S = 60.0
LOST_MAX = 64
#: Heading/speed come from the object's site-feet history over this window,
#: need at least `MOTION_MIN_SPAN_S` of it, and heading is withheld below
#: `MOTION_MIN_FPS` (the position noise floor; walking is ~3-4 ft/s).
MOTION_WINDOW_S = 3.0
MOTION_MIN_SPAN_S = 1.0
MOTION_MIN_FPS = 0.7
#: `radius_ft` (Inferred): RADIUS_BASE_FT + RADIUS_RANGE_FRAC * range to the
#: nearest observing camera, never less than the members' own spread.
RADIUS_BASE_FT = 1.0
RADIUS_RANGE_FRAC = 0.05


def tick(app: Any, now: float | None = None) -> bool:
    """Feed the tracker once. Returns True when it ran a step."""
    now = time.time() if now is None else now
    engine = getattr(app.state, "push_engine", None)
    if engine is None or site_pack.load() is None:
        app.state.object_tracker = None
        return False
    tracker: ObjectTracker | None = getattr(app.state, "object_tracker", None)
    if tracker is None:
        tracker = app.state.object_tracker = ObjectTracker()
    if len(engine.tracks) == 0 and not tracker.objects:
        return False  # nothing live, nothing to age out
    active = policy_settings.get_active()
    scale_ft = active.get("map_scale_ft")
    if not scale_ft or scale_ft <= 0:
        return False
    tracker.set_scale(scale_ft, ground.map_aspect(active))
    ended = tracker.update(now, fusion.track_world_positions(engine.tracks, active, now=now))
    try:
        record_lost(app, ended, now)
    except Exception:  # noqa: BLE001 — the lost list must never break the tick
        global _lost_warned
        logger.log(
            logging.DEBUG if _lost_warned else logging.WARNING,
            "live objects: recording lost objects failed", exc_info=True,
        )
        _lost_warned = True
    return True


def record_lost(app: Any, ended: list[FusedObject], now: float) -> None:
    """Remember objects the tracker just dropped (site-feet only) for
    `LOST_WINDOW_S`, bounded to `LOST_MAX`, and forget the expired ones."""
    lost: deque[dict[str, Any]] | None = getattr(app.state, "lost_objects", None)
    if lost is None:
        lost = app.state.lost_objects = deque(maxlen=LOST_MAX)
    while lost and now - lost[0]["lost_at"] > LOST_WINDOW_S:
        lost.popleft()
    for o in ended:
        if o.site_ft is None:
            continue
        cams = {m.camera for m in o.members.values() if m.last_seen >= o.last_seen - 1.0}
        lost.append({
            "id": o.id, "label": o.label,
            "x_ft": o.site_ft[0], "y_ft": o.site_ft[1], "z_ft": o.z_ft,
            "since": o.start, "last_seen": o.last_seen, "lost_at": now,
            "cameras": sorted(cams or o.cams),
        })


def lost_objects(app: Any, now: float) -> list[dict[str, Any]]:
    """Dropped objects still inside the window, newest first."""
    lost: deque[dict[str, Any]] = getattr(app.state, "lost_objects", None) or deque()
    return [d for d in reversed(lost) if 0.0 <= now - d["lost_at"] <= LOST_WINDOW_S]


def motion(obj: FusedObject) -> tuple[float | None, float | None]:
    """(heading_deg clockwise from site north, speed_ft_s) from the last
    `MOTION_WINDOW_S` of site-feet history. Speed is None with under
    `MOTION_MIN_SPAN_S` of history; heading is None as well when the object
    is below the noise floor or every live member is stationary."""
    hist = obj.history
    if len(hist) < 2:
        return None, None
    t1, x1, y1 = hist[-1][0], hist[-1][1], hist[-1][2]
    t0, x0, y0 = t1, x1, y1
    for pt in reversed(hist):
        if t1 - pt[0] > MOTION_WINDOW_S:
            break
        t0, x0, y0 = pt[0], pt[1], pt[2]
    if t1 - t0 < MOTION_MIN_SPAN_S:
        return None, None
    dx, dy = x1 - x0, y1 - y0
    speed = math.hypot(dx, dy) / (t1 - t0)
    live = obj.live_members()
    if speed < MOTION_MIN_FPS or (live and all(m.pos.stationary for m in live)):
        return None, speed
    return math.degrees(math.atan2(dx, dy)) % 360.0, speed


def radius_ft(obj: FusedObject) -> float | None:
    """Position uncertainty radius (Inferred, see docs/site-api.md): the
    larger of a range-based floor for the nearest observing camera and the
    spread of the member cameras' own placements around the fused point."""
    live = [m for m in obj.live_members() if m.pos.site_ft is not None]
    if not live or obj.site_ft is None:
        return None
    base = RADIUS_BASE_FT + RADIUS_RANGE_FRAC * min(m.pos.forward_ft for m in live)
    spread = 0.0
    if len(live) >= 2:
        fx, fy = obj.site_ft
        spread = max(
            math.hypot(m.pos.site_ft[0] - fx, m.pos.site_ft[1] - fy)  # type: ignore[index]
            for m in live
        )
    return max(base, spread)


def running(app: Any, now: float) -> ObjectTracker | None:
    """The live tracker when it has been fed recently, else None."""
    tracker: ObjectTracker | None = getattr(app.state, "object_tracker", None)
    if tracker is None or tracker.last_t is None or now - tracker.last_t > FRESH_S:
        return None
    return tracker


async def run(app: Any) -> None:
    while True:
        try:
            tick(app)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — a bad tick must not end the loop
            logger.exception("live objects: tick failed")
        await asyncio.sleep(TICK_S)
