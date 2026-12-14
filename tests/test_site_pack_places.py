"""Site pack `places`: parsing, snapping helper, tolerance of bad entries."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from marcellus.push import site_pack
from tests.synth_site_pack import build_pack_dict

GOOD = [
    {"id": "bay-1", "kind": "parking", "x_ft": 10.0, "y_ft": 5.0, "z_ft": 0.5,
     "heading_deg": 90.0, "length_ft": 15.0, "width_ft": 6.0, "radius_ft": 4.0},
    {"id": "bay-2", "kind": "parking", "x_ft": 18.0, "y_ft": 5.0,
     "heading_deg": 0, "length_ft": 15.0, "width_ft": 6.0, "radius_ft": 6.0},
    {"id": "door-1", "kind": "door", "x_ft": 10.5, "y_ft": 5.5, "radius_ft": 3.0},
]


def _pack(places: Any = ..., tmp_path: Path | None = None) -> site_pack.Pack:
    data = build_pack_dict()
    if places is not ...:
        data["places"] = places
    return site_pack.parse(data, path=str(tmp_path or "pack.json"))


def test_absent_places_is_empty_and_pack_still_loads() -> None:
    pack = _pack()
    assert pack.places == ()
    assert pack.nearest_place(0.0, 0.0, "parking") is None


def test_places_parse_with_optional_fields() -> None:
    pack = _pack(GOOD)
    by_id = {p.id: p for p in pack.places}
    assert set(by_id) == {"bay-1", "bay-2", "door-1"}
    assert by_id["bay-1"].z_ft == 0.5 and by_id["bay-1"].length_ft == 15.0
    assert by_id["bay-2"].heading_deg == 0.0 and by_id["bay-2"].z_ft == 0.0
    assert by_id["door-1"].heading_deg is None and by_id["door-1"].width_ft is None


def test_nearest_place_respects_each_places_own_radius_and_kind() -> None:
    pack = _pack(GOOD)
    assert pack.nearest_place(11.0, 5.0, "parking").id == "bay-1"  # type: ignore[union-attr]
    assert pack.nearest_place(14.5, 5.0, "parking").id == "bay-1"  # type: ignore[union-attr]
    assert pack.nearest_place(19.5, 5.0, "parking").id == "bay-2"  # type: ignore[union-attr]
    assert pack.nearest_place(14.5, 5.0, "door") is None
    assert pack.nearest_place(10.0, 20.0, "parking") is None  # beyond both margins
    assert pack.nearest_place(10.4, 5.4, "door").id == "door-1"  # type: ignore[union-attr]
    # x=14 is inside bay-1 and 1 ft from bay-2's edge: footprint distance first.
    assert [p.id for p in pack.places_near(14.0, 5.0, "parking")] == ["bay-1", "bay-2"]
    # x=15 is inside both: the tie goes to the nearer centre (bay-2, 3 ft).
    assert [p.id for p in pack.places_near(15.0, 5.0, "parking")] == ["bay-2", "bay-1"]


def test_malformed_entries_skipped_with_one_warning(caplog: pytest.LogCaptureFixture) -> None:
    bad: list[Any] = [
        "nonsense",
        {"kind": "parking", "x_ft": 1, "y_ft": 1, "radius_ft": 3},  # no id
        {"id": "p", "kind": "parking", "x_ft": "1", "y_ft": 1, "radius_ft": 3},  # string x
        {"id": "q", "kind": "parking", "x_ft": 1, "y_ft": 1, "radius_ft": 0},  # no reach
        {"id": "r", "kind": "parking", "x_ft": 1, "y_ft": 1, "radius_ft": 3, "heading_deg": "n"},
        {"id": "u", "kind": "hydrant", "x_ft": 1, "y_ft": 1, "radius_ft": 3},  # unknown kind
        GOOD[0],
    ]
    with caplog.at_level(logging.DEBUG, logger="marcellus.push.site_pack"):
        pack = _pack(bad)
    assert [p.id for p in pack.places] == ["bay-1"]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "skipped 5 malformed" in warnings[0].getMessage()


def test_places_not_a_list_is_ignored_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="marcellus.push.site_pack"):
        pack = _pack({"bay-1": 1})
    assert pack.places == ()
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_places_survive_file_load_and_module_helper(tmp_path: Path) -> None:
    data = build_pack_dict()
    data["places"] = GOOD
    path = tmp_path / "pack.json"
    path.write_text(json.dumps(data))
    site_pack.configure(True, str(path))
    try:
        assert site_pack.nearest_place(10.0, 5.0, "parking").id == "bay-1"  # type: ignore[union-attr]
        assert site_pack.nearest_place(99.0, 99.0, "parking") is None
    finally:
        site_pack.reset_for_tests()


# ---- footprint, not centre -------------------------------------------------------


def _bay(pid: str, x: float, y: float, heading: float, radius: float = 2.0) -> dict[str, Any]:
    return {"id": pid, "kind": "parking", "x_ft": x, "y_ft": y, "heading_deg": heading,
            "length_ft": 16.0, "width_ft": 7.0, "radius_ft": radius}


def test_length_runs_along_the_heading_and_width_across() -> None:
    # Heading 90 = east: a 16 x 7 footprint is 16 ft long east-west.
    east = _pack([_bay("b", 0.0, 0.0, 90.0)])
    assert east.places[0].footprint_distance(7.0, 0.0) == 0.0  # 7 ft along: inside
    assert east.places[0].footprint_distance(0.0, 7.0) == pytest.approx(3.5)  # across: out
    assert east.nearest_place(7.0, 0.0, "parking") is not None
    assert east.nearest_place(0.0, 7.0, "parking") is None  # 3.5 ft out, margin 2
    # Heading 0 = north: the same numbers swap axes.
    north = _pack([_bay("b", 0.0, 0.0, 0.0)])
    assert north.places[0].footprint_distance(0.0, 7.0) == 0.0
    assert north.places[0].footprint_distance(7.0, 0.0) == pytest.approx(3.5)
    # A diagonal heading: 45 degrees puts "7 ft along" at (4.95, 4.95).
    diag = _pack([_bay("b", 0.0, 0.0, 45.0)])
    assert diag.places[0].footprint_distance(4.95, 4.95) == pytest.approx(0.0)


def test_near_edge_of_a_parked_car_snaps_though_far_from_the_centre() -> None:
    pack = _pack([_bay("b", 0.0, 0.0, 90.0)])
    assert pack.nearest_place(8.0, 0.0, "parking").id == "b"  # type: ignore[union-attr]  # edge
    assert pack.nearest_place(0.0, 4.0, "parking").id == "b"  # type: ignore[union-attr]  # margin
    assert pack.nearest_place(0.0, 5.4, "parking").id == "b"  # type: ignore[union-attr]  # 1.9 out
    assert pack.nearest_place(0.0, 5.6, "parking") is None  # 2.1 out, margin 2
    assert pack.nearest_place(10.0, 0.0, "parking").id == "b"  # type: ignore[union-attr]  # 2 out
    assert pack.nearest_place(10.1, 0.0, "parking") is None


def test_point_between_adjacent_places_goes_to_the_nearer_footprint() -> None:
    pack = _pack([_bay("left", 0.0, 0.0, 0.0), _bay("right", 11.0, 0.0, 0.0)])
    assert pack.nearest_place(3.0, 0.0, "parking").id == "left"  # type: ignore[union-attr]
    assert pack.nearest_place(8.0, 0.0, "parking").id == "right"  # type: ignore[union-attr]
    # 5.5 is 2 ft from each footprint edge: a tie, broken by the nearer centre.
    assert pack.nearest_place(5.4, 0.0, "parking").id == "left"  # type: ignore[union-attr]
    assert pack.nearest_place(5.6, 0.0, "parking").id == "right"  # type: ignore[union-attr]


def test_door_without_size_is_a_point_with_a_margin() -> None:
    pack = _pack([{"id": "d", "kind": "door", "x_ft": 0, "y_ft": 0, "radius_ft": 3.0}])
    assert pack.nearest_place(2.9, 0.0, "door") is not None
    assert pack.nearest_place(3.1, 0.0, "door") is None
