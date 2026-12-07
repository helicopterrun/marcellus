"""Visit class: what kind of visit was this, judged by how close a person got
to one boundary line on one camera?

The class is written to `encounters.visit_class` and logged; it changes no
notification. It exists so a rule can be scored against real visits (and walk
tests) before anything is allowed to alert on it. The one thing it can drive
is opt-in: with `mqtt_topic` set, each change of class on a visit still in
progress is published to MQTT (`EncounterService._announce_visit`), so a home
automation hub can act on it, e.g. switch a light on at a crossing.

One camera -- the "edge camera", chosen because it looks steeply down on the
boundary -- carries a line drawn in its image (`edge`). Every point of a
person's track on that camera is projected to the ground
(`push.ground.project`) and measured against the line in feet: positive is
the private side, negative the public side. Cross-camera map positions are
deliberately not used: on the reference site the cameras disagreed about one
person's map position by 18-41 ft, more than the area is deep.

Classes, first match wins:

1. ``resident``         the visit starts at a door: its first person sighting
                        is on a door camera, starts in a door zone, or first
                        appears inside a door rectangle on the edge camera
2. ``car_arrival``      first seen at least `inside_ft` inside the line within
                        `car_window_s` after a car drove in and stopped inside
3. ``unseen``           no track on the edge camera to judge by
4. ``pass_by``          never came within `near_ft` of the line
5. ``appeared_inside``  first seen at least `inside_ft` inside, with no door
                        or car to explain it
6. ``crossing``         came within `near_ft` of the line, or over it

Pure functions here; `load()` at the bottom does the two DB reads.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from marcellus.db import parse_path_data
from marcellus.push import ground

if TYPE_CHECKING:
    from marcellus.config import VisitClassSection

RESIDENT = "resident"
CAR_ARRIVAL = "car_arrival"
UNSEEN = "unseen"
PASS_BY = "pass_by"
APPEARED_INSIDE = "appeared_inside"
CROSSING = "crossing"

#: A car that starts up to this long AFTER the person still counts as "the
#: car they arrived in" (Frigate can open the person track a beat early).
_CAR_AFTER_S = 10.0
_VEHICLE_LABELS = ("car", "truck", "motorcycle", "bus")
_PERSON = "person"

Point = tuple[float, float, float]  # x, y (frame-normalised), t (epoch s)


@dataclass(frozen=True)
class Rig:
    """The edge camera's line and thresholds, with its projection facts."""

    camera: str
    edge: tuple[tuple[float, float], tuple[float, float]]
    inside: tuple[float, float]
    facts: Mapping[str, float]
    near_ft: float = 3.0
    inside_ft: float = 5.0
    car_window_s: float = 240.0
    car_min_travel: float = 0.25
    cameras: frozenset[str] = frozenset()
    door_cameras: frozenset[str] = frozenset()
    door_zones: frozenset[str] = frozenset()
    door_rects: tuple[tuple[float, float, float, float], ...] = ()
    #: MQTT topic prefix class changes are published under; "" = off.
    mqtt_topic: str = ""


@dataclass(frozen=True)
class VisitClass:
    cls: str
    #: Deepest point reached, feet past the line (negative = never reached it).
    #: None when there was no usable track on the edge camera.
    edge_ft: float | None
    #: Where the track first appeared, same measure.
    first_ft: float | None
    reason: str
    #: Newest evidence the class rests on (epoch s): the latest person track
    #: point on the edge camera or person member start. Set by `load()`; it
    #: lets the caller tell a visit in progress from a backfilled one.
    latest_ts: float | None = None


def rig_from_settings(raw: Mapping[str, Any] | VisitClassSection) -> Rig | None:
    """The configured rig (`encounters.visit_class`), or None when the
    feature is off, the section or line is malformed, or the edge camera has
    no optics facts to project with."""
    from marcellus.config import VisitClassSection as _Section

    try:
        cfg = raw if isinstance(raw, _Section) else _Section.model_validate(dict(raw))
    except ValueError:
        return None
    if not cfg.enabled or not cfg.edge_camera:
        return None
    try:
        (x0, y0), (x1, y1) = cfg.edge
        ix, iy = cfg.inside
        edge = ((float(x0), float(y0)), (float(x1), float(y1)))
        inside = (float(ix), float(iy))
        rects = tuple((float(a), float(b), float(c), float(d)) for a, b, c, d in cfg.door_rects)
    except (TypeError, ValueError):
        return None
    facts = ground.camera_ground(cfg.edge_camera)
    if facts is None:
        return None
    return Rig(
        camera=cfg.edge_camera,
        edge=edge,
        inside=inside,
        facts=facts,
        near_ft=cfg.near_ft,
        inside_ft=cfg.inside_ft,
        car_window_s=cfg.car_window_s,
        cameras=frozenset(cfg.cameras) | {cfg.edge_camera} | frozenset(cfg.door_cameras),
        door_cameras=frozenset(cfg.door_cameras),
        door_zones=frozenset(cfg.door_zones),
        door_rects=rects,
        mqtt_topic=clean_topic(cfg.mqtt_topic),
    )


def clean_topic(raw: str) -> str:
    """`mqtt_topic` as a publishable prefix: trimmed, no trailing slash, and
    "" (off) when it holds a wildcard, which is only valid for subscribing."""
    topic = raw.strip().strip("/")
    return "" if "#" in topic or "+" in topic else topic


def depth_ft(x: float, y: float, rig: Rig) -> float | None:
    """Signed ground distance (feet) from an image point to the line:
    positive on the `inside` reference point's side. None when the point,
    the line or the reference cannot be projected (near the horizon)."""
    facts = dict(rig.facts)
    a = ground.project(rig.edge[0][0], rig.edge[0][1], facts)
    b = ground.project(rig.edge[1][0], rig.edge[1][1], facts)
    ref = ground.project(rig.inside[0], rig.inside[1], facts)
    g = ground.project(x, y, facts)
    if a is None or b is None or ref is None or g is None:
        return None
    ux, uy = b[0] - a[0], b[1] - a[1]
    length = math.hypot(ux, uy)
    if length <= 0:
        return None

    def signed(p: tuple[float, float]) -> float:
        return ((p[0] - a[0]) * uy - (p[1] - a[1]) * ux) / length

    side = signed(ref)
    if side == 0:
        return None
    return signed(g) if side > 0 else -signed(g)


def _travel(points: Sequence[Point]) -> float:
    return sum(
        math.hypot(points[i + 1][0] - points[i][0], points[i + 1][1] - points[i][1])
        for i in range(len(points) - 1)
    )


def car_arrival_times(
    car_tracks: Sequence[tuple[float, Sequence[Point]]], rig: Rig
) -> list[float]:
    """Start times of the car tracks (`(event start, points)`) that drove in
    and ended inside the line: travelled at least `car_min_travel` of the
    frame and whose last point lies more than `near_ft` inside. A parked car
    re-detected in place does not travel, so it never counts."""
    out: list[float] = []
    for started, track in car_tracks:
        pts = sorted(track, key=lambda p: p[2])
        if len(pts) < 2 or _travel(pts) < rig.car_min_travel:
            continue
        last = depth_ft(pts[-1][0], pts[-1][1], rig)
        if last is not None and last > rig.near_ft:
            out.append(float(started))
    return out


def _strs(member: Mapping[str, Any], key: str) -> list[str]:
    value = member.get(key)
    if value is None:
        value = member.get(f"{key}_json")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return [str(v) for v in value] if isinstance(value, (list, tuple)) else []


def _in_rect(x: float, y: float, rects: Sequence[tuple[float, float, float, float]]) -> bool:
    return any(
        min(x0, x1) <= x <= max(x0, x1) and min(y0, y1) <= y <= max(y0, y1)
        for x0, y0, x1, y1 in rects
    )


def classify(
    members: Sequence[Mapping[str, Any]],
    person_points: Sequence[Point],
    car_arrivals: Sequence[float],
    rig: Rig,
) -> VisitClass | None:
    """Class of one encounter. `members` are its member dicts (`camera`,
    `start_time`, `first_zone`, and `labels`/`zones` as lists or raw
    `*_json`); `person_points` its person track points on the edge camera;
    `car_arrivals` from `car_arrival_times`. None when no person was seen on
    any of the rig's cameras -- the visit is not this rule's business."""
    people = sorted(
        (
            m
            for m in members
            if m.get("camera") in rig.cameras and _PERSON in _strs(m, "labels")
        ),
        key=lambda m: float(m["start_time"]),
    )
    if not people:
        return None
    start = float(people[0]["start_time"])

    pts = sorted(person_points, key=lambda p: p[2])
    depths = [d for d in (depth_ft(x, y, rig) for x, y, _ in pts) if d is not None]
    edge_ft = round(max(depths), 1) if depths else None
    first_ft = round(depths[0], 1) if depths else None

    first = people[0]
    zones = [z for z in _strs(first, "zones") if z]
    origin = str(first.get("first_zone") or "") or (sorted(zones)[0] if zones else "")
    if first.get("camera") in rig.door_cameras:
        return VisitClass(RESIDENT, edge_ft, first_ft, "door_camera")
    if origin in rig.door_zones:
        return VisitClass(RESIDENT, edge_ft, first_ft, "door_zone")
    if pts and _in_rect(pts[0][0], pts[0][1], rig.door_rects):
        return VisitClass(RESIDENT, edge_ft, first_ft, "door_rect")

    if first_ft is not None and first_ft >= rig.inside_ft and any(
        start - rig.car_window_s <= t <= start + _CAR_AFTER_S for t in car_arrivals
    ):
        return VisitClass(CAR_ARRIVAL, edge_ft, first_ft, "car_stopped_inside")
    if edge_ft is None or first_ft is None:
        return VisitClass(UNSEEN, None, None, "no_edge_track")
    if edge_ft < -rig.near_ft:
        return VisitClass(PASS_BY, edge_ft, first_ft, "stayed_outside")
    if first_ft >= rig.inside_ft:
        return VisitClass(APPEARED_INSIDE, edge_ft, first_ft, "first_seen_inside")
    return VisitClass(CROSSING, edge_ft, first_ft, "reached_edge")


# --------------------------------------------------------------------------
# I/O
# --------------------------------------------------------------------------


def _event_points(raw_data: Any) -> list[Point]:
    try:
        parsed = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, dict):
        return []
    return parse_path_data(parsed.get("path_data"))


def load(
    sidecar_conn: sqlite3.Connection,
    frigate_conn: sqlite3.Connection,
    encounter_id: str,
    rig: Rig,
) -> VisitClass | None:
    """Read one encounter's members (sidecar) and the edge camera's person
    and car tracks around it (Frigate, read-only), and classify. Raises
    sqlite3.Error on a DB failure; the caller treats that as "no class"."""
    members = [
        dict(r)
        for r in sidecar_conn.execute(
            "SELECT camera, start_time, labels_json, zones_json, first_zone, event_ids_json "
            "FROM encounter_members WHERE encounter_id = ? ORDER BY start_time, joined_at",
            (encounter_id,),
        ).fetchall()
    ]
    people = [
        m for m in members if m["camera"] in rig.cameras and _PERSON in _strs(m, "labels")
    ]
    if not people:
        return None
    start = min(float(m["start_time"]) for m in people)

    event_ids = [
        e for m in people if m["camera"] == rig.camera for e in _strs(m, "event_ids") if e
    ]
    person_points: list[Point] = []
    if event_ids:
        marks = ",".join("?" for _ in event_ids)
        for row in frigate_conn.execute(
            f"SELECT label, data FROM event WHERE id IN ({marks})", event_ids
        ).fetchall():
            if row["label"] == _PERSON:
                person_points.extend(_event_points(row["data"]))

    labels = ",".join("?" for _ in _VEHICLE_LABELS)
    car_rows = frigate_conn.execute(
        f"SELECT start_time, data FROM event WHERE camera = ? AND label IN ({labels}) "
        "AND start_time BETWEEN ? AND ?",
        (rig.camera, *_VEHICLE_LABELS, start - rig.car_window_s, start + _CAR_AFTER_S),
    ).fetchall()
    arrivals = car_arrival_times(
        [(float(r["start_time"]), _event_points(r["data"])) for r in car_rows], rig
    )
    got = classify(members, person_points, arrivals, rig)
    if got is None:
        return None
    latest = max([start, *(float(m["start_time"]) for m in people), *(p[2] for p in person_points)])
    return replace(got, latest_ts=latest)


def save(sidecar_conn: sqlite3.Connection, encounter_id: str, vc: VisitClass | None) -> str | None:
    """Write the class (or clear it) and return the class that was stored
    before, so the caller can log a change. Does not commit."""
    row = sidecar_conn.execute(
        "SELECT visit_class FROM encounters WHERE id = ?", (encounter_id,)
    ).fetchone()
    before = row["visit_class"] if row is not None else None
    sidecar_conn.execute(
        "UPDATE encounters SET visit_class = ?, visit_edge_ft = ?, visit_reason = ? WHERE id = ?",
        (
            vc.cls if vc else None,
            vc.edge_ft if vc else None,
            vc.reason if vc else None,
            encounter_id,
        ),
    )
    return str(before) if before is not None else None
