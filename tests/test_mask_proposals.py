"""Motion-mask proposals (analysis/mask_proposals.py) and /tuning/masks.
docs/motion-visibility-spec.md §7."""

from __future__ import annotations

import json
import random
import sqlite3
from array import array
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from marcellus import db
from marcellus.analysis import mask_proposals as mp
from marcellus.config import ChangeSection, FrigateSection, ScrubSection, Settings, SidecarSection
from marcellus.scrub import change_pass
from marcellus.server import create_app
from tests.test_scrub import FULL_EVENT_SCHEMA, RECORDINGS_SCHEMA

GW, GH = 8, 6
T0 = 1_796_140_800.0


def _cells(*rc: tuple[int, int], gw: int = GW) -> set[int]:
    return {r * gw + c for r, c in rc}


def _covered(polys: list[list[tuple[float, float]]], gw: int, gh: int) -> set[int]:
    out: set[int] = set()
    for p in polys:
        out |= mp.raster_polygon(p, gw, gh)
    return out


# ---- outlines -----------------------------------------------------------------


def test_rectangle_outline_is_four_corners() -> None:
    polys = mp.outline(_cells((1, 1), (1, 2), (2, 1), (2, 2)), GW, GH)
    assert polys == [[(1 / 8, 1 / 6), (3 / 8, 1 / 6), (3 / 8, 3 / 6), (1 / 8, 3 / 6)]]


def test_l_shape_is_one_polygon_covering_exactly_its_cells() -> None:
    comp = _cells((0, 0), (1, 0), (2, 0), (2, 1), (2, 2))
    polys = mp.outline(comp, GW, GH)
    assert len(polys) == 1 and len(polys[0]) == 6
    assert _covered(polys, GW, GH) == comp


def test_a_hole_is_never_swept_over() -> None:
    ring = {r * GW + c for r in range(1, 4) for c in range(1, 4)} - _cells((2, 2))
    polys = mp.outline(ring, GW, GH)
    assert len(polys) > 1  # fell back to rectangles
    assert _covered(polys, GW, GH) == ring


def test_random_components_round_trip_exactly() -> None:
    rng = random.Random(7)
    gw, gh = 12, 9
    for _ in range(200):
        cells = {i for i in range(gw * gh) if rng.random() < 0.45}
        for comp in mp.components(cells, gw):
            assert _covered(mp.outline(comp, gw, gh), gw, gh) == comp


def test_components_are_four_connected() -> None:
    comps = mp.components(_cells((0, 0), (0, 1), (1, 2), (3, 3), (4, 3)), GW)
    assert sorted(len(c) for c in comps) == [1, 2, 2]


def test_frigate_coords_format() -> None:
    assert mp.frigate_coords([(0.0, 0.5), (0.125, 1 / 3)]) == "0,0.5,0.125,0.333"


# ---- config and guard -----------------------------------------------------------

CONFIG = {
    "objects": {"track": ["person", "car", "bird"], "filters": {"car": {"threshold": 0.8}}},
    "cameras": {
        "cam": {
            "zones": {
                "door": {"coordinates": "0,0,0.25,0,0.25,0.34,0,0.34"},
                "everything": {"coordinates": "0,0,1,0,1,1,0,1"},
            },
            "motion": {
                "mask": {
                    "old": {"coordinates": "0.5,0.5,0.75,0.5,0.75,0.84,0.5,0.84", "enabled": True},
                    "off": {"coordinates": "0,0.5,0.1,0.5,0.1,0.6", "enabled": False},
                }
            },
        },
        "critters": {
            "objects": {"track": ["bird", "squirrel"]},
            "motion": {"mask": ["0,0,0.1,0,0.1,0.1"]},
        },
        "dark": {"detect": {"enabled": False}},
    },
}


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    import yaml

    p = tmp_path / "config.yml"
    p.write_text(yaml.safe_dump(CONFIG))
    return p


def test_camera_config(config_path: Path) -> None:
    cfg = mp.camera_config(config_path, "cam")
    assert cfg is not None and cfg.detect_enabled
    assert cfg.explicit_track == ()  # the global list is not the camera's own
    assert cfg.thresholds["car"] == 0.8
    assert [name for name, _ in cfg.zones] == ["door"]  # full-frame zone dropped
    assert list(cfg.masks) == ["old"]  # disabled mask skipped
    critters = mp.camera_config(config_path, "critters")
    assert critters is not None and critters.explicit_track == ("bird", "squirrel")
    assert list(critters.masks) == ["mask_0"]
    dark = mp.camera_config(config_path, "dark")
    assert dark is not None and not dark.detect_enabled
    assert mp.camera_config(config_path, "nope") is None


def _fp(label: str, score: float, *rc: tuple[int, int]) -> mp.Footprint:
    return mp.Footprint(label, score, frozenset(_cells(*rc)))


def test_guard_rules(config_path: Path) -> None:
    cfg = mp.camera_config(config_path, "cam")
    assert cfg is not None
    fps = [
        _fp("person", 0.5, (3, 6)),  # once, weak: not enough
        _fp("person", 0.5, (4, 6)),
        _fp("person", 0.5, (4, 6)),  # twice: guarded
        _fp("car", 0.9, (5, 7)),  # once but above the camera's car threshold
        _fp("car", 0.75, (5, 0)),  # once, below 0.8
        _fp("bird", 0.99, (3, 3)), _fp("bird", 0.99, (3, 3)),  # not this camera's label
    ]
    guarded, reasons = mp.guard(fps, cfg, GW, GH, min_events=2, dilate=0)
    assert 4 * GW + 6 in guarded and 5 * GW + 7 in guarded
    assert 3 * GW + 6 not in guarded and 5 * GW + 0 not in guarded and 3 * GW + 3 not in guarded
    # The door zone covers the top-left 2x2 cells.
    assert _cells((0, 0), (0, 1), (1, 0), (1, 1)) <= guarded
    assert reasons == {"objects": 2, "zones": 4}
    critters = mp.camera_config(config_path, "critters")
    assert critters is not None
    g2, _ = mp.guard(fps, critters, GW, GH, min_events=2, dilate=0)
    assert 3 * GW + 3 in g2  # birds are this camera's own label
    grown, _ = mp.guard([_fp("person", 0.99, (3, 3))], critters, GW, GH, min_events=2, dilate=1)
    assert grown == {r * GW + c for r in (2, 3, 4) for c in (2, 3, 4)}


# ---- end to end -------------------------------------------------------------------


def _settings(tmp_path: Path, config_path: Path, *, enabled: bool = True) -> Settings:
    return Settings(
        frigate=FrigateSection(
            base_url="http://frigate.test:5000", config_path=config_path,
            db_path=tmp_path / "frigate.db",
        ),
        sidecar=SidecarSection(
            db_path=tmp_path / "sidecar.db", bind_port=5001, require_frigate_auth=False
        ),
        scrub=ScrubSection(enabled=False, cache_dir=tmp_path / "scrub"),
        change=ChangeSection(enabled=enabled),
    )


def _seed(tmp_path: Path, settings: Settings) -> None:
    """cam: a noisy 3x4 block at rows 2-4, cols 4-7 (cell (4, 6) is a person's
    position twice, so it and its neighbours are guarded); noise also under the
    existing mask and inside the door zone."""
    conn = sqlite3.connect(settings.frigate.db_path)
    conn.executescript(RECORDINGS_SCHEMA + FULL_EVENT_SCHEMA)
    conn.execute(
        "INSERT INTO recordings (id, camera, path, start_time, end_time, duration, "
        "segment_size) VALUES ('s', 'cam', '/x', ?, ?, 10, 1)",
        (T0, T0 + 10),
    )
    for i in range(2):
        conn.execute(
            "INSERT INTO event (id, camera, label, start_time, end_time, data) "
            "VALUES (?, 'cam', 'person', ?, ?, ?)",
            (f"e{i}", T0 - 100 - i, T0 - 90, json.dumps({
                "box": [0.75, 0.6, 0.01, 0.01], "top_score": 0.5, "path_data": [],
            })),
        )
    conn.commit()
    conn.close()
    n = 48 * 27
    counts = array("H", [0] * (3 * n))
    noisy = [r * 48 + c for r in range(6, 15) for c in range(24, 48)]  # right-hand block
    noisy += [r * 48 + c for r in range(0, 4) for c in range(0, 6)]  # inside the door zone
    for i in noisy:
        for lv in range(3):
            counts[lv * n + i] = 900
    sc = db.open_sidecar(settings.sidecar.db_path)
    sc.execute(
        "INSERT INTO change_rollup VALUES ('cam', ?, 1.0, 'day', 48, 27, 3, 3000, 0, 0, ?)",
        (T0 - T0 % 3600, change_pass._le(counts)),
    )
    sc.commit()
    sc.close()


def test_propose_end_to_end(tmp_path: Path, config_path: Path) -> None:
    settings = _settings(tmp_path, config_path)
    _seed(tmp_path, settings)
    sc = db.open_sidecar(settings.sidecar.db_path)
    fr = db.open_frigate_ro(settings.frigate.db_path)
    try:
        r = mp.propose(settings, sc, fr, "cam", now=T0)
    finally:
        sc.close()
        fr.close()
    assert r.status == "ok" and (r.grid_w, r.grid_h) == (48, 27)
    cand = set().union(*(p.cells for p in r.proposals)) if r.proposals else set()
    assert cand, "the noisy block should be proposed"
    assert not cand & r.guarded
    assert not cand & r.masked  # the existing mask's cells are skipped
    assert all(i % 48 >= 24 for i in cand)  # nothing from inside the door zone
    person = 16 * 48 + 36  # (0.755, 0.605) -> row 16, col 36
    assert person in r.guarded and person not in cand
    for p in r.proposals:
        assert _covered(p.polygons, 48, 27) == p.cells


def test_detect_disabled_and_missing_history(tmp_path: Path, config_path: Path) -> None:
    settings = _settings(tmp_path, config_path)
    _seed(tmp_path, settings)
    sc = db.open_sidecar(settings.sidecar.db_path)
    fr = db.open_frigate_ro(settings.frigate.db_path)
    try:
        assert mp.propose(settings, sc, fr, "dark", now=T0).status == "no_rollup"
        sc.execute(
            "INSERT INTO change_rollup SELECT 'dark', hour_ts, interval_s, regime, grid_w, "
            "grid_h, levels, frames, global_frames, nobasis_frames, counts FROM change_rollup"
        )
        dark = mp.propose(settings, sc, fr, "dark", now=T0)
        assert dark.status == "detect_disabled" and not dark.proposals and dark.noisy
        assert mp.propose(settings, sc, fr, "nope", now=T0).status == "no_config"
    finally:
        sc.close()
        fr.close()


def test_page(tmp_path: Path, config_path: Path) -> None:
    settings = _settings(tmp_path, config_path)
    _seed(tmp_path, settings)
    client = TestClient(create_app(settings))
    with pytest.MonkeyPatch.context() as m:
        m.setattr("time.time", lambda: T0)
        r = client.get("/tuning/masks", params={"camera": "cam"})
    assert r.status_code == 200, r.text
    assert 'class="mk-card"' in r.text and "marcellus_1" in r.text
    assert "motion:\n      mask:" in r.text
    assert '/tuning/masks' in client.get("/tuning").text


def test_page_when_disabled(tmp_path: Path, config_path: Path) -> None:
    client = TestClient(create_app(_settings(tmp_path, config_path, enabled=False)))
    r = client.get("/tuning/masks")
    assert r.status_code == 200 and "Change grids are off" in r.text
