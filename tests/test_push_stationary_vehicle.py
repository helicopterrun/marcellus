"""A vehicle that has not moved gets no card; one that starts moving gets its
card then; a vehicle lost where it stands is not said to have left."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from marcellus import db
from marcellus.config import PushSection
from marcellus.push import delivery_wire, policy_settings
from marcellus.push.delivery_wire import (
    handle_delivery_event,
    handle_delivery_resolve,
)
from marcellus.push.engine import PushEngine
from marcellus.push.models import Device, ReviewEvent
from marcellus.push.situations import TrackStore
from marcellus.push.transport import LogTransport

T0 = 1_796_000_000.0
CAM = "driveway"
PARKED = (0.72, 0.51)


@pytest.fixture(autouse=True)
def _policy():
    settings = policy_settings.default_settings()
    settings["zone_classes"] = {"parking_area": "yard", "garden": "yard"}
    policy_settings.apply_settings(settings)
    delivery_wire.forget_held_vehicles()
    yield
    delivery_wire.forget_held_vehicles()
    policy_settings.reset_for_tests()


def _device() -> Device:
    return Device(
        apns_token="tok1", device_id="d_tok1", bundle_id="com.example.Elsinore",
        environment="sandbox", min_severity="detection",
    )


def _event(track: str, label: str = "car") -> ReviewEvent:
    return ReviewEvent(
        review_id=f"r-{track}", camera=CAM, severity="detection", labels=(label,),
        track_ids=(track,), zones=("parking_area",),
    )


def _object(
    track: str, path: list[tuple[float, float]], *, type_: str = "update",
    stationary: bool = False, zones: tuple[str, ...] = ("parking_area",),
    label: str = "car",
) -> dict:
    after = {
        "id": track, "camera": CAM, "label": label, "stationary": stationary,
        "current_zones": list(zones), "entered_zones": ["parking_area"],
        "path_data": [[[x, y], T0 + n] for n, (x, y) in enumerate(path)],
    }
    return {"type": type_, "before": after, "after": after}


def _cards(transport: LogTransport) -> list[dict]:
    return [s["payload"] for s in transport.sent if not s.get("live_activity")]


def _engine(db_path: Path, transport: LogTransport, **config: object) -> PushEngine:
    conn = db.open_sidecar(db_path)
    from marcellus.push import store
    store.upsert_device(
        conn, apns_token="tok1", bundle_id="com.example.Elsinore",
        environment="sandbox", cameras=[], min_severity="detection",
    )
    conn.commit()
    conn.close()
    engine = PushEngine(db_path=str(db_path), transport=transport, server_id="s_test")
    engine.push_config = PushSection(delivery_enabled=True, **config)  # type: ignore[arg-type]
    return engine


def _decisions(db_path: Path) -> list[dict]:
    conn = db.open_sidecar(db_path)
    try:
        return [
            dict(r) for r in conn.execute(
                "SELECT mutation, level, reasons_csv, stage, event_id FROM push_decisions"
                " ORDER BY rowid"
            )
        ]
    finally:
        conn.close()


def test_movement_is_measured_since_the_object_last_stood_still() -> None:
    store = TrackStore()

    def see(path: list[tuple[float, float]], stationary: bool = False) -> float:
        store.observe_object(
            CAM, "t", ("parking_area",), now=T0, stationary=stationary,
            path_data=tuple((x, y, T0) for x, y in path),
        )
        state = store.get(CAM, "t")
        assert state is not None
        return state.moved_frac

    arrival = [(0.05, 0.9), (0.4, 0.7), PARKED]
    assert see(arrival) == pytest.approx(0.67)
    assert see(arrival, stationary=True) == 0.0  # parked: the arrival no longer counts
    assert see([*arrival, (0.74, 0.52)]) == pytest.approx(0.02)  # box jitter
    assert see([*arrival, (0.74, 0.52), (0.5, 0.7)]) == pytest.approx(0.22)


@pytest.mark.asyncio
async def test_a_parked_car_creates_nothing_and_is_recorded(sidecar_db_path: Path) -> None:
    transport = LogTransport()
    engine = _engine(sidecar_db_path, transport)
    # The shape of the real case: three positions in the first second as the
    # box settles (0.07 of the frame), then stationary until dropped.
    settle = [(0.718, 0.508), (0.732, 0.519), (0.789, 0.540)]
    await engine.handle_object_payload(_object("car1", settle[:1], type_="new"))
    await engine.handle_object_payload(_object("car1", settle))
    await engine.handle_event(_event("car1"))
    await engine.handle_event(_event("car1"))
    await engine.handle_object_payload(_object("car1", settle, stationary=True))
    await engine.handle_object_payload(_object("car1", settle, type_="end", stationary=True))

    assert transport.sent == []
    rows = _decisions(sidecar_db_path)
    assert len(rows) == 1  # once per track, not once per review message
    assert rows[0]["mutation"] == "suppressed"
    assert rows[0]["stage"] == "stationary_vehicle"
    assert "stationary_vehicle" in rows[0]["reasons_csv"].split(",")
    assert rows[0]["event_id"] == "car1"
    assert delivery_wire._held_vehicles == {}  # dropped with the track


@pytest.mark.asyncio
async def test_the_card_is_created_when_the_parked_car_moves(sidecar_db_path: Path) -> None:
    transport = LogTransport()
    engine = _engine(sidecar_db_path, transport)
    await engine.handle_object_payload(_object("car1", [PARKED], type_="new"))
    await engine.handle_event(_event("car1"))
    await engine.handle_object_payload(_object("car1", [PARKED], stationary=True))
    assert _cards(transport) == []

    # A nudge under the threshold is still not movement.
    await engine.handle_object_payload(_object("car1", [PARKED, (0.70, 0.55)]))
    assert _cards(transport) == []

    await engine.handle_object_payload(_object("car1", [PARKED, (0.70, 0.55), (0.55, 0.65)]))
    cards = _cards(transport)
    assert [c["mutation"] for c in cards] == ["create"]
    assert cards[0]["level"] == "silent"
    assert cards[0]["event_id"] == "car1"

    # Further movement and review updates do not create a second card.
    await engine.handle_object_payload(_object("car1", [PARKED, (0.3, 0.8)]))
    await engine.handle_event(_event("car1"))
    assert [c["mutation"] for c in _cards(transport)].count("create") == 1


@pytest.mark.asyncio
async def test_a_moving_car_and_an_unknown_track_are_not_held(sidecar_db_path: Path) -> None:
    transport = LogTransport()
    engine = _engine(sidecar_db_path, transport)
    await engine.handle_object_payload(
        _object("car1", [(0.05, 0.9), (0.4, 0.7)], type_="new")
    )
    await engine.handle_event(_event("car1"))
    # Nothing on the object stream for car2: no way to release it later.
    await engine.handle_event(_event("car2"))
    assert [c["event_id"] for c in _cards(transport)] == ["car1", "car2"]


@pytest.mark.asyncio
async def test_the_hold_is_vehicles_only_and_can_be_turned_off(sidecar_db_path: Path) -> None:
    transport = LogTransport()
    engine = _engine(sidecar_db_path, transport)
    await engine.handle_object_payload(
        _object("p1", [PARKED], type_="new", stationary=True, label="person")
    )
    await engine.handle_event(_event("p1", label="person"))
    assert len(transport.sent) == 1  # a person standing still is delivered as before

    engine.push_config = PushSection(
        delivery_enabled=True, delivery_vehicle_hold_stationary=False,
    )
    await engine.handle_object_payload(_object("car1", [PARKED], type_="new", stationary=True))
    await engine.handle_event(_event("car1"))
    assert [c["event_id"] for c in _cards(transport)] == ["p1", "car1"]


def test_presence_copy() -> None:
    from marcellus.push import wording

    def end(d: float | None) -> str:
        return wording.ending_body(
            wording.Scene("vehicle", ("car",)), lambda z: None, duration_s=d, departed=False,
        )

    assert end(None) == "Brief visit"
    assert end(3.0) == "Brief visit"
    assert end(40.0) == "Tracked for 40 s"
    assert end(362.0) == "Tracked for 6 min"
    assert end(3700.0) == "Tracked for 1 hr 1 min"


async def _arrive_and_end(
    db_path: Path, last: list[tuple[float, float]], *, stationary: bool,
    zones: tuple[str, ...] = ("parking_area",),
) -> str:
    transport = LogTransport()
    engine = _engine(db_path, transport)
    arrival = [(0.05, 0.9), (0.4, 0.7), PARKED]
    await engine.handle_object_payload(_object("car1", arrival, type_="new"))
    conn = db.open_sidecar(db_path)
    try:
        await handle_delivery_event(
            _event("car1"), conn=conn, devices=[_device()], transport=transport,
            config=engine.push_config, engine=engine, now=T0,
        )
        await engine.handle_object_payload(
            _object("car1", [*arrival, *last], stationary=stationary, zones=zones)
        )
        await handle_delivery_resolve(
            CAM, "car1", conn=conn, devices=[_device()], transport=transport,
            config=engine.push_config, engine=engine, now=T0 + 300.0, label="car",
        )
    finally:
        conn.close()
    resolve = _cards(transport)[-1]
    assert resolve["mutation"] == "resolve"
    return str(resolve["aps"]["alert"]["body"])


@pytest.mark.asyncio
async def test_a_car_lost_where_it_parked_did_not_leave(sidecar_db_path: Path) -> None:
    body = await _arrive_and_end(sidecar_db_path, [], stationary=True)
    assert body.startswith("Tracked for 5 min")
    assert "left" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("last", "stationary", "zones"),
    [
        ([(0.3, 0.8), (0.02, 0.9)], False, ("parking_area",)),  # at the frame edge
        ([(0.6, 0.4)], True, ()),  # outside every zone it had been in
        ([(0.4, 0.75)], False, ("parking_area",)),  # still moving when lost
    ],
)
async def test_a_car_that_drove_off_left(
    sidecar_db_path: Path, last: list[tuple[float, float]], stationary: bool,
    zones: tuple[str, ...],
) -> None:
    body = await _arrive_and_end(sidecar_db_path, last, stationary=stationary, zones=zones)
    # Not a guessed direction (2026-12-13); the title already names the
    # Parking Area, so no "from" (2026-12-15).
    assert body.startswith("Left after 5 min")


def test_scenario_steps_can_carry_positions() -> None:
    from marcellus.push import replay

    scenario = replay.load_scenario(
        replay.resolve_scenario_path("card-parked-car-drives-off")
    )
    first = replay.build_messages(scenario, run_id="t")[0]["payload"]["after"]
    assert json.dumps(first["path_data"]) == "[[[0.72, 0.51], 0.0]]"
    assert first["stationary"] is False
