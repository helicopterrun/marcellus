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
    assert pack.nearest_place(14.5, 5.0, "parking").id == "bay-2"  # type: ignore[union-attr]
    assert pack.nearest_place(14.5, 5.0, "door") is None
    assert pack.nearest_place(10.0, 12.0, "parking") is None  # outside both radii
    assert pack.nearest_place(10.4, 5.4, "door").id == "door-1"  # type: ignore[union-attr]
    # bay-1 (4 ft reach) and bay-2 (6 ft reach) both cover x=14: nearest first.
    assert [p.id for p in pack.places_near(14.0, 5.0, "parking")] == ["bay-1", "bay-2"]
    assert [p.id for p in pack.places_near(15.0, 5.0, "parking")] == ["bay-2"]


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
