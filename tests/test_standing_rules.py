"""Standing vehicles: the pure reducer, replayed against synthetic event
streams shaped like the real ones (a still object's once-a-minute heartbeat,
overlapping long events, clean and unclean Frigate stops, restarts).

Time is the event's own `t`; nothing sleeps. Camera names and coordinates are
made up.
"""

from __future__ import annotations

from typing import Any

from marcellus.config import StandingSection
from marcellus.standing.rules import (
    Box,
    Env,
    FeedHealth,
    FrigateUpdate,
    Item,
    Location,
    OpenSnapshot,
    PlaceSnap,
    SnapshotEvent,
    Source,
    State,
    Tick,
    Transition,
    Upsert,
    reduce,
)

H = 3600.0
PARKED = Box(0.40, 0.50, 0.60, 0.70)  # foot (0.5, 0.7)
ELSEWHERE = Box(0.10, 0.20, 0.20, 0.30)
LISTED = SnapshotEvent("e1", "cam-a", "car", PARKED, start_time=0.0)


def _box_at(cx: float, cy: float = 0.6) -> Box:
    return Box(cx - 0.1, cy - 0.1, cx + 0.1, cy + 0.1)


def locator(places: dict[str, tuple[float, float, float]] | None = None) -> Any:
    """Ground = 100 ft per frame fraction; cam-b is shifted by (2, -1) ft.
    `places`: id -> (x, y, radius) snapping points, heading 90, 15 x 6 ft."""
    shift = {"cam-a": (0.0, 0.0), "cam-b": (2.0, -1.0)}

    def locate(camera: str, xn: float, yn: float) -> Location | None:
        if camera == "cam-none":
            return None
        dx, dy = shift.get(camera, (0.0, 0.0))
        x, y = xn * 100 + dx, yn * 100 + dy
        for pid, (px, py, pr) in (places or {}).items():
            if (x - px) ** 2 + (y - py) ** 2 <= pr**2:
                return Location(px, py, 0.0, 3.0, pid, 90.0, 15.0, 6.0)
        return Location(x, y, 0.0, 3.0)

    return locate


def snapper(places: dict[str, tuple[float, float, float]]) -> Any:
    """Match a known site point to a place (the fake footprint is a disc)."""

    def snap(x: float, y: float) -> Location | None:
        for pid, (px, py, pr) in places.items():
            if (x - px) ** 2 + (y - py) ** 2 <= pr**2:
                return Location(px, py, 0.0, 0.0, pid, 90.0, 15.0, 6.0)
        return None

    return snap


class Sim:
    def __init__(self, *, places: dict[str, tuple[float, float, float]] | None = None,
                 snap_places: dict[str, tuple[float, float, float]] | None = None) -> None:
        self.state = State()
        self.n = 0
        self.env = Env(StandingSection(), locator(places), self._id,
                       snap=snapper(snap_places) if snap_places else None)
        self.fx: list[Any] = []
        self.t = 0.0

    def _id(self) -> str:
        self.n += 1
        return f"s-{self.n}"

    def send(self, event: Any) -> list[Any]:
        _, fx = reduce(self.state, event, self.env)
        self.fx.extend(fx)
        return fx

    def healthy(self, t: float) -> None:
        self.send(FeedHealth(t, mqtt_up=True, frigate_up=True))

    def upd(
        self, t: float, eid: str, box: Box = PARKED, *, stationary: bool = True,
        camera: str = "cam-a", label: str = "car", ended: bool = False,
    ) -> None:
        self.t = t
        self.send(FrigateUpdate(t, eid, camera, label, stationary, box, ended))

    def tick(self, t: float) -> None:
        self.t = t
        self.send(Tick(t))

    def snap(
        self, t: float, events: list[SnapshotEvent], *, requested: float | None = None,
        truncated: bool = False,
    ) -> None:
        self.t = t
        self.send(OpenSnapshot(
            t, t - 1.0 if requested is None else requested, tuple(events), truncated
        ))

    def run(self, t0: float, t1: float, step: float, eid: str | None = None,
            box: Box = PARKED, hb: float = 60.0, **kw: Any) -> None:
        """Ticks every `step`; a heartbeat for `eid` every `hb` seconds."""
        t = t0
        next_hb = t0
        while t <= t1:
            if eid is not None and t >= next_hb:
                self.upd(t, eid, box, **kw)
                next_hb += hb
            self.tick(t)
            t += step

    @property
    def items(self) -> list[Item]:
        return list(self.state.items.values())

    def transitions(self) -> list[str]:
        return [f"{f.frm}->{f.to}:{f.reason}" for f in self.fx if isinstance(f, Transition)]

    def only(self) -> Item:
        assert len(self.items) == 1, self.items
        return self.items[0]


def parked_sim(*, places: dict[str, tuple[float, float, float]] | None = None,
               eid: str = "e1", until: float = 300.0, drive_in: bool = True) -> Sim:
    """One car that drives across the frame and parks at t=10, still from
    t=15, standing by t~135, run to `until`. The approach stays in the
    source's ring, as it does in life."""
    sim = Sim(places=places)
    sim.healthy(0.0)
    if drive_in:
        for k in range(11):  # t=0..10, moving, ending at the parked spot
            sim.upd(float(k), eid, _box_at(0.05 + 0.045 * k), stationary=False)
        sim.upd(10.0, eid, PARKED, stationary=False)
    else:
        sim.upd(0.0, eid, stationary=False)
    sim.run(15.0, until, 5.0, eid)
    return sim


# ---- becoming standing -------------------------------------------------------


def test_candidate_after_park_min_and_not_before() -> None:
    sim = Sim()
    sim.healthy(0.0)
    sim.upd(0.0, "e1", stationary=False)
    sim.run(10.0, 125.0, 5.0, "e1")
    assert sim.items == []  # still under 120 s of stillness
    sim.run(130.0, 140.0, 5.0, "e1")
    item = sim.only()
    assert item.state == "present" and item.kind == "vehicle" and item.label == "car"
    assert item.since == 10.0  # when it came to rest, not when it was declared
    assert (item.x_ft, item.y_ft) == (50.0, 70.0)  # bottom centre of the box
    assert item.place_id is None and item.heading_deg is None and item.length_ft is None
    assert item.cameras == ["cam-a"] and item.sources == {"e1": "open"}
    assert sim.transitions() == ["new->present:parked"]


def test_moving_or_non_vehicle_never_stands() -> None:
    sim = Sim()
    sim.healthy(0.0)
    sim.run(0.0, 600.0, 5.0, "e1", stationary=False)
    sim.run(0.0, 600.0, 5.0, "e2", label="person")
    sim.run(0.0, 600.0, 5.0, "e3", label="dog")
    assert sim.items == []


def test_unplaceable_source_retries_without_item() -> None:
    sim = Sim()
    sim.healthy(0.0)
    sim.run(0.0, 400.0, 5.0, "e1", camera="cam-none")
    assert sim.items == []


def test_place_snap_takes_position_heading_and_size() -> None:
    sim = parked_sim(places={"bay-1": (51.0, 71.0, 5.0)}, until=200.0)
    item = sim.only()
    assert item.place_id == "bay-1"
    assert (item.x_ft, item.y_ft) == (51.0, 71.0)
    assert (item.heading_deg, item.length_ft, item.width_ft) == (90.0, 15.0, 6.0)


# ---- one 30 h event ----------------------------------------------------------


def test_thirty_hour_event_with_minute_heartbeat_stays_present() -> None:
    sim = parked_sim(until=200.0)
    sim.run(205.0, 30 * H, 30.0, "e1", hb=60.0)
    item = sim.only()
    assert item.state == "present"
    assert item.since == 15.0
    assert sim.transitions() == ["new->present:parked"]
    assert item.last_confirmed >= 30 * H - 60.0
    assert len(sim.state.sources["e1"].ring) <= 5 + 1  # trimmed to the leave window


# ---- merging -----------------------------------------------------------------


def test_two_overlapping_events_one_spot_make_one_item() -> None:
    sim = parked_sim(until=200.0)
    sim.upd(205.0, "e2", PARKED, stationary=False, camera="cam-a")
    sim.run(210.0, 400.0, 5.0, "e2")  # the second event ages in, same spot
    item = sim.only()
    assert item.sources == {"e1": "open", "e2": "open"}
    assert item.since == 15.0
    assert sim.transitions() == ["new->present:parked"]


def test_two_cameras_one_car_one_item() -> None:
    sim = Sim()
    sim.healthy(0.0)
    sim.upd(0.0, "a1", stationary=False)
    sim.upd(0.0, "b1", stationary=False, camera="cam-b")
    for t in range(10, 300, 5):
        if t % 60 == 10:
            sim.upd(float(t), "a1")
            sim.upd(float(t), "b1", camera="cam-b")
        sim.tick(float(t))
    item = sim.only()
    assert sorted(item.cameras) == ["cam-a", "cam-b"]
    assert item.sources == {"a1": "open", "b1": "open"}


def test_two_cars_apart_are_two_items() -> None:
    sim = parked_sim(until=200.0)
    sim.upd(205.0, "far", ELSEWHERE, stationary=False)
    sim.run(210.0, 400.0, 5.0, "far", ELSEWHERE)
    assert len(sim.items) == 2


def test_same_place_merges_even_beyond_merge_ft() -> None:
    sim = Sim(places={"bay-1": (50.0, 70.0, 12.0)})
    sim.healthy(0.0)
    sim.upd(0.0, "e1", stationary=False)
    sim.run(10.0, 200.0, 5.0, "e1", PARKED)
    far = Box(0.46, 0.50, 0.66, 0.70)  # foot (0.56, 0.7): 6 ft+ away, same bay
    sim.upd(205.0, "e2", far, stationary=False)
    sim.run(210.0, 400.0, 5.0, "e2", far)
    assert sim.only().sources == {"e1": "open", "e2": "open"}


# ---- the drive-in is not a departure ------------------------------------------


def test_event_ending_without_movement_soon_after_parking_is_held() -> None:
    sim = parked_sim(until=200.0)  # drove across the frame at t=0-10, parked at 10
    sim.upd(210.0, "e1", PARKED, stationary=True, ended=True)
    item = sim.only()
    assert item.state == "unconfirmed" and item.end_reason is None
    assert sim.transitions() == ["new->present:parked", "present->unconfirmed:held"]


# ---- leaving -------------------------------------------------------------------


def _drive_off(sim: Sim, eid: str, t0: float, *, far: bool = True) -> float:
    """Moving updates every 2 s, then the end frame. Returns the end time."""
    t = t0
    cx = 0.5
    for _ in range(10):
        t += 2.0
        cx += 0.06 if far else 0.002
        sim.upd(t, eid, _box_at(cx, 0.6), stationary=False)
        sim.tick(t)
    t += 2.0
    sim.upd(t, eid, _box_at(cx, 0.6), stationary=False, ended=True)
    return t


def test_car_that_drives_off_inside_its_own_event_is_gone_left() -> None:
    sim = parked_sim(until=400.0)
    t_end = _drive_off(sim, "e1", 400.0)
    item = sim.only()
    assert item.state == "gone" and item.end_reason == "left" and item.ended_at == t_end
    assert sim.transitions()[-1] == "present->gone:left"


def test_end_after_a_tiny_move_is_held_not_left() -> None:
    sim = parked_sim(until=400.0)
    _drive_off(sim, "e1", 400.0, far=False)
    item = sim.only()
    assert item.state == "unconfirmed" and item.end_reason is None
    assert sim.transitions()[-1] == "present->unconfirmed:held"


def test_old_movement_outside_the_window_does_not_count() -> None:
    sim = parked_sim(until=300.0)
    # Wandered off and back long ago, then rested: only the final window counts.
    sim.upd(305.0, "e1", _box_at(0.9), stationary=False)
    sim.upd(310.0, "e1", PARKED, stationary=True)
    sim.run(315.0, 900.0, 5.0, "e1")
    sim.upd(901.0, "e1", PARKED, stationary=False, ended=True)
    assert sim.only().state == "unconfirmed"


def test_item_with_two_sources_waits_for_the_last_to_end() -> None:
    sim = parked_sim(until=200.0)
    sim.upd(205.0, "e2", PARKED, stationary=False)
    sim.run(210.0, 400.0, 5.0, "e2")
    _drive_off(sim, "e1", 400.0)
    assert sim.only().state == "present"  # e2 still open
    assert sim.only().sources["e1"] == "closed"
    t = 440.0
    for i in range(6):
        t += 2.0
        sim.upd(t, "e2", _box_at(0.5 + 0.08 * (i + 1)), stationary=False)
    sim.upd(t + 2.0, "e2", _box_at(0.98), stationary=False, ended=True)
    assert sim.only().state == "gone" and sim.only().end_reason == "left"


def test_other_vehicle_starting_inside_the_box_changes_nothing() -> None:
    sim = parked_sim(until=300.0)
    before = [(i.state, dict(i.sources), i.last_confirmed) for i in sim.items]
    # A different car pulls out of the same spot's neighbourhood: moving, then ends.
    inside = Box(0.42, 0.52, 0.58, 0.68)
    sim.upd(301.0, "x1", inside, stationary=False)
    for k in range(1, 8):
        sim.upd(301.0 + k * 2, "x1", _box_at(0.5 + 0.07 * k), stationary=False)
    sim.upd(320.0, "x1", _box_at(1.0 - 0.1), stationary=False, ended=True)
    item = sim.only()
    assert item.state == "present" and "x1" not in item.sources
    assert item.sources == before[0][1]
    assert sim.transitions() == ["new->present:parked"]


# ---- break and re-open ----------------------------------------------------------


def test_break_and_reopen_after_four_hours_rejoins_same_item() -> None:
    sim = parked_sim(until=300.0)
    since = sim.only().since
    sim.upd(305.0, "e1", PARKED, stationary=True, ended=True)  # event breaks, no movement
    assert sim.only().state == "unconfirmed"
    sim.run(310.0, 4 * H, 60.0)
    assert sim.only().state == "unconfirmed"  # not expired: under 12 h
    sim.upd(4 * H + 5, "e9", PARKED, stationary=False)
    sim.run(4 * H + 10, 4 * H + 200, 5.0, "e9")
    item = sim.only()
    assert item.state == "present" and item.since == since
    assert item.sources["e9"] == "open"
    assert sim.transitions() == [
        "new->present:parked", "present->unconfirmed:held", "unconfirmed->present:rejoined",
    ]


def test_unconfirmed_expires_after_twelve_hours() -> None:
    sim = parked_sim(until=300.0)
    sim.upd(305.0, "e1", PARKED, stationary=True, ended=True)
    sim.run(310.0, 12 * H - 60.0, 60.0)
    assert sim.only().state == "unconfirmed"
    sim.run(12 * H, 12 * H + 400.0, 60.0)
    item = sim.only()
    assert item.state == "gone" and item.end_reason == "expired"


# ---- Frigate stops ----------------------------------------------------------------


def test_clean_frigate_stop_holds_then_new_events_merge_back() -> None:
    sim = parked_sim(until=200.0)  # parked 190 s ago: its drive-in is still in the ring
    sim.upd(205.0, "e1", PARKED, stationary=True, ended=True)
    sim.send(FeedHealth(206.0, frigate_up=False))  # Frigate is stopping
    sim.run(210.0, 215.0, 5.0)
    assert sim.only().state == "unconfirmed"  # held, still served, not gone
    sim.send(FeedHealth(230.0, frigate_up=True))
    sim.upd(217.0, "n1", PARKED, stationary=False)  # new event 12 s after the end
    sim.run(230.0, 600.0, 5.0, "n1")
    item = sim.only()
    assert item.state == "present" and item.since == 15.0
    assert item.sources["n1"] == "open" and item.sources["e1"] == "closed"


def test_unclean_stop_since_is_the_sidecars_own_record() -> None:
    sim = parked_sim(until=400.0)
    since = sim.only().since
    sim.upd(405.0, "e1", PARKED, stationary=True, ended=True)
    # Frigate rewrites its old events to 30 s long and re-opens fresh ones:
    # the snapshot's start times are recent and say nothing about `since`.
    sim.snap(420.0, [SnapshotEvent("n1", "cam-a", "car", PARKED, start_time=400.0)])
    assert sim.only().since == since
    assert sim.only().state == "unconfirmed"  # a 20 s old event is not yet standing


# ---- restart ---------------------------------------------------------------------------


def _restarted(items: list[Item]) -> Sim:
    sim = Sim()
    for it in items:
        sim.state.items[it.id] = it
    return sim


def test_restart_reattaches_by_event_id() -> None:
    sim = parked_sim(until=300.0)
    saved = [i for i in sim.items]
    new = _restarted(saved)
    new.healthy(1000.0)
    new.snap(1000.0, [SnapshotEvent("e1", "cam-a", "car", PARKED, start_time=0.0)])
    item = new.only()
    assert item.state == "present" and item.since == 15.0 and item.last_confirmed == 1000.0
    assert new.state.sources["e1"].item_id == item.id


def test_restart_reattaches_by_location_when_ids_changed() -> None:
    sim = parked_sim(until=300.0)
    new = _restarted(list(sim.items))
    new.healthy(1000.0)
    new.snap(1000.0, [SnapshotEvent("z9", "cam-a", "car", PARKED, start_time=500.0)])
    new.snap(1060.0, [SnapshotEvent("z9", "cam-a", "car", PARKED, start_time=500.0)])
    item = new.only()
    assert item.state == "present" and item.sources["z9"] == "open"
    assert item.sources["e1"] == "closed"


def test_restart_young_event_at_the_spot_does_not_attach() -> None:
    sim = parked_sim(until=300.0)
    new = _restarted(list(sim.items))
    new.healthy(1000.0)
    # Something moving through, only seconds old: not evidence of the parked car.
    new.snap(1000.0, [SnapshotEvent("m1", "cam-a", "car", PARKED, start_time=990.0)])
    item = new.only()
    assert "m1" not in item.sources
    assert item.state == "unconfirmed"  # its own source is not open any more


def test_restart_with_no_open_event_is_unconfirmed_never_gone() -> None:
    sim = parked_sim(until=300.0)
    new = _restarted(list(sim.items))
    new.healthy(2000.0)
    new.snap(2000.0, [])
    new.run(2005.0, 2 * H, 60.0)
    assert new.only().state == "unconfirmed"


# ---- silence is not evidence --------------------------------------------------------------


def test_frigate_unreachable_for_five_minutes_changes_nothing() -> None:
    sim = parked_sim(until=300.0)
    sim.send(FeedHealth(301.0, frigate_up=False))
    sim.run(305.0, 600.0, 5.0)  # no heartbeats: Frigate is away
    assert sim.only().state == "present"
    sim.send(FeedHealth(601.0, frigate_up=True))
    sim.run(605.0, 700.0, 5.0, "e1", hb=60.0)  # heartbeats resume inside the grace
    assert sim.only().state == "present"
    assert sim.transitions() == ["new->present:parked"]


def test_no_heartbeat_after_recovery_lapses_after_the_window() -> None:
    sim = parked_sim(until=300.0)
    sim.send(FeedHealth(301.0, mqtt_up=False))
    sim.run(305.0, 600.0, 5.0)
    sim.send(FeedHealth(601.0, mqtt_up=True))
    sim.run(605.0, 740.0, 5.0)
    assert sim.only().state == "present"  # window restarts at recovery
    sim.run(745.0, 760.0, 5.0)
    assert sim.only().state == "unconfirmed"


def test_mqtt_reconnect_poll_confirms_without_a_transition() -> None:
    sim = parked_sim(until=300.0)
    sim.send(FeedHealth(301.0, mqtt_up=False))
    sim.run(305.0, 480.0, 5.0)
    sim.send(FeedHealth(481.0, mqtt_up=True))
    sim.snap(482.0, [SnapshotEvent("e1", "cam-a", "car", PARKED, start_time=0.0)])
    sim.run(485.0, 700.0, 5.0, "e1")
    assert sim.only().state == "present"
    assert sim.transitions() == ["new->present:parked"]


def test_missed_end_frame_is_caught_by_the_poll_as_held() -> None:
    sim = parked_sim(until=300.0)
    sim.snap(250.0, [LISTED])  # an earlier poll has listed it
    sim.send(FeedHealth(301.0, mqtt_up=False))
    sim.send(FeedHealth(481.0, mqtt_up=True))
    sim.snap(482.0, [])  # e1 is no longer open, and we never saw an end frame
    item = sim.only()
    assert item.state == "unconfirmed" and item.sources["e1"] == "closed"


def test_missed_end_after_visible_departure_is_only_held() -> None:
    sim = parked_sim(until=300.0)
    sim.snap(250.0, [LISTED])
    for k in range(1, 6):  # we watched it start to drive away, then lost MQTT
        sim.upd(300.0 + 2 * k, "e1", _box_at(0.5 + 0.08 * k), stationary=False)
    sim.send(FeedHealth(312.0, mqtt_up=False))
    sim.send(FeedHealth(400.0, mqtt_up=True))
    sim.snap(401.0, [])
    # Only an end frame after real movement says "left"; absence just closes.
    assert sim.only().state == "unconfirmed"


def test_poll_does_not_end_a_source_newer_than_the_request() -> None:
    sim = parked_sim(until=300.0)
    sim.snap(250.0, [LISTED])
    sim.upd(301.0, "e1")
    sim.snap(302.0, [], requested=300.5)  # e1 spoke at 301, after the request left
    assert sim.only().sources["e1"] == "open"


# ---- bookkeeping ---------------------------------------------------------------------------------


def test_transition_log_line_has_no_coordinates() -> None:
    sim = parked_sim(places={"bay-1": (51.0, 71.0, 5.0)}, until=200.0)
    line = next(f for f in sim.fx if isinstance(f, Transition)).log_line()
    assert line == "standing: s-1 vehicle new->present reason=parked place=bay-1 sources=1"
    assert "51" not in line and "71" not in line


def test_upserts_are_copies_and_confirmations_are_throttled() -> None:
    sim = parked_sim(until=200.0)
    ups = [f for f in sim.fx if isinstance(f, Upsert)]
    assert ups[0].item.id == sim.only().id
    ups[0].item.sources["x"] = "open"
    assert "x" not in sim.only().sources
    sim.run(205.0, 1000.0, 5.0, "e1", hb=60.0)
    assert len([f for f in sim.fx if isinstance(f, Upsert)]) < 40


def test_reparked_source_detaches_from_its_old_item() -> None:
    sim = parked_sim(until=300.0)
    sim.upd(301.0, "e1", ELSEWHERE, stationary=False)
    sim.run(305.0, 600.0, 5.0, "e1", ELSEWHERE)  # same event, rests 50 ft away
    assert len(sim.items) == 2
    old = sim.items[0]
    assert old.sources["e1"] == "ignored"


def test_expired_sources_and_gone_items_are_forgotten_from_memory() -> None:
    sim = parked_sim(until=400.0)
    _drive_off(sim, "e1", 400.0)
    sim.tick(400.0 + 3 * H)
    assert sim.state.items == {} and sim.state.sources == {}


# ---- poll absence is weak evidence ------------------------------------------------


def test_truncated_poll_ends_nothing() -> None:
    sim = parked_sim(until=200.0)
    sim.snap(250.0, [LISTED])
    sim.snap(310.0, [], truncated=True)  # the answer hit the request limit
    assert sim.state.sources["e1"].status == "open" and sim.only().state == "present"


def test_source_never_listed_by_a_poll_is_not_ended_by_absence() -> None:
    sim = parked_sim(until=200.0)  # known from MQTT only
    sim.snap(250.0, [])
    assert sim.state.sources["e1"].status == "open" and sim.only().state == "present"
    sim.snap(310.0, [LISTED])
    sim.snap(370.0, [])  # now an earlier poll has listed it
    assert sim.state.sources["e1"].status == "closed"


def test_drive_in_then_empty_poll_instead_of_an_end_frame_is_held() -> None:
    sim = parked_sim(until=200.0)
    sim.snap(150.0, [LISTED])
    sim.snap(210.0, [])
    item = sim.only()
    assert item.state == "unconfirmed" and item.end_reason is None


def test_absence_never_yields_left_even_after_movement() -> None:
    sim = parked_sim(until=300.0)
    sim.snap(250.0, [LISTED])
    for k in range(1, 8):
        sim.upd(300.0 + 2 * k, "e1", _box_at(0.5 + 0.06 * k), stationary=False)
    sim.snap(330.0, [])
    assert sim.only().state == "unconfirmed"


def test_source_closed_by_absence_reopens_on_an_mqtt_update() -> None:
    sim = parked_sim(until=200.0)
    sim.snap(150.0, [LISTED])
    sim.snap(210.0, [])
    assert sim.only().state == "unconfirmed"
    sim.upd(215.0, "e1")
    item = sim.only()
    assert item.state == "present" and item.sources == {"e1": "open"}
    assert sim.state.sources["e1"].status == "open"
    sim.upd(300.0, "e1", PARKED, stationary=True, ended=True)  # a real end stays closed
    sim.upd(310.0, "e1")
    assert sim.state.sources["e1"].status == "closed"


# ---- poll-only joins ------------------------------------------------------------------


def _held_then_restarted() -> Sim:
    sim = parked_sim(until=200.0)
    return _restarted([i for i in sim.items])


def test_poll_join_needs_the_same_box_in_two_consecutive_polls() -> None:
    sim = _held_then_restarted()
    sim.healthy(1000.0)
    sim.snap(1000.0, [SnapshotEvent("z", "cam-a", "car", PARKED, start_time=500.0)])
    assert sim.only().sources.get("z") is None
    sim.snap(1060.0, [SnapshotEvent("z", "cam-a", "car", _box_at(0.7), start_time=500.0)])
    assert sim.only().sources.get("z") is None  # it moved between polls
    sim.snap(1120.0, [SnapshotEvent("z", "cam-a", "car", _box_at(0.7), start_time=500.0)])
    assert sim.only().sources.get("z") is None  # and not at the bay anyway
    sim.snap(1180.0, [SnapshotEvent("z", "cam-a", "car", PARKED, start_time=500.0)])
    assert sim.only().sources.get("z") is None
    sim.snap(1240.0, [SnapshotEvent("z", "cam-a", "car", PARKED, start_time=500.0)])
    assert sim.only().sources["z"] == "open" and sim.only().state == "present"


def test_source_attached_by_poll_cannot_make_an_item_left() -> None:
    sim = _held_then_restarted()
    sim.healthy(1000.0)
    for t in (1000.0, 1060.0):
        sim.snap(t, [SnapshotEvent("z", "cam-a", "car", PARKED, start_time=500.0)])
    assert sim.only().sources["z"] == "open"
    for k in range(1, 8):  # another car: it was only seen by polls, now drives away
        sim.upd(1100.0 + 2 * k, "z", _box_at(0.5 + 0.06 * k), stationary=False)
    sim.upd(1120.0, "z", _box_at(0.95), stationary=False, ended=True)
    assert sim.only().state == "unconfirmed" and sim.only().end_reason is None


def test_mqtt_stationary_evidence_restores_the_right_to_leave() -> None:
    sim = _held_then_restarted()
    sim.healthy(1000.0)
    for t in (1000.0, 1060.0):
        sim.snap(t, [SnapshotEvent("z", "cam-a", "car", PARKED, start_time=500.0)])
    sim.run(1065.0, 1200.0, 5.0, "z", PARKED)  # now MQTT confirms it is standing
    for k in range(1, 8):
        sim.upd(1200.0 + 2 * k, "z", _box_at(0.5 + 0.06 * k), stationary=False)
    sim.upd(1220.0, "z", _box_at(0.95), stationary=False, ended=True)
    assert sim.only().state == "gone" and sim.only().end_reason == "left"


# ---- event-id matching, places, expiry, growth -----------------------------------------


def _item(iid: str, sources: dict[str, str], *, place: str | None = None,
          x: float = 50.0, state: str = "unconfirmed") -> Item:
    return Item(iid, "vehicle", "car", state, x, 70.0, 0.0, 3.0, 0.0, 100.0,
                place_id=place, cameras=["cam-a"], sources=sources)


def test_event_id_reattach_matches_only_open_entries() -> None:
    for order in (("old", "new"), ("new", "old")):
        items = {
            "old": _item("old", {"e1": "ignored"}, x=10.0),
            "new": _item("new", {"e1": "open"}, x=50.0),
        }
        sim = Sim()
        for k in order:
            sim.state.items[k] = items[k]
        sim.healthy(1000.0)
        sim.snap(1000.0, [SnapshotEvent("e1", "cam-a", "car", PARKED, start_time=0.0)])
        assert sim.state.sources["e1"].item_id == "new"
        assert sim.state.items["new"].state == "present"
        assert sim.state.items["old"].state == "unconfirmed"
    sim = Sim()
    sim.state.items["x"] = _item("x", {"e1": "closed"})
    sim.healthy(1000.0)
    sim.upd(1000.0, "e1", stationary=False)
    assert sim.state.sources["e1"].item_id is None


def test_neighbouring_places_do_not_merge_even_within_merge_ft() -> None:
    sim = Sim(places={"bay-1": (50.0, 70.0, 2.5), "bay-2": (55.0, 70.0, 2.5)})
    sim.healthy(0.0)
    sim.upd(0.0, "a", stationary=False)
    sim.run(10.0, 200.0, 5.0, "a", PARKED)
    sim.upd(205.0, "b", stationary=False)
    right = Box(0.45, 0.50, 0.65, 0.70)  # foot (0.55, 0.7): bay-2, 5 ft from bay-1
    sim.run(210.0, 400.0, 5.0, "b", right)
    assert sorted(i.place_id or "" for i in sim.items) == ["bay-1", "bay-2"]


def test_expiry_counts_only_healthy_time_across_feed_blips() -> None:
    sim = parked_sim(until=200.0)
    sim.upd(205.0, "e1", PARKED, stationary=True, ended=True)
    assert sim.only().state == "unconfirmed"
    for m in range(4, 40 * 60):  # 40 h in minutes; a 10 s blip every 6 h
        t = m * 60.0
        if t % (6 * H) == 0:
            sim.send(FeedHealth(t, frigate_up=False))
            sim.tick(t)
            sim.send(FeedHealth(t + 10.0, frigate_up=True))
            continue
        sim.tick(t)
    item = [f for f in sim.fx if isinstance(f, Upsert)][-1].item  # pruned from memory since
    assert item.state == "gone" and item.end_reason == "expired"
    assert item.ended_at is not None and 12 * H + 200 < item.ended_at < 12 * H + 400


def test_unconfirmed_time_is_part_of_the_row() -> None:
    sim = parked_sim(until=200.0)
    sim.upd(205.0, "e1", PARKED, stationary=True, ended=True)
    sim.run(210.0, 2000.0, 60.0)
    ups = [f for f in sim.fx if isinstance(f, Upsert)]
    lag = sim.only().unconfirmed_s - ups[-1].item.unconfirmed_s
    assert lag < 125.0  # written at most every two minutes
    assert sim.only().unconfirmed_s > 1500.0
    sim.upd(2010.0, "x", PARKED, stationary=False)
    sim.run(2015.0, 2300.0, 5.0, "x")
    assert sim.only().state == "present" and sim.only().unconfirmed_s == 0.0


def test_ended_source_drops_its_ring_and_silent_open_sources_are_evicted() -> None:
    sim = parked_sim(until=200.0)
    sim.upd(205.0, "e1", PARKED, stationary=True, ended=True)
    assert len(sim.state.sources["e1"].ring) == 0
    sim2 = parked_sim(until=200.0)  # a source whose end frame was never seen
    sim2.run(205.0, 2 * 12 * H + 1000.0, 300.0)
    assert sim2.state.sources["e1"].status == "closed" or "e1" not in sim2.state.sources


def test_unchanged_confirmations_are_written_at_most_every_two_minutes() -> None:
    sim = parked_sim(until=200.0)
    n0 = len([f for f in sim.fx if isinstance(f, Upsert)])
    sim.run(205.0, 1205.0, 5.0, "e1", hb=10.0)
    n = len([f for f in sim.fx if isinstance(f, Upsert)]) - n0
    assert n <= 1000 / 120 + 1
    before = len(sim.fx)
    sim.upd(1210.0, "e1", PARKED, stationary=True, ended=True)  # a transition: at once
    assert any(isinstance(f, Upsert) for f in sim.fx[before:])


# ---- items recorded without a place pick one up --------------------------------------


def test_items_without_a_place_snap_once_on_load_and_log_it() -> None:
    sim = Sim(snap_places={"bay-1": (52.0, 72.0, 5.0)})
    sim.state.items["a"] = _item("a", {}, state="present")  # recorded at (50, 70), no place
    sim.healthy(1000.0)
    sim.tick(1000.0)
    item = sim.state.items["a"]
    assert item.place_id == "bay-1" and (item.x_ft, item.y_ft) == (52.0, 72.0)
    assert (item.heading_deg, item.length_ft, item.width_ft) == (90.0, 15.0, 6.0)
    lines = [f.log_line() for f in sim.fx if isinstance(f, PlaceSnap)]
    assert lines == ["standing: a vehicle place ->bay-1"]
    assert any(isinstance(f, Upsert) and f.item.place_id == "bay-1" for f in sim.fx)
    sim.tick(1005.0)
    assert len([f for f in sim.fx if isinstance(f, PlaceSnap)]) == 1  # once


def test_item_far_from_every_place_stays_unsnapped() -> None:
    sim = Sim(snap_places={"bay-1": (90.0, 10.0, 5.0)})
    sim.state.items["a"] = _item("a", {}, state="present")
    sim.healthy(1000.0)
    sim.tick(1000.0)
    assert sim.state.items["a"].place_id is None


def test_confirmation_resnaps_an_item_when_a_place_appears_later() -> None:
    sim = parked_sim(until=200.0)
    assert sim.only().place_id is None
    sim.env.snap = snapper({"bay-1": (50.0, 70.0, 3.0)})
    sim.upd(260.0, "e1")
    item = sim.only()
    assert item.place_id == "bay-1" and item.length_ft == 15.0


def test_two_items_snapping_to_one_place_merge_keeping_the_older_since() -> None:
    sim = Sim(snap_places={"bay-1": (51.0, 71.0, 6.0)})
    old = _item("old", {"e1": "closed"}, state="unconfirmed", x=48.0)
    old.since = 100.0
    new = _item("new", {"e2": "open"}, state="present", x=53.0)
    new.since = 500.0
    new.cameras = ["cam-b"]
    sim.state.items.update({"old": old, "new": new})
    sim.state.sources["e2"] = Source("e2", "cam-b", "car", 400.0, 400.0, item_id="new")
    sim.healthy(1000.0)
    sim.tick(1000.0)
    live = [i for i in sim.state.items.values() if i.state != "gone"]
    assert [i.id for i in live] == ["old"]
    keep = live[0]
    assert keep.since == 100.0 and keep.place_id == "bay-1" and keep.state == "present"
    assert keep.sources == {"e1": "closed", "e2": "open"}
    assert sorted(keep.cameras) == ["cam-a", "cam-b"]
    assert sim.state.sources["e2"].item_id == "old"
    gone = sim.state.items["new"]
    assert gone.state == "gone" and gone.end_reason == "replaced"
    assert "present->gone:replaced" in sim.transitions()
