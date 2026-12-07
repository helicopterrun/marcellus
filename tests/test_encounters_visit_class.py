"""Visit class (encounters/visit_class.py): pure rules, DB loader, and the
service hook staying out of the way."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from marcellus import db
from marcellus.config import Settings, VisitClassSection
from marcellus.encounters import visit_class as vc
from marcellus.encounters.adjacency import Adjacency
from marcellus.encounters.service import EncounterService

# A camera 40 ft up looking 65 degrees down: the boundary runs diagonally
# through its image, private side toward the bottom-left.
FACTS = {"hfov": 70.9, "vfov": 43.6, "mount_ft": 40.0, "tilt_deg": 65.0}
RIG = vc.Rig(
    camera="edge-cam",
    edge=((0.281, 0.175), (0.999, 0.72)),
    inside=(0.5, 0.8),
    facts=FACTS,
    cameras=frozenset({"edge-cam", "stairs", "shed"}),
    door_cameras=frozenset({"shed"}),
    door_zones=frozenset({"back_walkway"}),
    door_rects=((0.0, 0.92, 1.0, 1.0),),
)

OUTSIDE = [(0.60, 0.20, 100.0), (0.75, 0.25, 102.0), (0.90, 0.30, 104.0)]
AT_EDGE = [(0.63, 0.443, 100.0), (0.77, 0.42, 102.0), (0.95, 0.49, 104.0)]
INSIDE = [(0.35, 0.80, 100.0), (0.40, 0.75, 102.0)]


def _member(camera: str = "edge-cam", start: float = 100.0, **kw: Any) -> dict[str, Any]:
    return {"camera": camera, "start_time": start, "labels": ["person"], "zones": [], **kw}


def test_depth_sign_follows_the_inside_point() -> None:
    inside = vc.depth_ft(0.35, 0.80, RIG)
    outside = vc.depth_ft(0.75, 0.25, RIG)
    assert inside is not None and inside > 5
    assert outside is not None and outside < -3
    flipped = vc.Rig(camera="edge-cam", edge=RIG.edge, inside=(0.75, 0.25), facts=FACTS)
    assert vc.depth_ft(0.35, 0.80, flipped) == pytest.approx(-inside)


def test_depth_is_none_above_the_horizon() -> None:
    level = vc.Rig(
        camera="c", edge=((0.1, 0.8), (0.9, 0.8)), inside=(0.5, 0.95),
        facts={"hfov": 90.0, "vfov": 60.0, "mount_ft": 8.0, "tilt_deg": 10.0},
    )
    assert vc.depth_ft(0.5, 0.05, level) is None


def test_pass_by_stays_outside() -> None:
    got = vc.classify([_member()], OUTSIDE, [], RIG)
    assert got is not None and got.cls == vc.PASS_BY
    assert got.edge_ft is not None and got.edge_ft < -RIG.near_ft


def test_track_first_seen_at_the_line_is_a_crossing() -> None:
    """The reference case: a person only tracked as he walks away, starting
    a hand's width inside the line."""
    got = vc.classify([_member()], AT_EDGE, [], RIG)
    assert got is not None and got.cls == vc.CROSSING
    assert got.edge_ft is not None and abs(got.edge_ft) < 1.0


def test_first_seen_inside_without_explanation() -> None:
    got = vc.classify([_member()], INSIDE, [], RIG)
    assert got is not None and got.cls == vc.APPEARED_INSIDE


def test_car_arrival_needs_a_recent_car() -> None:
    assert vc.classify([_member()], INSIDE, [-500.0], RIG).cls == vc.APPEARED_INSIDE  # type: ignore[union-attr]
    got = vc.classify([_member()], INSIDE, [100.0 - 60.0], RIG)
    assert got is not None and got.cls == vc.CAR_ARRIVAL


def test_a_car_does_not_excuse_someone_at_the_edge() -> None:
    got = vc.classify([_member()], AT_EDGE, [90.0], RIG)
    assert got is not None and got.cls == vc.CROSSING


@pytest.mark.parametrize(
    ("members", "points", "reason"),
    [
        ([_member("shed", 90.0), _member()], INSIDE, "door_camera"),
        ([_member(first_zone="back_walkway")], INSIDE, "door_zone"),
        ([_member(zones=["back_walkway"])], INSIDE, "door_zone"),
        ([_member()], [(0.4, 0.97, 100.0), (0.4, 0.8, 102.0)], "door_rect"),
    ],
)
def test_resident_starts_at_a_door(
    members: list[dict[str, Any]], points: list[vc.Point], reason: str
) -> None:
    got = vc.classify(members, points, [], RIG)
    assert got is not None and (got.cls, got.reason) == (vc.RESIDENT, reason)


def test_unseen_without_an_edge_track() -> None:
    got = vc.classify([_member("stairs")], [], [], RIG)
    assert got is not None and got.cls == vc.UNSEEN and got.edge_ft is None


def test_no_class_without_a_person_on_the_rig_cameras() -> None:
    assert vc.classify([_member("front-door")], OUTSIDE, [], RIG) is None
    assert vc.classify([{**_member(), "labels": ["cat"]}], OUTSIDE, [], RIG) is None


def test_car_arrival_times_ignore_parked_and_departing_cars() -> None:
    drove_in = [(0.9, 0.3, 10.0), (0.6, 0.6, 12.0), (0.4, 0.8, 14.0)]
    parked = [(0.4, 0.8, 10.0), (0.41, 0.8, 30.0)]
    drove_out = list(reversed([(x, y, 40.0 - t) for x, y, t in drove_in]))
    got = vc.car_arrival_times([(9.0, drove_in), (10.0, parked), (26.0, drove_out)], RIG)
    assert got == [9.0]


def test_rig_from_settings_off_or_unprojectable(monkeypatch: pytest.MonkeyPatch) -> None:
    assert vc.rig_from_settings(VisitClassSection()) is None
    cfg = VisitClassSection(enabled=True, edge_camera="edge-cam", door_cameras=["shed"])
    monkeypatch.setattr(vc.ground, "camera_ground", lambda _c: None)
    assert vc.rig_from_settings(cfg) is None
    monkeypatch.setattr(vc.ground, "camera_ground", lambda _c: FACTS)
    rig = vc.rig_from_settings(cfg)
    assert rig is not None and rig.cameras == frozenset({"edge-cam", "shed"})
    bad = VisitClassSection(enabled=True, edge_camera="edge-cam", edge=[[0.1], [0.2, 0.3]])
    assert vc.rig_from_settings(bad) is None
    assert vc.rig_from_settings({"enabled": True, "edge_camera": "edge-cam"}) is not None
    assert vc.rig_from_settings({"enabled": "sometimes"}) is None
    assert vc.rig_from_settings({}) is None


# --------------------------------------------------------------------------
# DB
# --------------------------------------------------------------------------

EVENT_SCHEMA = (
    "CREATE TABLE event (id TEXT PRIMARY KEY, label TEXT, camera TEXT, "
    "start_time REAL, zones TEXT, data TEXT)"
)


def _frigate(tmp_path: Path, events: list[tuple[str, str, float, list[vc.Point]]]) -> Path:
    p = tmp_path / "frigate.db"
    conn = sqlite3.connect(p)
    conn.execute(EVENT_SCHEMA)
    for eid, label, start, pts in events:
        data = json.dumps({"path_data": [[[x, y], t] for x, y, t in pts]})
        conn.execute(
            "INSERT INTO event VALUES (?, ?, 'edge-cam', ?, '[]', ?)", (eid, label, start, data)
        )
    conn.commit()
    conn.close()
    return p


def _encounter(conn: sqlite3.Connection, event_ids: list[str], start: float = 100.0) -> None:
    conn.execute(
        "INSERT INTO encounters (id, start_time, updated_at) VALUES ('e1', ?, ?)", (start, start)
    )
    conn.execute(
        "INSERT INTO encounter_members (atom_id, encounter_id, camera, start_time, severity, "
        "labels_json, zones_json, event_ids_json, sub_labels_json, link_reason, confidence, "
        "joined_at) VALUES ('a1', 'e1', 'edge-cam', ?, 'detection', ?, '[]', ?, "
        "'[]', 'new', 1.0, ?)",
        (start, json.dumps(["person"]), json.dumps(event_ids), start),
    )
    conn.commit()


def test_load_and_save_round_trip(tmp_path: Path) -> None:
    drove_in = [(0.9, 0.3, 40.0), (0.6, 0.6, 42.0), (0.4, 0.8, 44.0)]
    frigate_db = _frigate(
        tmp_path, [("p1", "person", 100.0, INSIDE), ("c1", "car", 40.0, drove_in)]
    )
    sidecar = db.open_sidecar(tmp_path / "sidecar.db")
    _encounter(sidecar, ["p1"])
    fconn = db.open_frigate_ro(frigate_db)
    try:
        got = vc.load(sidecar, fconn, "e1", RIG)
        assert got is not None and got.cls == vc.CAR_ARRIVAL
        assert vc.save(sidecar, "e1", got) is None
        assert vc.save(sidecar, "e1", None) == vc.CAR_ARRIVAL
        row = sidecar.execute("SELECT visit_class, visit_edge_ft FROM encounters").fetchone()
        assert tuple(row) == (None, None)
        assert vc.load(sidecar, fconn, "missing", RIG) is None
    finally:
        fconn.close()
        sidecar.close()


def _service(tmp_path: Path, frigate_db: Path, **visit: Any) -> EncounterService:
    cfg = tmp_path / "frigate-config.yml"
    cfg.write_text("cameras: {}\n")
    settings = Settings(
        frigate={"base_url": "http://frigate.test:5000", "config_path": cfg, "db_path": frigate_db},
        sidecar={"db_path": tmp_path / "sidecar.db"},
        encounters={"enabled": True, "visit_class": visit},
    )
    return EncounterService(settings, adjacency=Adjacency(edges=frozenset()))


def test_service_hook_records_the_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frigate_db = _frigate(tmp_path, [("p1", "person", 100.0, AT_EDGE)])
    svc = _service(tmp_path, frigate_db, enabled=True, edge_camera="edge-cam")
    monkeypatch.setattr(vc, "rig_from_settings", lambda _cfg: RIG)
    conn = db.open_sidecar(tmp_path / "sidecar.db")
    try:
        _encounter(conn, ["p1"])
        svc._classify_visit(conn, "e1")
        row = conn.execute("SELECT visit_class, visit_reason FROM encounters").fetchone()
        assert tuple(row) == (vc.CROSSING, "reached_edge")
    finally:
        conn.close()


def test_service_hook_is_a_no_op_when_off_and_never_raises(tmp_path: Path) -> None:
    frigate_db = _frigate(tmp_path, [])
    conn = db.open_sidecar(tmp_path / "sidecar.db")
    try:
        _encounter(conn, ["p1"])
        _service(tmp_path, frigate_db)._classify_visit(conn, "e1")
        assert conn.execute("SELECT visit_class FROM encounters").fetchone()[0] is None
        # On, but the Frigate DB is gone: swallowed, nothing written.
        svc = _service(tmp_path, tmp_path / "nope.db", enabled=True, edge_camera="edge-cam")
        svc._classify_visit(conn, "e1")
        assert conn.execute("SELECT visit_class FROM encounters").fetchone()[0] is None
    finally:
        conn.close()


def _announcing_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, now: float, topic: str = "home/visits"
) -> tuple[EncounterService, list[tuple[str, dict[str, Any]]]]:
    frigate_db = _frigate(tmp_path, [("p1", "person", 100.0, AT_EDGE)])
    svc = _service(tmp_path, frigate_db, enabled=True, edge_camera="edge-cam")
    svc._now = lambda: now
    rig = vc.Rig(**{**RIG.__dict__, "mqtt_topic": topic})
    monkeypatch.setattr(vc, "rig_from_settings", lambda _cfg: rig)
    sent: list[tuple[str, dict[str, Any]]] = []

    def publish(topic: str, payload: str) -> bool:
        sent.append((topic, json.loads(payload)))
        return True

    svc.publish_visit = publish
    return svc, sent


def test_class_change_is_announced_once_on_mqtt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # AT_EDGE's last point is at t=104; "now" is 6 s later -- a live visit.
    svc, sent = _announcing_service(tmp_path, monkeypatch, now=110.0)
    conn = db.open_sidecar(tmp_path / "sidecar.db")
    try:
        _encounter(conn, ["p1"])
        svc._classify_visit(conn, "e1")
        svc._classify_visit(conn, "e1")  # same class again: nothing new to say
    finally:
        conn.close()
    assert len(sent) == 1
    topic, payload = sent[0]
    assert topic == "home/visits/crossing"
    assert payload["class"] == vc.CROSSING and payload["previous"] is None
    assert payload["encounter_id"] == "e1" and payload["camera"] == "edge-cam"
    assert payload["reason"] == "reached_edge" and payload["ts"] == 110.0
    assert isinstance(payload["night"], bool) and isinstance(payload["edge_ft"], float)


@pytest.mark.parametrize(
    ("now", "topic"),
    [
        (104.0 + 3600, "home/visits"),  # backfilled an hour later: stay silent
        (110.0, ""),  # no topic configured
    ],
)
def test_no_announcement_for_old_visits_or_without_a_topic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, now: float, topic: str
) -> None:
    svc, sent = _announcing_service(tmp_path, monkeypatch, now=now, topic=topic)
    conn = db.open_sidecar(tmp_path / "sidecar.db")
    try:
        _encounter(conn, ["p1"])
        svc._classify_visit(conn, "e1")
        assert conn.execute("SELECT visit_class FROM encounters").fetchone()[0] == vc.CROSSING
    finally:
        conn.close()
    assert sent == []


def test_a_failing_publish_never_blocks_the_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _sent = _announcing_service(tmp_path, monkeypatch, now=110.0)

    def boom(_topic: str, _payload: str) -> bool:
        raise RuntimeError("broker gone")

    svc.publish_visit = boom
    conn = db.open_sidecar(tmp_path / "sidecar.db")
    try:
        _encounter(conn, ["p1"])
        svc._classify_visit(conn, "e1")
        assert conn.execute("SELECT visit_class FROM encounters").fetchone()[0] == vc.CROSSING
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("raw", "want"),
    [("home/visits", "home/visits"), (" /home/visits/ ", "home/visits"), ("home/#", ""), ("", "")],
)
def test_clean_topic(raw: str, want: str) -> None:
    assert vc.clean_topic(raw) == want
