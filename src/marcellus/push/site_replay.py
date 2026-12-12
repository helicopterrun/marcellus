"""Replay fused objects from the MQTT capture (pure function, no request).

The same `ObjectTracker` the live loop runs, fed from recorded per-update
tracks resampled onto a 0.5 s grid, so a past moment can be replayed with the
same stable ids and merge rules. Positions are site-pack feet (the pack's own
frame), not map coordinates, and only pack placements count.

Used by `GET /v1/site/objects` (`routes/site_objects.py`) and by the
encounters geometry evaluator (`encounters/geometry_eval.py`).
"""

from __future__ import annotations

import bisect
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from marcellus.push import ground, policy_settings
from marcellus.push.fusion import TrackPos
from marcellus.push.objects import HOLD_S, FusedObject, ObjectTracker

STEP_S = 0.5
MAX_WINDOW_S = 3600.0
#: A track's last position is held this long past its final point.
TAIL_S = 1.0

# (t, x_ft, y_ft, z_ft, range_ft)
Placed = tuple[float, float, float, float, float]


@dataclass
class ReplayTrack:
    camera: str
    track_id: str
    label: str
    #: Fused object the track belonged to (None only if it never fed the tracker).
    object_id: str | None
    #: Pack placements that were ok, in time order.
    points: list[Placed]
    times: list[float] = field(default_factory=list, repr=False)

    def __post_init__(self) -> None:
        if not self.times:
            self.times = [p[0] for p in self.points]


@dataclass
class ReplayResult:
    after: float
    before: float
    objects: list[FusedObject]
    tracks: list[ReplayTrack]
    step_s: float = STEP_S


def _place_track(
    track: dict[str, Any], active: dict[str, Any], scale_ft: float, aspect: float,
    after: float, before: float,
) -> list[Placed]:
    layout_table = active.get("camera_layout") or {}
    layout = layout_table.get(track["camera"]) or {}
    out: list[Placed] = []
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


def sample(points: Sequence[Placed], times: Sequence[float], g: float) -> Placed | None:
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


def replay(after: float, before: float, capture_paths: list[Path]) -> ReplayResult:
    """Replay [after, before] over the capture. The caller checks the window
    and that a site pack is loaded; with no map scale the result is empty."""
    from marcellus.routes.replay import _capture_tracks

    active = policy_settings.get_active()
    scale_ft = float(active.get("map_scale_ft") or 0.0)
    aspect = ground.map_aspect(active)
    tracks = _capture_tracks(
        capture_paths, after, max_points=100_000, max_tracks=5_000,
    ) if scale_ft > 0 else []

    placed: list[tuple[dict[str, Any], list[Placed], list[float]]] = []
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
            s = sample(pts, times, g)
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
    return ReplayResult(
        after=after, before=before, objects=ended,
        tracks=[
            ReplayTrack(
                camera=tr["camera"], track_id=tr["track_id"], label=tr["label"],
                object_id=owner.get((tr["camera"], tr["track_id"])),
                points=pts, times=times,
            )
            for tr, pts, times in placed
        ],
    )
