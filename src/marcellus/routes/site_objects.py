"""`GET /v1/site/objects` -- fused objects replayed from the MQTT capture.

The same `ObjectTracker` the live loop runs, fed from recorded per-update
tracks resampled onto a 0.5 s grid, so a past moment can be replayed with
the same stable ids and merge rules. Positions are site-pack feet (the
pack's own frame), not map coordinates, and only pack placements count.
"""

from __future__ import annotations

import bisect
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from marcellus.errors import error_detail
from marcellus.models.wire import SiteObjectsResponse
from marcellus.push import ground, policy_settings, site_pack
from marcellus.push.fusion import TrackPos
from marcellus.push.objects import HOLD_S, FusedObject, ObjectTracker
from marcellus.routes.replay import _capture_paths, _capture_tracks

router = APIRouter(prefix="/v1/site", tags=["site"])

STEP_S = 0.5
MAX_WINDOW_S = 3600.0
#: A track's last position is held this long past its final point.
TAIL_S = 1.0

# (t, x_ft, y_ft, z_ft, range_ft)
_Placed = tuple[float, float, float, float, float]


def _place_track(
    track: dict[str, Any], active: dict[str, Any], scale_ft: float, aspect: float,
    after: float, before: float,
) -> list[_Placed]:
    layout_table = active.get("camera_layout") or {}
    layout = layout_table.get(track["camera"]) or {}
    out: list[_Placed] = []
    for x, y, t in track["points"]:
        if t < after or t > before:
            continue
        wp = ground.world_placement(
            x, y, camera=track["camera"], layout_entry=layout, scale_ft=scale_ft,
            aspect_h_over_w=aspect, layout_table=layout_table,
        )
        pl = wp.placement if wp is not None else None
        if (
            wp is None or wp.placed_by != "site_pack" or pl is None
            or pl.x_ft is None or pl.y_ft is None
        ):
            continue
        out.append((t, pl.x_ft, pl.y_ft, pl.z_ft if pl.z_ft is not None else 0.0, wp.forward_ft))
    return out


def _sample(points: list[_Placed], times: list[float], g: float) -> _Placed | None:
    """Linear interpolation at `g`; nothing before the first point, nothing
    across a gap over HOLD_S, and the last point held for TAIL_S."""
    i = bisect.bisect_right(times, g)
    if i == 0:
        return None
    a = points[i - 1]
    if i == len(points):
        return (g, a[1], a[2], a[3], a[4]) if g - a[0] <= TAIL_S else None
    b = points[i]
    if b[0] - a[0] > HOLD_S:
        return (g, a[1], a[2], a[3], a[4]) if g - a[0] <= TAIL_S else None
    f = (g - a[0]) / (b[0] - a[0]) if b[0] > a[0] else 0.0
    return (g, *(a[k] + (b[k] - a[k]) * f for k in range(1, 5)))  # type: ignore[return-value]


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
    active = policy_settings.get_active()
    scale_ft = float(active.get("map_scale_ft") or 0.0)
    aspect = ground.map_aspect(active)
    tracks = _capture_tracks(
        _capture_paths(request.app.state.settings), after,
        max_points=100_000, max_tracks=5_000,
    ) if scale_ft > 0 else []

    placed: list[tuple[dict[str, Any], list[_Placed], list[float]]] = []
    for tr in tracks:
        pts = _place_track(tr, active, scale_ft, aspect, after, before)
        if pts:
            placed.append((tr, pts, [p[0] for p in pts]))
    placed.sort(key=lambda e: (e[1][0][0], e[0]["camera"], e[0]["track_id"]))

    tracker = ObjectTracker()
    ended: list[FusedObject] = []
    n = int((before - after) / STEP_S) + 1
    for k in range(n):
        g = after + k * STEP_S
        now: list[TrackPos] = []
        for tr, pts, times in placed:
            s = _sample(pts, times, g)
            if s is None:
                continue
            now.append(TrackPos(
                camera=tr["camera"], track_id=tr["track_id"], label=tr["label"] or None,
                x=s[1], y=s[2], forward_ft=s[4], stationary=False, age_s=0.0,
                placed_by="site_pack", z_ft=s[3], site_ft=(s[1], s[2]),
            ))
        if now or tracker.objects:
            ended += tracker.update(g, now)
    ended += tracker.flush()

    ended = [o for o in ended if o.history]
    ended.sort(key=lambda o: (o.start, o.seq))
    owner = {key: o.id for o in ended for key in o.track_keys}
    return {
        "after": after, "before": before, "step_s": STEP_S,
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
            for o in ended
        ],
        "tracks": [
            {
                "camera": tr["camera"], "track_id": tr["track_id"], "label": tr["label"],
                "object_id": owner.get((tr["camera"], tr["track_id"])),
                "points": [[round(p[0], 2), round(p[1], 2), round(p[2], 2), round(p[3], 2)]
                           for p in pts],
            }
            for tr, pts, _ in placed
        ],
    }
