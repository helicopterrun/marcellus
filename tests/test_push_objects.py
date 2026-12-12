"""ObjectTracker: stable fused objects from stepwise track positions."""

from __future__ import annotations

import pytest

from marcellus.push.fusion import TrackPos
from marcellus.push.objects import HOLD_S, ObjectTracker


def tp(camera: str, tid: str, x: float, y: float, label: str | None = "person",
       fwd: float = 20.0) -> TrackPos:
    return TrackPos(
        camera=camera, track_id=tid, label=label, x=x, y=y, forward_ft=fwd,
        stationary=False, age_s=0.0, placed_by="site_pack", z_ft=0.0, site_ft=(x, y),
    )


def run(tr: ObjectTracker, t0: float, t1: float, make, step: float = 0.5) -> list:
    ended = []
    t = t0
    while t <= t1 + 1e-9:
        ended += tr.update(t, make(t))
        t += step
    return ended


def test_two_cameras_join_after_one_second() -> None:
    tr = ObjectTracker()
    both = lambda t: [tp("cam_a", "1", 10, 10), tp("cam_b", "2", 11, 10)]  # noqa: E731
    run(tr, 0.0, 0.5, both)
    assert len(tr.objects) == 2  # not yet: under 1 s together
    run(tr, 1.0, 1.0, both)
    (obj,) = tr.objects
    assert obj.id == "o1"
    assert {m.camera for m in obj.members.values()} == {"cam_a", "cam_b"}
    assert obj.site_ft is not None and 10.0 <= obj.site_ft[0] <= 11.0


def test_no_join_when_together_under_one_second() -> None:
    tr = ObjectTracker()
    near = lambda t: [tp("cam_a", "1", 10, 10), tp("cam_b", "2", 11, 10)]  # noqa: E731
    far = lambda t: [tp("cam_a", "1", 10, 10), tp("cam_b", "2", 40, 10)]  # noqa: E731
    run(tr, 0.0, 0.5, near)
    run(tr, 1.0, 1.0, far)
    run(tr, 1.5, 2.0, near)  # 0.5 s together: the apart step restarted the clock
    assert len(tr.objects) == 2
    run(tr, 2.5, 2.5, far)
    run(tr, 3.0, 3.5, near)
    assert len(tr.objects) == 2
    run(tr, 4.0, 4.0, near)  # a full second together
    assert len(tr.objects) == 1


def test_same_camera_never_merges() -> None:
    tr = ObjectTracker()
    run(tr, 0.0, 5.0, lambda t: [tp("cam_a", "1", 10, 10), tp("cam_a", "2", 10.5, 10)])
    assert len(tr.objects) == 2


def test_label_mismatch_and_unknown_never_merge() -> None:
    tr = ObjectTracker()
    run(tr, 0.0, 5.0, lambda t: [
        tp("cam_a", "1", 10, 10, "person"), tp("cam_b", "2", 10, 10, "dog"),
    ])
    assert len(tr.objects) == 2
    tr = ObjectTracker()
    run(tr, 0.0, 5.0, lambda t: [tp("cam_a", "1", 10, 10, None), tp("cam_b", "2", 10, 10, None)])
    assert len(tr.objects) == 2


def test_hold_then_end_and_ids_stay_monotonic() -> None:
    tr = ObjectTracker()
    run(tr, 0.0, 1.0, lambda t: [tp("cam_a", "1", 10, 10)])
    assert tr.update(1.0 + HOLD_S - 0.5, []) == [] and len(tr.objects) == 1
    ended = tr.update(1.0 + HOLD_S, [])
    assert [o.id for o in ended] == ["o1"] and tr.objects == []
    tr.update(10.0, [tp("cam_a", "9", 10, 10)])
    assert [o.id for o in tr.objects] == ["o2"]


def test_continuity_through_brief_gap_keeps_id() -> None:
    tr = ObjectTracker()
    run(tr, 0.0, 1.0, lambda t: [tp("cam_a", "1", 10, 10)])
    assert tr.update(2.0, []) == [] and tr.update(3.5, []) == []
    tr.update(4.0, [tp("cam_a", "1", 12, 10)])
    (obj,) = tr.objects
    assert obj.id == "o1" and obj.site_ft == pytest.approx((12, 10))


def test_member_survives_a_gap_while_the_other_camera_carries_the_object() -> None:
    tr = ObjectTracker()
    both = lambda t: [tp("cam_a", "1", 10, 10), tp("cam_b", "2", 10.5, 10)]  # noqa: E731
    run(tr, 0.0, 2.0, both)
    run(tr, 2.5, 4.0, lambda t: [tp("cam_b", "2", 10.5, 10)])
    run(tr, 4.5, 5.0, both)
    (obj,) = tr.objects
    assert obj.id == "o1" and len(obj.members) == 2


def test_jump_splits_member_when_others_disagree() -> None:
    tr = ObjectTracker()
    both = lambda t: [tp("cam_a", "1", 10, 10), tp("cam_b", "2", 10.5, 10)]  # noqa: E731
    run(tr, 0.0, 2.0, both)
    assert len(tr.objects) == 1
    tr.update(2.5, [tp("cam_a", "1", 10, 10), tp("cam_b", "2", 30, 10)])
    objs = tr.objects
    assert [o.id for o in objs] == ["o1", "o3"]
    assert {k for k in objs[0].members} == {("cam_a", "1")}
    assert {k for k in objs[1].members} == {("cam_b", "2")}
    # A lone track that moves far is not a "jump": there is nobody to disagree.
    tr2 = ObjectTracker()
    tr2.update(0.0, [tp("cam_a", "1", 0, 0)])
    tr2.update(0.5, [tp("cam_a", "1", 40, 0)])
    assert [o.id for o in tr2.objects] == ["o1"]


def test_flush_and_history_are_bounded() -> None:
    tr = ObjectTracker()
    run(tr, 0.0, 3.0, lambda t: [tp("cam_a", "1", t, 0)])
    (obj,) = tr.flush()
    assert obj.history[0][0] == 0.0 and obj.history[-1][0] == 3.0 and len(obj.history) == 7
    assert tr.objects == []
