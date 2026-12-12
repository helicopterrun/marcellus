"""`GET /v1/site/objects` -- fused objects replayed from the MQTT capture.

The same `ObjectTracker` the live loop runs, fed from recorded per-update
tracks resampled onto a 0.5 s grid, so a past moment can be replayed with
the same stable ids and merge rules. Positions are site-pack feet (the
pack's own frame), not map coordinates, and only pack placements count.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from marcellus.errors import error_detail
from marcellus.models.wire import SiteObjectsResponse
from marcellus.push import site_pack
from marcellus.push.site_replay import MAX_WINDOW_S, replay
from marcellus.routes.replay import _capture_paths

router = APIRouter(prefix="/v1/site", tags=["site"])


@router.get("/objects", response_model=SiteObjectsResponse)
async def site_objects(
    request: Request,
    after: float = Query(...),
    before: float = Query(...),
) -> dict[str, Any]:
    if before <= after or before - after > MAX_WINDOW_S:
        raise HTTPException(
            status_code=400,
            detail=error_detail(
                "invalid_window",
                "`before` must be after `after`, and the window at most 1 hour",
            ),
        )
    if site_pack.load() is None:
        raise HTTPException(
            status_code=503,
            detail=error_detail("site_pack_unavailable", "no site pack is loaded"),
        )
    res = replay(after, before, _capture_paths(request.app.state.settings))
    return {
        "after": after, "before": before, "step_s": res.step_s,
        "objects": [
            {
                "id": o.id, "label": o.label,
                "start": round(o.history[0][0], 2), "end": round(o.history[-1][0], 2),
                "cams": sorted(o.cams),
                "points": [
                    [round(t, 2), round(x, 2), round(y, 2),
                     round(z, 2) if z is not None else None, nc]
                    for t, x, y, z, nc in o.history
                ],
            }
            for o in res.objects
        ],
        "tracks": [
            {
                "camera": tr.camera, "track_id": tr.track_id, "label": tr.label,
                "object_id": tr.object_id,
                "points": [[round(p[0], 2), round(p[1], 2), round(p[2], 2), round(p[3], 2)]
                           for p in tr.points],
            }
            for tr in res.tracks
        ],
    }
