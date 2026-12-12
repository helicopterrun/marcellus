# ruff: noqa: E501
"""Site pack: placement port, site->map fit, ground/fusion/route hooks.

Everything runs against a made-up yard built by tests/synth_site_pack.py.
"""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from marcellus.config import FrigateSection, PushSection, Settings, SidecarSection, SiteModelSection
from marcellus.push import fusion, ground, policy_settings, site_pack
from marcellus.server import create_app
from tests.synth_site_pack import CAMERAS, write_pack

SCALE_FT = 300.0
ASPECT = 0.75
# Known site -> map transform used to lay the cameras out on the floorplan.
ROT = math.radians(30.0)
SCL = 0.9
TX, TY = 120.0, 80.0
OPTICS = {"hfov": 90.0, "mount_ft": 10.0, "tilt_deg": 12.0}


def _site_to_map_ft(x: float, y: float) -> tuple[float, float]:
    zx, zy = x, -y
    return (
        SCL * (math.cos(ROT) * zx - math.sin(ROT) * zy) + TX,
        SCL * (math.sin(ROT) * zx + math.cos(ROT) * zy) + TY,
    )


def _layout(names: tuple[str, ...] = ("cam_a", "cam_b", "cam_c")) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for n in names:
        mx, my = _site_to_map_ft(CAMERAS[n]["x"], CAMERAS[n]["y"])
        out[n] = {"x": mx / SCALE_FT, "y": my / (SCALE_FT * ASPECT), "azimuth": 10.0}
    return out


def _apply_policy(layout: dict[str, Any] | None = None, optics: dict[str, Any] | None = None) -> None:
    active = dict(policy_settings.get_active())
    active.update({
        "camera_layout": layout if layout is not None else _layout(),
        "camera_optics": optics or {},
        "map_scale_ft": SCALE_FT,
        "floorplan": {"w": 400, "h": 300},  # aspect 0.75
    })
    policy_settings.apply_settings(active)


@pytest.fixture(autouse=True)
def _isolated():
    policy_settings.reset_for_tests()
    site_pack.reset_for_tests()
    yield
    policy_settings.reset_for_tests()
    site_pack.reset_for_tests()


@pytest.fixture
def pack_file(tmp_path: Path) -> Path:
    p = write_pack(tmp_path / "pack.json")
    site_pack.configure(True, str(p))
    return p


# ---- golden cross-check against the private reference placer --------------
# (camera, x_norm, y_norm, ok, why, x_ft, y_ft, z_ft, horizontal range_ft),
# produced once by running the reference implementation on this synthetic pack.
GOLDEN: list[tuple[str, float, float, bool, str, float | None, float | None, float | None, float | None]] = [
    ("cam_a", 0.721, 0.605, True, "", 8.344726, -8.831886, 0.0, 18.19457),
    ("cam_a", 0.611, 0.785, True, "", 3.112717, -14.192339, 0.0, 11.246979),
    ("cam_a", 0.792, 0.921, True, "", 6.85552, -16.710629, 0.0, 10.756943),
    ("cam_b", 0.921, 0.826, True, "", -27.310862, 15.675583, 0.0, 15.446145),
    ("cam_c", 0.931, 0.591, True, "", 11.235628, 10.746757, 0.0, 20.914548),
    ("cam_b", 0.81, 0.696, True, "", -27.010729, 10.910444, -0.0, 19.31958),
    ("cam_c", 0.769, 0.861, True, "", 19.081525, -0.098253, 0.908153, 7.684755),
    ("cam_a", 0.783, 0.503, True, "", 12.909592, -4.361042, 0.290959, 24.343873),
    ("cam_c", 0.597, 0.629, True, "", 13.371928, -1.946856, 0.337193, 12.022218),
    ("cam_c", 0.449, 0.762, True, "", 17.362059, -6.132887, 0.736206, 7.721501),
    ("cam_b", 0.609, 0.734, True, "", -20.845954, 12.740744, 0.0, 15.522382),
    ("cam_b", 0.505, 0.879, True, "", -18.1987, 17.009774, 0.0, 10.992022),
    ("cam_b", 0.527, 0.924, True, "", -18.580659, 17.889991, 0.0, 10.12667),
    ("cam_a", 0.25, 0.126, True, "", -18.16453, 14.385221, 8.5, 43.372177),
    ("cam_b", 0.409, 0.137, False, "lands on a wall or object", -15.834324, 13.242062, 8.003902, 14.915994),
    ("cam_a", 0.609, 0.348, False, "lands on a wall or object", 5.773202, 0.915201, 2.912213, 26.550471),
    ("cam_b", 0.397, 0.021, False, "lands on a wall or object", -16.313488, 17.857105, 8.362174, 10.282151),
    ("cam_c", 0.355, 0.341, False, "feet hidden behind something", -25.02228, -22.072961, 0.0, 52.855601),
    ("cam_c", 0.386, 0.344, False, "feet hidden behind something", -23.656506, -18.074153, 0.0, 50.382428),
    ("cam_a", 0.631, 0.291, False, "feet hidden behind something", 12.504615, 22.998435, 0.0, 49.600556),
    ("cam_c", 0.786, 0.15, False, "too far or off the model", None, None, None, None),
    ("cam_c", 0.268, 0.224, False, "too far or off the model", None, None, None, None),
    ("cam_c", 0.052, 0.324, False, "too far or off the model", None, None, None, None),
    ("cam_a", 0.5, 0.99, False, "feet below the frame", 0.0, -17.698714, 0.0, 7.301286),
]


@pytest.mark.parametrize("row", GOLDEN, ids=[f"{r[0]}-{r[1]}-{r[2]}" for r in GOLDEN])
def test_golden_matches_reference(pack_file: Path, row: tuple[Any, ...]) -> None:
    cam, xn, yn, ok, why, x, y, z, rng = row
    pl = site_pack.place(cam, xn, yn)
    assert pl is not None
    assert (pl.ok, pl.why) == (ok, why)
    for got, want in ((pl.x_ft, x), (pl.y_ft, y), (pl.z_ft, z), (pl.range_ft, rng)):
        if want is None:
            assert got is None
        else:
            assert got == pytest.approx(want, abs=2e-5)


def test_golden_covers_every_outcome() -> None:
    assert {r[4] for r in GOLDEN} == {
        "", "lands on a wall or object", "feet hidden behind something",
        "too far or off the model", "feet below the frame",
    }
    assert any(r[7] is not None and r[7] > 8.0 for r in GOLDEN if r[3])  # lands on the pad top


# ---- placement behaviour ----------------------------------------------------


def _analytic_flat(cam: dict[str, Any], xn: float, yn: float) -> tuple[float, float]:
    """Independent pinhole ray / z=0 plane intersection (no roll, no fisheye)."""
    az, tilt = math.radians(cam["azimuth"]), math.radians(cam["tilt"])
    w, h = cam["width"], cam["height"]
    f = (w / 2) / math.tan(math.radians(cam["hfov"]) / 2)
    u, v = xn * w - w / 2, yn * h - h / 2
    fwd = (math.sin(az) * math.cos(tilt), math.cos(az) * math.cos(tilt), -math.sin(tilt))
    right = (math.cos(az), -math.sin(az), 0.0)
    up = (math.sin(az) * math.sin(tilt), math.cos(az) * math.sin(tilt), math.cos(tilt))
    d = [f * fwd[i] + u * right[i] - v * up[i] for i in range(3)]
    s = -cam["z"] / d[2]
    return cam["x"] + s * d[0], cam["y"] + s * d[1]


@pytest.mark.parametrize(
    ("xn", "yn"), [(0.611, 0.785), (0.3, 0.8), (0.5, 0.9), (0.7, 0.7), (0.15, 0.95)],
)
def test_flat_ground_hit_matches_analytic_plane(pack_file: Path, xn: float, yn: float) -> None:
    pl = site_pack.place("cam_a", xn, yn)
    assert pl is not None and pl.ok
    ex, ey = _analytic_flat(CAMERAS["cam_a"], xn, yn)
    assert pl.x_ft == pytest.approx(ex, abs=0.05)
    assert pl.y_ft == pytest.approx(ey, abs=0.05)
    assert pl.z_ft == pytest.approx(0.0, abs=0.05)
    assert pl.range_ft == pytest.approx(math.hypot(ex - 0.0, ey + 25.0), abs=0.05)


def test_ray_under_the_canopy_reaches_the_ground(pack_file: Path) -> None:
    pl = site_pack.place("cam_b", 0.505, 0.879)
    assert pl is not None and pl.ok
    assert -22.0 < pl.x_ft < -14.0 and 10.0 < pl.y_ft < 18.0  # beneath the pad
    assert pl.z_ft == pytest.approx(0.0, abs=0.02)
    top = site_pack.place("cam_a", 0.25, 0.126)  # from above, the pad top is walkable
    assert top is not None and top.ok and top.z_ft == pytest.approx(8.5, abs=0.02)


def test_wall_is_not_a_landing(pack_file: Path) -> None:
    pl = site_pack.place("cam_a", 0.609, 0.348)
    assert pl is not None and not pl.ok and pl.why == "lands on a wall or object"


def test_foot_hidden_behind_the_wall(pack_file: Path) -> None:
    pl = site_pack.place("cam_a", 0.631, 0.291)
    assert pl is not None and not pl.ok and pl.why == "feet hidden behind something"
    assert pl.y_ft is not None and pl.y_ft > 0  # the ground beyond the wall


def test_off_model_and_below_frame(pack_file: Path) -> None:
    pl = site_pack.place("cam_c", 0.786, 0.15)
    assert pl is not None and not pl.ok and pl.why == "too far or off the model"
    pl = site_pack.place("cam_a", 0.5, 0.99)
    assert pl is not None and not pl.ok and pl.why == "feet below the frame"


def test_unknown_camera_or_no_pack_is_none(pack_file: Path) -> None:
    assert site_pack.place("nope", 0.5, 0.8) is None
    site_pack.configure(False, str(pack_file))
    assert site_pack.place("cam_a", 0.5, 0.8) is None
    assert site_pack.status()["loaded"] is False


# ---- loading / reload / invalid -------------------------------------------


def test_reloads_when_mtime_changes(tmp_path: Path, pack_file: Path) -> None:
    assert site_pack.status()["cameras"] == ["cam_a", "cam_b", "cam_c"]
    assert site_pack.is_calibrated("cam_c") is False
    write_pack(pack_file, calibrated={"cam_c": True})
    st = os.stat(pack_file)
    os.utime(pack_file, (st.st_atime, st.st_mtime + 10))
    assert site_pack.is_calibrated("cam_c") is True
    data = pack_file.read_text().replace('"cam_b"', '"cam_z"')
    pack_file.write_text(data)
    os.utime(pack_file, (st.st_atime, st.st_mtime + 20))
    assert site_pack.status()["cameras"] == ["cam_a", "cam_c", "cam_z"]


def test_invalid_pack_logs_once_and_falls_back_flat(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    site_pack.configure(True, str(bad))
    with caplog.at_level(logging.WARNING, logger="marcellus.push.site_pack"):
        for _ in range(3):
            assert site_pack.place("cam_a", 0.5, 0.8) is None
    assert sum("site pack" in r.getMessage() for r in caplog.records) == 1
    st = site_pack.status()
    assert st["loaded"] is False and "invalid pack" in st["error"]
    # Flat model still answers for a camera that has optics + layout.
    _apply_policy(optics={"cam_a": dict(OPTICS)})
    flat = ground.world_placement(
        0.5, 0.8, camera="cam_a", layout_entry=_layout()["cam_a"],
        scale_ft=SCALE_FT, aspect_h_over_w=ASPECT,
    )
    assert flat is not None and flat.placed_by == "flat" and flat.z_ft is None


def test_unsupported_version_and_missing_file(tmp_path: Path) -> None:
    p = write_pack(tmp_path / "v.json")
    p.write_text(p.read_text().replace('"version": 3', '"version": 2'))
    site_pack.configure(True, str(p))
    assert site_pack.load() is None
    assert "unsupported" in site_pack.status()["error"]
    site_pack.configure(True, str(tmp_path / "missing.json"))
    assert site_pack.load() is None
    assert "cannot read" in site_pack.status()["error"]


# ---- site -> floorplan similarity fit ---------------------------------------


def test_similarity_fit_recovers_known_transform() -> None:
    pts = [(0.0, 0.0), (30.0, 5.0), (-12.0, 20.0), (8.0, -25.0), (-20.0, -10.0)]
    pairs = [(p, _site_to_map_ft(*p)) for p in pts]
    fit = site_pack.fit_similarity(pairs)
    assert fit is not None
    assert fit.scale == pytest.approx(SCL, abs=1e-9)
    assert fit.rotation_deg == pytest.approx(30.0, abs=1e-6)
    assert fit.rms_ft == pytest.approx(0.0, abs=1e-6)
    for p, m in pairs:
        assert fit.apply(*p) == pytest.approx(m, abs=1e-6)
    assert site_pack.fit_similarity(pairs[:1]) is None
    noisy = [(s, (m[0] + (1.5 if i % 2 else -1.5), m[1])) for i, (s, m) in enumerate(pairs)]
    nfit = site_pack.fit_similarity(noisy)
    assert nfit is not None and nfit.rms_ft > 0.5


def test_site_ft_per_map_ft_undoes_the_fit_scale(pack_file: Path) -> None:
    # Layout dots sit at 0.9x the site's size, so a map-foot distance from a
    # pack placement is 0.9x the real one; the correction is 1/0.9.
    _apply_policy()
    k = ground.site_ft_per_map_ft(scale_ft=SCALE_FT, aspect_h_over_w=ASPECT)
    assert k == pytest.approx(1.0 / SCL, abs=1e-6)
    assert ground.site_ft_per_map_ft(scale_ft=None) == 1.0
    site_pack.configure(False, "")
    assert ground.site_ft_per_map_ft(scale_ft=SCALE_FT, aspect_h_over_w=ASPECT) == 1.0


def test_map_fit_from_layout_and_status(pack_file: Path) -> None:
    _apply_policy()
    st = site_pack.status()
    assert st["loaded"] and st["map_fit_rms_ft"] == pytest.approx(0.0, abs=0.01)
    assert st["map_error"] is None and st["version"] == 3
    fit, why = site_pack.map_fit(_layout(), SCALE_FT, ASPECT)
    assert why is None and fit is not None and fit.scale == pytest.approx(SCL, abs=1e-6)
    # Cached: same inputs give the very same object.
    assert site_pack.map_fit(_layout(), SCALE_FT, ASPECT)[0] is fit


def test_fewer_than_two_shared_cameras_means_no_mapping(pack_file: Path) -> None:
    _apply_policy(layout=_layout(("cam_a",)))
    st = site_pack.status()
    assert st["map_fit_rms_ft"] is None and "at least 2" in st["map_error"]
    assert not ground.packed("cam_a", scale_ft=SCALE_FT, aspect_h_over_w=ASPECT)


# ---- ground.world_position / world_placement ---------------------------------


def test_world_position_uses_pack_and_never_falls_back_when_not_ok(pack_file: Path) -> None:
    _apply_policy(optics={"cam_a": dict(OPTICS)})  # optics present: would project flat
    lay = _layout()["cam_a"]
    kw: dict[str, Any] = {"camera": "cam_a", "layout_entry": lay, "scale_ft": SCALE_FT,
                          "aspect_h_over_w": ASPECT}
    pos = ground.world_position(0.611, 0.785, **kw)
    assert pos is not None
    mx, my = _site_to_map_ft(3.112717, -14.192339)
    assert pos[0] == pytest.approx(mx / SCALE_FT, abs=1e-4)
    assert pos[1] == pytest.approx(my / (SCALE_FT * ASPECT), abs=1e-4)
    # Wall landing: not ok, and the flat model must NOT answer instead.
    assert ground.world_position(0.609, 0.348, **kw) is None
    wp = ground.world_placement(0.611, 0.785, **kw)
    assert wp is not None and wp.placed_by == "site_pack" and wp.z_ft == pytest.approx(0.0, abs=0.02)
    assert wp.forward_ft == pytest.approx(11.246979, abs=1e-3)


def test_unpacked_camera_keeps_flat_model(pack_file: Path) -> None:
    lay = {"x": 0.5, "y": 0.5, "azimuth": 0.0}
    _apply_policy(layout={**_layout(), "cam_flat": lay}, optics={"cam_flat": dict(OPTICS)})
    kw: dict[str, Any] = {"camera": "cam_flat", "layout_entry": lay, "scale_ft": SCALE_FT,
                          "aspect_h_over_w": ASPECT}
    wp = ground.world_placement(0.5, 0.8, **kw)
    assert wp is not None and wp.placed_by == "flat" and wp.placement is None
    facts = ground.camera_ground("cam_flat")
    assert facts is not None
    fwd, lat = ground.project(0.5, 0.8, facts) or (0.0, 0.0)
    assert (wp.x, wp.y) == pytest.approx((0.5 + lat / SCALE_FT, 0.5 - fwd / (SCALE_FT * ASPECT)))
    assert ground.world_position(0.5, 0.8, **kw) == (wp.x, wp.y)


def test_disabled_section_behaves_like_no_pack(tmp_path: Path) -> None:
    p = write_pack(tmp_path / "pack.json")
    lay = _layout()["cam_a"]
    _apply_policy(optics={"cam_a": dict(OPTICS)})
    kw: dict[str, Any] = {"camera": "cam_a", "layout_entry": lay, "scale_ft": SCALE_FT,
                          "aspect_h_over_w": ASPECT}
    site_pack.configure(False, str(p))
    off = ground.world_placement(0.5, 0.8, **kw)
    site_pack.configure(True, "")  # enabled but no path
    assert ground.world_placement(0.5, 0.8, **kw) == off
    assert off is not None and off.placed_by == "flat"
    assert not ground.packed("cam_a", scale_ft=SCALE_FT, aspect_h_over_w=ASPECT)
    assert Settings().site_model == SiteModelSection(enabled=False, pack_path="")


# ---- fusion ---------------------------------------------------------------------


def _tp(camera: str, placed_by: str, fwd: float) -> fusion.TrackPos:
    return fusion.TrackPos(
        camera=camera, track_id="t", label="person", x=0.0, y=0.0, forward_ft=fwd,
        stationary=False, age_s=0.0, placed_by=placed_by,
    )


def test_merge_threshold_switches_for_calibrated_packed_pairs(pack_file: Path) -> None:
    a, b = _tp("cam_a", "site_pack", 40.0), _tp("cam_b", "site_pack", 20.0)
    assert fusion.merge_threshold_ft(a, b) == pytest.approx(5.0 + 0.05 * 30.0)
    c = _tp("cam_c", "site_pack", 20.0)  # cam_c is not calibrated in the pack
    assert fusion.merge_threshold_ft(a, c) == pytest.approx(max(10.0, 0.25 * 30.0))
    flat = _tp("cam_b", "flat", 20.0)
    assert fusion.merge_threshold_ft(a, flat) == pytest.approx(max(10.0, 0.25 * 30.0))
    write_pack(pack_file, calibrated={"cam_c": True})
    st = os.stat(pack_file)
    os.utime(pack_file, (st.st_atime, st.st_mtime + 5))
    assert fusion.merge_threshold_ft(a, c) == pytest.approx(5.0 + 0.05 * 30.0)


def test_same_camera_and_unknown_label_rules_unchanged(pack_file: Path) -> None:
    a1, a2 = _tp("cam_a", "site_pack", 10.0), _tp("cam_a", "site_pack", 10.0)
    assert len(fusion.cluster([a1, a2], scale_ft=SCALE_FT, aspect_h_over_w=ASPECT)) == 2
    b = _tp("cam_b", "site_pack", 10.0)
    b.label = None
    assert len(fusion.cluster([a1, b], scale_ft=SCALE_FT, aspect_h_over_w=ASPECT)) == 2
    b.label = "person"
    assert len(fusion.cluster([a1, b], scale_ft=SCALE_FT, aspect_h_over_w=ASPECT)) == 1


def test_packed_pair_distance_uses_site_feet_not_map(pack_file: Path) -> None:
    # Map coords say 0 ft apart; site feet say 12 ft apart -> no merge, since a
    # packed pair is measured in site feet (the map fit may be mis-scaled).
    a, b = _tp("cam_a", "site_pack", 20.0), _tp("cam_b", "site_pack", 20.0)
    a.site_ft, b.site_ft = (0.0, 0.0), (12.0, 0.0)
    assert len(fusion.cluster([a, b], scale_ft=SCALE_FT, aspect_h_over_w=ASPECT)) == 2
    b.site_ft = (3.0, 0.0)
    assert len(fusion.cluster([a, b], scale_ft=SCALE_FT, aspect_h_over_w=ASPECT)) == 1


class _State:
    def __init__(self, path_data: list[tuple[float, float, float]]) -> None:
        self.path_data = path_data
        self.label = "person"
        self.stationary = False


class _Store:
    def __init__(self, entries: dict[tuple[str, str], _State]) -> None:
        self._e = entries

    def items(self) -> list[tuple[tuple[str, str], _State]]:
        return list(self._e.items())


def test_track_world_positions_carry_provenance(pack_file: Path) -> None:
    now = 1000.0
    _apply_policy(optics={"cam_a": dict(OPTICS)})
    settings = dict(policy_settings.get_active())
    store = _Store({
        ("cam_a", "t1"): _State([(0.611, 0.785, now - 1.0)]),
        ("cam_a", "wall"): _State([(0.609, 0.348, now - 1.0)]),  # not ok: dropped
    })
    out = fusion.track_world_positions(store, settings, now=now)
    assert [(p.track_id, p.placed_by) for p in out] == [("t1", "site_pack")]
    assert out[0].z_ft == pytest.approx(0.0, abs=0.02)
    assert out[0].forward_ft == pytest.approx(11.246979, abs=1e-3)


# ---- /v1/push/map/track and /map/live ---------------------------------------------


def _client(tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path, pack: Path | None) -> TestClient:
    config = tmp_path / "frigate-config.yml"
    config.write_text(yaml.safe_dump({"cameras": {}}))
    settings = Settings(
        frigate=FrigateSection(
            base_url="http://frigate.test:5000", config_path=config, db_path=frigate_db_path,
        ),
        sidecar=SidecarSection(db_path=sidecar_db_path, bind_port=5001, require_frigate_auth=False),
        push=PushSection(enabled=False, push_settings_path=str(tmp_path / "push_settings.json")),
        site_model=SiteModelSection(enabled=pack is not None, pack_path=str(pack or "")),
    )
    return TestClient(create_app(settings))


def _engine(camera: str, points: list[tuple[float, float]]) -> Any:
    import time

    from marcellus.push.situations import TrackStore

    class _Engine:
        tracks = TrackStore()

    engine = _Engine()
    now = time.time()
    path = tuple((x, y, now - (len(points) - 1 - i) * 0.5) for i, (x, y) in enumerate(points))
    engine.tracks.observe_object(camera, "ev1", (), now=now, path_data=path, label="person")
    return engine


def test_map_track_packed_camera_adds_site_fields(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    pack = write_pack(tmp_path / "pack.json")
    client = _client(tmp_path, frigate_db_path, sidecar_db_path, pack)
    _apply_policy()  # NO camera_optics: a packed camera is still projectable
    client.app.state.push_engine = _engine(
        "cam_a", [(0.611, 0.785), (0.609, 0.348), (0.7, 0.7), (0.3, 0.8)],
    )
    body = client.get("/v1/push/map/track?camera=cam_a&event_id=ev1").json()
    assert body["placed_by"] == "site_pack"
    assert len(body["points_map"]) == 3  # the wall point is dropped
    assert len(body["points_site"]) == 3
    assert all(len(p) == 4 for p in body["points_site"])
    assert body["points_site"][0][:3] == pytest.approx([3.11, -14.19, 0.0], abs=0.02)
    assert body["points_site"][0][3] > 0
    assert body["aspect"] == 0.75
    assert body["camera"]["x"] == pytest.approx(_layout()["cam_a"]["x"])


def test_map_track_unpacked_uncalibrated_camera_still_404s(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    pack = write_pack(tmp_path / "pack.json")
    client = _client(tmp_path, frigate_db_path, sidecar_db_path, pack)
    _apply_policy(layout={**_layout(), "other": {"x": 0.5, "y": 0.5, "azimuth": 0.0}})
    client.app.state.push_engine = _engine("other", [(0.5, 0.7), (0.5, 0.8)])
    r = client.get("/v1/push/map/track?camera=other&event_id=ev1")
    assert r.status_code == 404 and r.json()["detail"]["error"] == "not_projectable"


def test_map_track_flat_camera_has_flat_provenance_and_no_site_points(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    client = _client(tmp_path, frigate_db_path, sidecar_db_path, None)
    _apply_policy(
        layout={"cam": {"x": 0.5, "y": 0.5, "azimuth": 0.0}}, optics={"cam": dict(OPTICS)},
    )
    client.app.state.push_engine = _engine("cam", [(0.5, 0.7), (0.5, 0.8)])
    body = client.get("/v1/push/map/track?camera=cam&event_id=ev1").json()
    assert body["placed_by"] == "flat" and body["points_site"] is None
    assert len(body["points_map"]) == 2


def test_map_live_reports_site_pack_provenance(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    pack = write_pack(tmp_path / "pack.json")
    client = _client(tmp_path, frigate_db_path, sidecar_db_path, pack)
    _apply_policy()
    client.app.state.push_engine = _engine("cam_a", [(0.611, 0.785)])
    body = client.get("/v1/push/map/live?debug=1").json()
    (obj,) = body["objects"]
    assert obj["placed_by"] == "site_pack" and obj["z_ft"] == pytest.approx(0.0, abs=0.02)
    (m,) = obj["members"]
    assert m["placed_by"] == "site_pack" and m["forward_ft"] == pytest.approx(11.2, abs=0.1)
