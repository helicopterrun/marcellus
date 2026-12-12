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
import time
from typing import Any

from marcellus.push import fusion, ground, policy_settings, site_pack
from marcellus.push.objects import ObjectTracker

logger = logging.getLogger(__name__)

TICK_S = 0.5
#: The tracker counts as running while it was fed this recently.
FRESH_S = 5.0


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
    tracker.update(now, fusion.track_world_positions(engine.tracks, active, now=now))
    return True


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
