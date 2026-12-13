"""encounters/geometry.py: pure verdict logic on synthetic replay results."""

from __future__ import annotations

from marcellus.encounters import geometry
from marcellus.encounters.geometry import GeoMember
from marcellus.push.site_replay import Placed, ReplayResult, ReplayTrack


def _gate(*_: object) -> float:
    return 5.0


def _line(x0: float, x1: float, t0: float, t1: float, y: float = 0.0) -> list[Placed]:
    n = int(t1 - t0)
    return [
        (t0 + i, x0 + (x1 - x0) * i / n, y, 0.0, 20.0) for i in range(n + 1)
    ]


def _track(
    cam: str, tid: str, pts: list[Placed], obj: str | None, label: str = "person",
) -> ReplayTrack:
    return ReplayTrack(camera=cam, track_id=tid, label=label, object_id=obj, points=pts)


def _replay(*tracks: ReplayTrack) -> ReplayResult:
    return ReplayResult(after=0.0, before=1000.0, objects=[], tracks=list(tracks))


def _m(atom: str, eid: str, start: float, enc: str = "E1", reason: str = "adjacent",
       label: str = "person", cam: str = "cam_a") -> GeoMember:
    return GeoMember(atom_id=atom, encounter_id=enc, camera=cam, start=start, end=start + 10,
                     event_ids=(eid,), label=label, link_reason=reason)


def test_agree_shares_object_and_first_evidence() -> None:
    b = _track("cam_a", "eb", _line(0, 10, 90, 110), "o1")
    a = _track("cam_b", "ea", _line(0, 10, 100, 110), "o1")
    v = geometry.judge(_m("A", "ea", 100), [_m("B", "eb", 90)], [], _replay(a, b), gate=_gate)
    assert v.verdict == "agree"
    assert v.detail["object_ids"] == ["o1"]
    assert v.detail["cameras"] == ["cam_a", "cam_b"]
    # Needs JOIN_S (1 s) inside the gate together: known 1 s after A's start.
    assert v.detail["first_evidence_s"] == 1.0
    assert geometry.phrase(v.verdict, v.detail) == "geometry: agrees (object o1)"


def test_contradict_concurrent_two_places_at_once() -> None:
    b = _track("cam_a", "eb", _line(0, 4, 95, 115), "o1")
    a = _track("cam_b", "ea", _line(30, 34, 100, 110), "o2")
    v = geometry.judge(_m("A", "ea", 100), [_m("B", "eb", 95)], [], _replay(a, b), gate=_gate)
    assert v.verdict == "contradict_concurrent"
    assert v.detail["min_separation_ft"] > 25
    assert v.detail["overlap_s"] >= 10
    assert v.detail["first_evidence_s"] == 1.0
    assert "two places at once" in geometry.phrase(v.verdict, v.detail)


def test_concurrent_but_inside_gate_is_plausible_not_fused() -> None:
    b = _track("cam_a", "eb", _line(0, 4, 95, 115), "o1")
    a = _track("cam_b", "ea", _line(1, 5, 100, 110), "o2")
    v = geometry.judge(_m("A", "ea", 100), [_m("B", "eb", 95)], [], _replay(a, b), gate=_gate)
    assert v.verdict == "plausible"


def test_contradict_speed_person_vs_animal_and_vehicle() -> None:
    b = _track("cam_a", "eb", _line(0, 0, 90, 100), "o1")
    # 40 ft in 2 s = 20 ft/s: too fast for a person, fine for an animal.
    a = _track("cam_b", "ea", _line(40, 40, 102, 110), "o2")
    person = geometry.judge(_m("A", "ea", 102), [_m("B", "eb", 90)], [], _replay(a, b), gate=_gate)
    assert person.verdict == "contradict_speed"
    assert person.detail["implied_speed_ft_s"] == 20.0
    assert person.detail["first_evidence_s"] == 0.0
    assert "too far to walk (20 ft/s)" in geometry.phrase(person.verdict, person.detail)
    animal = geometry.judge(
        _m("A", "ea", 102, label="dog"), [_m("B", "eb", 90, label="dog")], [],
        _replay(a, b), gate=_gate,
    )
    assert animal.verdict == "plausible"
    fast = _track("cam_b", "ea", _line(60, 60, 102, 110), "o2")  # 30 ft/s
    assert geometry.judge(
        _m("A", "ea", 102, label="raccoon"), [_m("B", "eb", 90)], [], _replay(fast, b),
        gate=_gate,
    ).verdict == "contradict_speed"
    car = geometry.judge(
        _m("A", "ea", 102, label="car"), [_m("B", "eb", 90, label="car")], [],
        _replay(a, b), gate=_gate,
    )
    assert car.verdict == "no_data"


def test_plausible_walkable_handoff() -> None:
    b = _track("cam_a", "eb", _line(0, 0, 90, 100), "o1")
    a = _track("cam_b", "ea", _line(12, 12, 105, 110), "o2")  # 12 ft in 5 s
    v = geometry.judge(_m("A", "ea", 105), [_m("B", "eb", 90)], [], _replay(a, b), gate=_gate)
    assert v.verdict == "plausible"
    assert v.detail["implied_speed_ft_s"] == 2.4


def test_best_pair_wins_over_a_contradicting_one() -> None:
    far = _track("cam_a", "eb", _line(0, 0, 95, 115), "o1")
    near = _track("cam_c", "ec", _line(24, 24, 90, 99), "o3")
    a = _track("cam_b", "ea", _line(30, 30, 100, 110), "o2")
    v = geometry.judge(
        _m("A", "ea", 100), [_m("B", "eb", 95), _m("C", "ec", 90)], [], _replay(a, far, near),
        gate=_gate,
    )
    assert v.verdict == "plausible"  # hand-off from C is walkable


def test_no_data_cases() -> None:
    a = _track("cam_b", "ea", _line(0, 4, 100, 110), "o2")
    # Earlier member has no placed track.
    v = geometry.judge(_m("A", "ea", 100), [_m("B", "eb", 90)], [], _replay(a), gate=_gate)
    assert v.verdict == "no_data" and v.detail["first_evidence_s"] is None
    # A has no placed track.
    b = _track("cam_a", "eb", _line(0, 4, 90, 110), "o1")
    v = geometry.judge(_m("A", "ea", 100), [_m("B", "eb", 90)], [], _replay(b), gate=_gate)
    assert v.verdict == "no_data"
    # Non-founder with no earlier members at all.
    v = geometry.judge(_m("A", "ea", 100), [], [], _replay(a, b), gate=_gate)
    assert v.verdict == "no_data" and v.detail["note"] == "no earlier member to compare"


def test_founder_missed_link_and_none() -> None:
    other = _track("cam_a", "eo", _line(0, 10, 90, 110), "o1")
    a = _track("cam_b", "ea", _line(0, 10, 100, 110), "o1")
    founder = _m("A", "ea", 100, enc="E2", reason="new")
    v = geometry.judge(founder, [], [_m("O", "eo", 90, enc="E1")], _replay(a, other), gate=_gate)
    assert v.verdict == "missed_link"
    assert v.detail["other_encounter_ids"] == ["E1"]
    assert v.detail["object_ids"] == ["o1"]
    assert v.detail["first_evidence_s"] == 1.0
    assert "probably the same as encounter E1" in geometry.phrase(v.verdict, v.detail)
    apart = _track("cam_a", "eo", _line(0, 10, 90, 110), "o9")
    v = geometry.judge(founder, [], [_m("O", "eo", 90, enc="E1")], _replay(a, apart), gate=_gate)
    assert v.verdict == "none"
    assert geometry.judge(founder, [], [], _replay(a), gate=_gate).verdict == "none"


def test_default_gate_is_the_fusion_gate() -> None:
    from marcellus.push import fusion

    # Uncalibrated / unknown cameras: the flat-model gate applies.
    g = geometry.default_gate("zz1", 20.0, "zz2", 40.0)
    assert g > 0
    assert g == fusion.merge_threshold_ft(
        fusion.TrackPos("zz1", "", None, 0, 0, 20.0, False, 0.0, placed_by="site_pack"),
        fusion.TrackPos("zz2", "", None, 0, 0, 40.0, False, 0.0, placed_by="site_pack"),
    )
