"""Site API: model metadata + files, live objects, capabilities block."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from marcellus.config import FrigateSection, PushSection, Settings, SidecarSection, SiteModelSection
from marcellus.push import live_objects, policy_settings, site_pack
from marcellus.push.objects import ObjectTracker
from marcellus.server import create_app
from tests.site_api_support import (
    GLB_BYTES,
    USDZ_BYTES,
    VERSION,
    drive,
    tp,
    write_model_dir,
)
from tests.synth_site_pack import build_pack_dict


@pytest.fixture(autouse=True)
def _isolated():
    policy_settings.reset_for_tests()
    site_pack.reset_for_tests()
    yield
    policy_settings.reset_for_tests()
    site_pack.reset_for_tests()


def _client(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path, *,
    model_dir: Path | None = None, pack: Path | None = None,
) -> TestClient:
    config = tmp_path / "frigate-config.yml"
    config.write_text(yaml.safe_dump({"cameras": {}}))
    settings = Settings(
        frigate=FrigateSection(
            base_url="http://frigate.test:5000", config_path=config, db_path=frigate_db_path,
        ),
        sidecar=SidecarSection(db_path=sidecar_db_path, bind_port=5001, require_frigate_auth=False),
        push=PushSection(enabled=False, push_settings_path=str(tmp_path / "push_settings.json")),
        site_model=SiteModelSection(
            enabled=pack is not None, pack_path=str(pack or ""),
            model_dir=str(model_dir or ""),
        ),
    )
    return TestClient(create_app(settings))


def _pack(tmp_path: Path, **extra: Any) -> Path:
    data = build_pack_dict()
    data.update(extra)
    p = tmp_path / "pack.json"
    p.write_text(json.dumps(data))
    return p


# ---- /v1/site/model ---------------------------------------------------------


def test_model_metadata(tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path) -> None:
    md = write_model_dir(tmp_path / "m", glb=True, mtime=1000.0)
    c = _client(tmp_path, frigate_db_path, sidecar_db_path, model_dir=md,
                pack=_pack(tmp_path, model_version=VERSION))
    r = c.get("/v1/site/model")
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["version"] == VERSION and b["pack_version"] == VERSION
    assert b["source_commit"] == "abc1234" and b["generated"] == 1000.0
    assert b["frame"]["feet_to_model"] == "X=x*0.3048, Y=z*0.3048, Z=-y*0.3048"
    assert b["bounds_m"] == {"min": [-10.0, 0.0, -10.0], "max": [10.0, 5.0, 10.0]}
    assert [cam["name"] for cam in b["cameras"]] == ["cam-a", "cam-b"]
    assert set(b["cameras"][0]) == {"name", "position_m", "direction"}
    usdz, glb = b["files"]
    assert usdz == {
        "format": "usdz", "style": "clean", "url": f"/v1/site/model/{VERSION}.usdz",
        "bytes": len(USDZ_BYTES), "sha256": hashlib.sha256(USDZ_BYTES).hexdigest(),
    }
    assert glb["format"] == "glb" and glb["bytes"] == len(GLB_BYTES)


def test_model_metadata_etag_and_304(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    c = _client(tmp_path, frigate_db_path, sidecar_db_path,
                model_dir=write_model_dir(tmp_path / "m"))
    r = c.get("/v1/site/model")
    etag = r.headers["etag"]
    assert r.json()["pack_version"] is None  # no pack configured
    r2 = c.get("/v1/site/model", headers={"If-None-Match": etag})
    assert r2.status_code == 304 and r2.content == b""
    r3 = c.get("/v1/site/model", headers={"If-None-Match": '"other"'})
    assert r3.status_code == 200


def test_model_file_hash_computed_once(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    from marcellus.routes import site_model

    md = write_model_dir(tmp_path / "m")
    c = _client(tmp_path, frigate_db_path, sidecar_db_path, model_dir=md)
    site_model._sha_cache.clear()
    assert c.get("/v1/site/model").status_code == 200
    key = str(md / f"{VERSION}.usdz")
    cached = site_model._sha_cache[key]
    # A poisoned cache entry with matching mtime+size is served as is, so the
    # second request cannot have re-read the file.
    site_model._sha_cache[key] = (cached[0], cached[1], "f" * 64)
    shas = [f["sha256"] for f in c.get("/v1/site/model").json()["files"]]
    assert shas == ["f" * 64]
    # A changed file (new size) is hashed again.
    (md / f"{VERSION}.usdz").write_bytes(USDZ_BYTES + b"!")
    assert c.get("/v1/site/model").json()["files"][0]["sha256"] == hashlib.sha256(
        USDZ_BYTES + b"!"
    ).hexdigest()


@pytest.mark.parametrize("setup", ["unset", "no_json", "no_usdz", "bad_json", "bad_version"])
def test_model_503(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path, setup: str,
) -> None:
    md: Path | None = None
    if setup != "unset":
        md = write_model_dir(tmp_path / "m")
        if setup == "no_json":
            (md / "site_app.json").unlink()
        elif setup == "no_usdz":
            (md / f"{VERSION}.usdz").unlink()
        elif setup == "bad_json":
            (md / "site_app.json").write_text("{nope")
        else:
            (md / "site_app.json").write_text(json.dumps({"version": "../x"}))
    c = _client(tmp_path, frigate_db_path, sidecar_db_path, model_dir=md)
    r = c.get("/v1/site/model")
    assert r.status_code == 503, (setup, r.text)
    assert r.json()["detail"]["error"] == "site_model_unavailable"
    r = c.get(f"/v1/site/model/{VERSION}.usdz")
    if setup == "no_usdz":  # version known, file gone
        assert r.status_code == 404
    else:
        assert r.status_code == 503, (setup, r.text)
        assert r.json()["detail"]["error"] == "site_model_unavailable"


# ---- /v1/site/model/{version}.{ext} ------------------------------------------


def test_model_file_headers_range_and_304(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    c = _client(tmp_path, frigate_db_path, sidecar_db_path,
                model_dir=write_model_dir(tmp_path / "m", glb=True))
    r = c.get(f"/v1/site/model/{VERSION}.usdz")
    assert r.status_code == 200 and r.content == USDZ_BYTES
    assert r.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert r.headers["etag"] == f'"{VERSION}"'
    assert r.headers["content-type"].startswith("model/vnd.usdz+zip")
    assert c.get(f"/v1/site/model/{VERSION}.glb").content == GLB_BYTES
    part = c.get(f"/v1/site/model/{VERSION}.usdz", headers={"Range": "bytes=5-8"})
    assert part.status_code == 206
    assert part.content == USDZ_BYTES[5:9]
    assert part.headers["content-range"] == f"bytes 5-8/{len(USDZ_BYTES)}"
    nm = c.get(f"/v1/site/model/{VERSION}.usdz", headers={"If-None-Match": f'"{VERSION}"'})
    assert nm.status_code == 304


@pytest.mark.parametrize(
    "name",
    [
        "deadbeef00.usdz",  # not the current version
        f"{VERSION}.exe",  # unknown extension
        f"{VERSION}.glb",  # known extension, file absent
        "site_app.json",
        f"{VERSION}.usdz.bak",
        ".usdz",
        VERSION,
    ],
)
def test_model_file_404(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path, name: str,
) -> None:
    c = _client(tmp_path, frigate_db_path, sidecar_db_path,
                model_dir=write_model_dir(tmp_path / "m"))
    r = c.get(f"/v1/site/model/{name}")
    assert r.status_code == 404, r.text
    assert r.json()["detail"]["error"] == "not_found"


@pytest.mark.parametrize(
    "name",
    [
        "..%2f..%2fsecret.usdz",
        "%2e%2e%2fsecret.usdz",
        f"..%2f{VERSION}.usdz",
        f"{VERSION}.usdz%00.png",
        f"{VERSION}%2f..%2f{VERSION}.usdz",
        "....//secret.usdz",
    ],
)
def test_model_file_traversal_never_serves(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path, name: str,
) -> None:
    (tmp_path / "secret.usdz").write_bytes(b"TOP-SECRET")
    md = write_model_dir(tmp_path / "m")
    c = _client(tmp_path, frigate_db_path, sidecar_db_path, model_dir=md)
    r = c.get(f"/v1/site/model/{name}")
    assert r.content != USDZ_BYTES and b"TOP-SECRET" not in r.content


# ---- /v1/site/objects/live ---------------------------------------------------


def _live_client(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path, **pack_extra: Any,
) -> TestClient:
    return _client(tmp_path, frigate_db_path, sidecar_db_path,
                   pack=_pack(tmp_path, **pack_extra))


def test_live_503_without_pack(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    c = _client(tmp_path, frigate_db_path, sidecar_db_path)
    r = c.get("/v1/site/objects/live")
    assert r.status_code == 503
    assert r.json()["detail"]["error"] == "site_pack_unavailable"


def test_live_empty_without_tracker(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    c = _live_client(tmp_path, frigate_db_path, sidecar_db_path)
    b = c.get("/v1/site/objects/live").json()
    assert b["objects"] == [] and b["lost"] == [] and b["stale"] is False
    assert b["pack_version"] and len(b["pack_version"]) == 10  # content hash


def test_live_shape_motion_lost_and_expiry(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c = _live_client(tmp_path, frigate_db_path, sidecar_db_path, model_version=VERSION)
    now = time.time()
    tracker = ObjectTracker()
    c.app.state.object_tracker = tracker
    drive(c.app, tracker, now)
    b = c.get("/v1/site/objects/live").json()
    assert b["pack_version"] == VERSION
    (o,) = b["objects"]
    assert o["label"] == "person" and o["placed_by"] == "pack"
    assert o["cameras"] == ["cam_a", "cam_b"]
    assert o["heading_deg"] == pytest.approx(90.0, abs=1.0)  # due east
    assert o["speed_fps"] == pytest.approx(3.0, abs=0.2)
    assert o["stationary"] is False
    assert 0.0 <= o["age_s"] < 1.0 and o["last_seen"] <= b["t"]
    assert o["since"] == pytest.approx(now - 40.0, abs=0.01)
    assert o["z_ft"] == 0.0
    assert o["radius_ft"] is not None and o["radius_ft"] >= 2.0
    (lost,) = b["lost"]
    assert lost["label"] == "car" and lost["cameras"] == ["cam_a"]
    assert lost["x_ft"] == -8.0 and lost["z_ft"] == 1.0
    assert lost["lost_at"] > lost["last_seen"] and lost["lost_at"] - lost["since"] < 20
    assert "heading_deg" not in lost and "age_s" not in lost
    # The lost entry ages out of the 60 s window (the person stays: shift the
    # clock only for the lost filter by calling it directly).
    assert live_objects.lost_objects(c.app, now + 10.0) != []
    assert live_objects.lost_objects(c.app, now + 120.0) == []


def test_live_unknown_then_stationary_motion(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    c = _live_client(tmp_path, frigate_db_path, sidecar_db_path)
    now = time.time()
    tracker = ObjectTracker()
    c.app.state.object_tracker = tracker
    # A single fresh sighting: not enough history for speed or heading.
    tracker.update(now, [tp("cam_a", "a1", 1.0, 1.0, range_ft=40.0)])
    (o,) = c.get("/v1/site/objects/live").json()["objects"]
    assert o["heading_deg"] is None and o["speed_fps"] is None
    assert o["radius_ft"] == pytest.approx(3.0)  # 1 + 0.05 * 40
    # Parked for 2 s with Frigate's stationary flag: speed known (0), no heading.
    for i in range(1, 5):
        tracker.update(
            now + i * 0.5, [tp("cam_a", "a1", 1.0, 1.0, range_ft=40.0, stationary=True)],
        )
    (obj,) = tracker.objects
    heading, speed = live_objects.motion(obj)
    assert heading is None and speed == 0.0
    assert all(m.pos.stationary for m in obj.live_members())


def test_live_radius_uses_camera_disagreement() -> None:
    tracker = ObjectTracker()
    for i in range(5):
        tracker.update(100.0 + i * 0.5, [
            tp("cam_a", "a1", 0.0, 0.0, range_ft=10.0),
            tp("cam_b", "b1", 4.0, 0.0, range_ft=12.0),
        ])
    (o,) = tracker.objects
    r = live_objects.radius_ft(o)
    assert o.site_ft is not None and r is not None
    # Inverse-range weighting puts the fused point nearer cam_a; the farther
    # member's distance from it exceeds the 1.5 ft range floor.
    spread = max(abs(m.pos.site_ft[0] - o.site_ft[0]) for m in o.live_members())  # type: ignore[index]
    assert spread > 1.5 and r == pytest.approx(spread)


def test_live_stale_flag(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    c = _live_client(tmp_path, frigate_db_path, sidecar_db_path)

    class _Sub:
        def __init__(self, stale: bool) -> None:
            self.stale = stale

        def is_stale(self, *, now: float | None = None) -> bool:
            return self.stale

    c.app.state.push_subscriber = _Sub(True)
    assert c.get("/v1/site/objects/live").json()["stale"] is True
    c.app.state.push_subscriber = _Sub(False)
    assert c.get("/v1/site/objects/live").json()["stale"] is False


def test_lost_buffer_is_bounded(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    c = _live_client(tmp_path, frigate_db_path, sidecar_db_path)
    tracker = ObjectTracker()
    now = time.time()
    for i in range(live_objects.LOST_MAX + 20):
        tracker.update(now, [tp("cam_a", f"x{i}", float(i), 0.0, range_ft=10.0)])
        live_objects.record_lost(c.app, tracker.update(now + 10.0, []), now + 10.0)
    assert len(c.app.state.lost_objects) == live_objects.LOST_MAX


# ---- capabilities -----------------------------------------------------------


def test_capabilities_site_block(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    plain = _client(tmp_path, frigate_db_path, sidecar_db_path)
    assert "site" not in plain.get("/v1/capabilities").json()

    both = _client(tmp_path, frigate_db_path, sidecar_db_path,
                   model_dir=write_model_dir(tmp_path / "m"), pack=_pack(tmp_path))
    assert both.get("/v1/capabilities").json()["site"] == {
        "model": True, "objects_live": False, "model_version": VERSION,
    }
    both.app.state.object_tracker = ObjectTracker()
    assert both.get("/v1/capabilities").json()["site"]["objects_live"] is True


def test_capabilities_model_unreadable(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    md = write_model_dir(tmp_path / "m")
    (md / f"{VERSION}.usdz").unlink()
    c = _client(tmp_path, frigate_db_path, sidecar_db_path, model_dir=md)
    assert c.get("/v1/capabilities").json()["site"] == {
        "model": False, "objects_live": False, "model_version": None,
    }


# ---- capabilities: nothing but `site` may differ from main --------------------


def _main_caps(client: TestClient) -> dict[str, Any]:
    """What main serialized for the same handler output: the handler's dict
    without `site`, through a copy of the response model without the field
    (and without the new serializer)."""
    import asyncio
    from types import SimpleNamespace

    from pydantic import create_model

    from marcellus.models.wire import CapabilitiesResponse, _Wire
    from marcellus.routes import scrub

    raw = asyncio.run(scrub.capabilities(SimpleNamespace(app=client.app)))  # type: ignore[arg-type]
    raw.pop("site", None)
    fields = {
        k: (f.annotation, f) for k, f in CapabilitiesResponse.model_fields.items() if k != "site"
    }
    old = create_model("MainCapabilities", __base__=_Wire, **fields)  # type: ignore[call-overload]
    out: dict[str, Any] = old.model_validate(raw).model_dump(mode="json")
    return out


@pytest.mark.parametrize("model", [False, True])
@pytest.mark.parametrize("pack", [False, True])
@pytest.mark.parametrize("toggle", ["default", "scrub_on", "wildlife_on"])
def test_capabilities_only_site_differs_from_main(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
    model: bool, pack: bool, toggle: str,
) -> None:
    c = _client(
        tmp_path, frigate_db_path, sidecar_db_path,
        model_dir=write_model_dir(tmp_path / "m") if model else None,
        pack=_pack(tmp_path) if pack else None,
    )
    s = c.app.state.settings
    if toggle == "scrub_on":
        s.scrub.enabled = True
        s.scrub.cameras = ["cam_a"]
    elif toggle == "wildlife_on":
        s.wildlife.enabled = True
    body = c.get("/v1/capabilities").json()
    assert ("site" in body) == (model or pack)
    body.pop("site", None)
    assert body == json.loads(json.dumps(_main_caps(c)))
    if toggle == "wildlife_on":
        assert body["missed"]["enabled"] is True


def test_openapi_schema_generates(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    c = _client(tmp_path, frigate_db_path, sidecar_db_path)
    spec = c.app.openapi()
    assert "/v1/capabilities" in spec["paths"] and "/v1/site/objects/live" in spec["paths"]


# ---- the tick survives a failing lost-list ------------------------------------


def test_tick_survives_record_lost_failure(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from marcellus.push.situations import TrackStore
    from tests.site_capture import norm_for
    from tests.test_site_pack import _apply_policy

    c = _live_client(tmp_path, frigate_db_path, sidecar_db_path)
    _apply_policy()
    now = time.time()
    store = TrackStore()
    x, y = norm_for("cam_a", -16.0, -4.0)
    store.observe_object("cam_a", "a1", (), now=now, path_data=((x, y, now),), label="person")
    c.app.state.push_engine = SimpleNamespace(tracks=store)

    def boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(live_objects, "record_lost", boom)
    assert live_objects.tick(c.app, now) is True
    assert live_objects.tick(c.app, now + 0.5) is True
    tracker = c.app.state.object_tracker
    assert tracker.last_t == now + 0.5 and len(tracker.objects) == 1
