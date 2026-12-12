"""Ground-plane projection: image coordinates -> real-world feet.

Built entirely from the settings-backed per-camera rig facts (measured HFOV,
mount height, tilt — `camera_optics`, onboarded/edited on the /cameras
page) — no zone dimension measurements required.
A first-order pinhole model over flat ground: accurate enough (±25%) to
separate walking from running and to place tracks on the layout map, and
honest about its limits — anything near the horizon or beyond
_MAX_FORWARD_FT projects to None instead of a wild number.

Frigate's built-in speed estimation (zone `distances`) stays the upgrade
path if zones ever get measured; this module exists so speed works today.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Any

from marcellus.analysis import optics
from marcellus.push import policy_settings, site_pack

#: Beyond this forward distance the depression angle is so shallow that a
#: one-pixel error swings the estimate by tens of feet — refuse to guess.
_MAX_FORWARD_FT = 150.0
#: Minimum depression angle (degrees) for a usable projection.
_MIN_DEPRESSION_DEG = 1.0
#: Speed bins (ft/s). Brisk walk ~4.4 ft/s, slow jog ~7.5 ft/s.
RUNNING_FT_S = 7.0
WALKING_FT_S = 1.5
#: Segments must span at least this much time for a stable estimate.
_MIN_SEGMENT_DT_S = 0.4

_DETECT_ASPECT = (16, 9)


def camera_ground(camera: str) -> dict[str, float] | None:
    """Per-camera projection facts from the settings-backed `camera_optics`
    table (onboarded on /cameras), or None when the camera hasn't been
    onboarded or lacks the needed numbers. Reads the live policy per call,
    so an optics edit applies on the next event with no restart."""
    facts = policy_settings.camera_optics(camera)
    if not facts:
        return None
    hfov, mount, tilt = facts.get("hfov"), facts.get("mount_ft"), facts.get("tilt_deg")
    if not hfov or not mount or tilt is None:
        return None
    vfov = facts.get("vfov")
    if not vfov:
        vfov = optics.vfov_from_hfov(float(hfov), *_DETECT_ASPECT)
    return {
        "hfov": float(hfov),
        "mount_ft": float(mount),
        "tilt_deg": float(tilt),
        "vfov": float(vfov),
    }


def project(
    x_norm: float, y_norm: float, facts: dict[str, float],
) -> tuple[float, float] | None:
    """Image point -> (forward_ft, lateral_ft) in the camera's ground frame.
    Forward is along the optical axis' ground projection; lateral is
    camera-right. None when the point sits at/above the effective horizon
    or projects past _MAX_FORWARD_FT.

    Full pinhole ray/ground intersection. The earlier first-order version
    (depression linear in v, lateral scaled by ground forward) understated
    lateral by a factor of ~1/cos(tilt) and bent rows near the frame edge —
    at a 45° tilt that's a 30%+ error, which made landmark calibration
    report large residuals on correct clicks."""
    # Image-plane offsets, normalized to a focal length of 1.
    a = (x_norm - 0.5) * 2.0 * math.tan(math.radians(facts["hfov"]) / 2.0)
    b = (y_norm - 0.5) * 2.0 * math.tan(math.radians(facts["vfov"]) / 2.0)
    t = math.radians(facts["tilt_deg"])
    # Ray direction: down-component and horizontal forward-component of the
    # optical axis tilted down by t, with the image offset rotated along.
    down = math.sin(t) + b * math.cos(t)
    horiz = math.cos(t) - b * math.sin(t)
    depression = math.degrees(math.atan2(down, horiz))
    if depression < _MIN_DEPRESSION_DEG:
        return None
    s = facts["mount_ft"] / down  # ray parameter where it meets the ground
    forward = s * horiz
    if forward > _MAX_FORWARD_FT or forward < 0:
        return None
    return (forward, s * a)


def speed_ft_s(
    path_data: list[tuple[float, float, float]] | tuple[tuple[float, float, float], ...],
    camera: str,
) -> float | None:
    """Median ground speed over the trail's recent usable segments. None
    when the camera lacks projection facts, points lack timestamps, or no
    segment spans enough time with both endpoints projectable."""
    facts = camera_ground(camera)
    if facts is None or not path_data or len(path_data) < 2:
        return None
    pts = [p for p in path_data if len(p) >= 3 and p[2] > 0]
    if len(pts) < 2:
        return None
    speeds: list[float] = []
    # Walk backward pairing each point with the nearest earlier point that
    # gives a >= _MIN_SEGMENT_DT_S span; up to 3 segments, newest first.
    i = len(pts) - 1
    while i > 0 and len(speeds) < 3:
        j = i - 1
        while j >= 0 and pts[i][2] - pts[j][2] < _MIN_SEGMENT_DT_S:
            j -= 1
        if j < 0:
            break
        a, b = pts[j], pts[i]
        ga, gb = project(a[0], a[1], facts), project(b[0], b[1], facts)
        dt = b[2] - a[2]
        if ga is not None and gb is not None and dt > 0:
            dist = math.hypot(gb[0] - ga[0], gb[1] - ga[1])
            speeds.append(dist / dt)
        i = j
    if not speeds:
        return None
    return statistics.median(speeds)


def speed_label(ft_s: float | None) -> str | None:
    """Honest bins only — no numeric mph from a ±25% model."""
    if ft_s is None:
        return None
    if ft_s >= RUNNING_FT_S:
        return "running"
    if ft_s >= WALKING_FT_S:
        return "walking"
    return None


@dataclass(frozen=True)
class WorldPoint:
    """One image point placed on the layout map.

    `x`/`y` are layout-map coordinates (as `world_position` returns).
    `forward_ft` is the camera-forward distance for the flat model, or the
    horizontal range for a site-pack placement. `placed_by` is "site_pack"
    or "flat"; `z_ft` and `placement` are only set for the pack."""

    x: float
    y: float
    forward_ft: float
    placed_by: str
    z_ft: float | None = None
    placement: site_pack.Placement | None = None


def _layout_table(layout_table: dict[str, Any] | None) -> dict[str, Any]:
    if layout_table is not None:
        return layout_table
    return policy_settings.get_active().get("camera_layout") or {}


def packed(
    camera: str, *, scale_ft: float, aspect_h_over_w: float = 1.0,
    layout_table: dict[str, Any] | None = None,
) -> bool:
    """True when `camera` is placed by the loaded site pack: it is in the
    pack AND the pack has a usable site->map fit. Such a camera never falls
    back to the flat model."""
    if not scale_ft or scale_ft <= 0 or not site_pack.has_camera(camera):
        return False
    if not aspect_h_over_w or aspect_h_over_w <= 0:
        aspect_h_over_w = 1.0
    fit, _ = site_pack.map_fit(_layout_table(layout_table), scale_ft, aspect_h_over_w)
    return fit is not None


def world_placement(
    x_norm: float, y_norm: float, *,
    camera: str,
    layout_entry: dict[str, float],
    scale_ft: float,
    aspect_h_over_w: float = 1.0,
    layout_table: dict[str, Any] | None = None,
) -> WorldPoint | None:
    """Like `world_position` but with the provenance: map x/y plus whether
    the site pack or the flat model placed it, and the pack's z/Placement.

    A camera in the loaded pack is placed by the pack only: if the
    placement is not ok the result is None (no flat fallback). Cameras not
    in the pack (or when no usable pack/fit exists) use the flat model."""
    if not scale_ft or scale_ft <= 0:
        return None
    if not aspect_h_over_w or aspect_h_over_w <= 0:
        aspect_h_over_w = 1.0
    table = _layout_table(layout_table)
    if packed(camera, scale_ft=scale_ft, aspect_h_over_w=aspect_h_over_w, layout_table=table):
        fit, _ = site_pack.map_fit(table, scale_ft, aspect_h_over_w)
        pl = site_pack.place(camera, x_norm, y_norm)
        if (
            fit is None or pl is None or not pl.ok or pl.x_ft is None
            or pl.y_ft is None or pl.range_ft is None
        ):
            return None
        mx, my = fit.apply(pl.x_ft, pl.y_ft)
        return WorldPoint(
            x=mx / scale_ft, y=my / (scale_ft * aspect_h_over_w),
            forward_ft=pl.range_ft, placed_by="site_pack", z_ft=pl.z_ft, placement=pl,
        )
    facts = camera_ground(camera)
    azimuth = layout_entry.get("azimuth")
    if facts is None or azimuth is None:
        return None
    g = project(x_norm, y_norm, facts)
    if g is None:
        return None
    forward, lateral = g
    rad = math.radians(azimuth)
    # Map coords y-down, compass 0 = north = -y: view = (sin, -cos),
    # camera-right = (cos, sin).
    dx = (forward * math.sin(rad) + lateral * math.cos(rad)) / scale_ft
    dy = (forward * -math.cos(rad) + lateral * math.sin(rad)) / (scale_ft * aspect_h_over_w)
    return WorldPoint(
        x=layout_entry.get("x", 0.0) + dx, y=layout_entry.get("y", 0.0) + dy,
        forward_ft=forward, placed_by="flat",
    )


def world_position(
    x_norm: float, y_norm: float, *,
    camera: str,
    layout_entry: dict[str, float],
    scale_ft: float,
    aspect_h_over_w: float = 1.0,
) -> tuple[float, float] | None:
    """Image point -> layout-map coordinates (0..1-ish space, may exceed
    the map edges). Requires the camera's map position + pie azimuth and
    the map's real-world width (`map_scale_ft`). `aspect_h_over_w` is the
    map's height/width ratio (an uploaded floorplan is rarely square): the
    map's real height is `scale_ft * aspect`, so normalized y-feet convert
    at that rate. A camera in the loaded site pack is placed by the pack
    (None when that placement is not ok); see `world_placement`."""
    wp = world_placement(
        x_norm, y_norm, camera=camera, layout_entry=layout_entry,
        scale_ft=scale_ft, aspect_h_over_w=aspect_h_over_w,
    )
    return None if wp is None else (wp.x, wp.y)


def distance_to_secure_ft(
    x: float, y: float, secure_area: dict[str, float] | None,
    *, scale_ft: float | None, aspect_h_over_w: float = 1.0,
) -> float | None:
    """Distance in feet from a map point to the secure-area rectangle.

    0.0 inside the rectangle; None when the secure area or map scale is
    missing. Map coords are normalized with y scaled by the floorplan
    aspect, so the y-leg converts through scale·aspect.
    """
    if not isinstance(secure_area, dict) or not scale_ft or scale_ft <= 0:
        return None
    try:
        x0, x1 = sorted((float(secure_area["x0"]), float(secure_area["x1"])))
        y0, y1 = sorted((float(secure_area["y0"]), float(secure_area["y1"])))
    except (KeyError, TypeError, ValueError):
        return None
    if not aspect_h_over_w or aspect_h_over_w <= 0:
        aspect_h_over_w = 1.0
    dx = max(x0 - x, 0.0, x - x1)
    dy = max(y0 - y, 0.0, y - y1)
    return math.hypot(dx * scale_ft, dy * scale_ft * aspect_h_over_w)


def site_ft_per_map_ft(
    *, scale_ft: float | None, aspect_h_over_w: float = 1.0,
    layout_table: dict[str, Any] | None = None,
) -> float:
    """Real feet per map foot for distances measured between pack-placed
    points and things drawn on the map (secure area, camera dots).

    The site->map fit absorbs any mismatch between the map's set scale and
    the art the camera dots were placed on (a floorplan whose building
    drawing is not to the survey's scale, say), so map-foot distances from
    pack placements are off by the fit's scale. 1.0 when there is no fit."""
    if not scale_ft or scale_ft <= 0:
        return 1.0
    if not aspect_h_over_w or aspect_h_over_w <= 0:
        aspect_h_over_w = 1.0
    fit, _ = site_pack.map_fit(_layout_table(layout_table), scale_ft, aspect_h_over_w)
    if fit is None or abs(fit.a) <= 1e-9:
        return 1.0
    return 1.0 / abs(fit.a)


def map_aspect(settings: dict[str, Any]) -> float:
    """The layout map's height/width ratio: the uploaded floorplan's pixel
    aspect when one is set, else 1.0 (the square default map)."""
    fp = settings.get("floorplan")
    if isinstance(fp, dict) and fp.get("w") and fp.get("h"):
        return float(fp["h"]) / float(fp["w"])
    return 1.0
