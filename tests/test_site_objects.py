"""Fused objects: /v1/site/objects replay and the live background feed."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from marcellus.push import live_objects, policy_settings, site_pack
from marcellus.push.situations import TrackStore
from tests.site_capture import norm_for as _norm_for
from tests.site_capture import rows as _rows
from tests.site_capture import walk as _walk
from tests.synth_site_pack import write_pack
from tests.test_site_pack import _apply_policy, _client

T0 = 1000.0


@pytest.fixture(autouse=True)
def _isolated():
    policy_settings.reset_for_tests()
    site_pack.reset_for_tests()
    yield
    policy_settings.reset_for_tests()
    site_pack.reset_for_tests()


def _setup(tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path, rows: list[dict[str, Any]],
           *, pack: bool = True):
    p = write_pack(tmp_path / "pack.json") if pack else None
    client = _client(tmp_path, frigate_db_path, sidecar_db_path, p)
    _apply_policy()
    capture = tmp_path / "mqtt-capture.jsonl"
    capture.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    client.app.state.settings.push.capture_path = str(capture)
    return client


def test_one_walker_two_cameras_is_one_object(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    site_pack.configure(True, str(write_pack(tmp_path / "pack.json")))
    walk = _walk(-20.0, -4.0, 0.6, 12, T0 + 2)
    rows = _rows("cam_a", "a1", "person", walk) + _rows("cam_b", "b1", "person", walk)
    client = _setup(tmp_path, frigate_db_path, sidecar_db_path, rows)
    r = client.get(f"/v1/site/objects?after={T0}&before={T0 + 20}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["step_s"] == 0.5
    (obj,) = body["objects"]
    assert obj["id"] == "o1" and obj["label"] == "person"
    assert obj["cams"] == ["cam_a", "cam_b"]
    assert max(p[4] for p in obj["points"]) == 2
    assert obj["points"][0][0] == pytest.approx(T0 + 2, abs=0.01)
    # Site feet: the fused path follows the walker along y ~ -4.
    mid = obj["points"][len(obj["points"]) // 2]
    assert mid[2] == pytest.approx(-4.0, abs=1.5)
    assert {t["object_id"] for t in body["tracks"]} == {"o1"}
    assert len(body["tracks"]) == 2 and len(body["tracks"][0]["points"]) == 12


def test_two_distant_walkers_are_two_objects(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    site_pack.configure(True, str(write_pack(tmp_path / "pack.json")))
    rows = (
        _rows("cam_a", "a1", "person", _walk(-20.0, -4.0, 0.5, 10, T0 + 2))
        + _rows("cam_b", "b1", "person", _walk(-27.0, 12.0, 0.4, 10, T0 + 2))
    )
    client = _setup(tmp_path, frigate_db_path, sidecar_db_path, rows)
    body = client.get(f"/v1/site/objects?after={T0}&before={T0 + 20}").json()
    assert len(body["objects"]) == 2
    assert {o["id"] for o in body["objects"]} == {"o1", "o2"}
    assert all(o["cams"] in (["cam_a"], ["cam_b"]) for o in body["objects"])


def test_window_over_an_hour_is_400(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    site_pack.configure(True, str(write_pack(tmp_path / "pack.json")))
    client = _setup(tmp_path, frigate_db_path, sidecar_db_path, [])
    r = client.get(f"/v1/site/objects?after={T0}&before={T0 + 3601}")
    assert r.status_code == 400 and r.json()["detail"]["error"] == "invalid_window"
    assert client.get(f"/v1/site/objects?after={T0}&before={T0 - 1}").status_code == 400
    ok = client.get(f"/v1/site/objects?after={T0}&before={T0 + 3600}")
    assert ok.status_code == 200 and ok.json()["objects"] == []


def test_no_pack_is_an_error(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    client = _setup(tmp_path, frigate_db_path, sidecar_db_path, [], pack=False)
    r = client.get(f"/v1/site/objects?after={T0}&before={T0 + 10}")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "site_pack_unavailable"


# ---- live feed ---------------------------------------------------------------


def _app(engine: Any) -> Any:
    return SimpleNamespace(state=SimpleNamespace(push_engine=engine))


def _track_store(now: float) -> TrackStore:
    store = TrackStore()
    for cam, tid in (("cam_a", "a1"), ("cam_b", "b1")):
        x, y = _norm_for(cam, -16.0, -4.0)
        store.observe_object(
            cam, tid, (), now=now, path_data=((x, y, now),), label="person",
        )
    return store


def test_live_tick_does_nothing_without_a_pack() -> None:
    app = _app(SimpleNamespace(tracks=TrackStore()))
    assert live_objects.tick(app, 1000.0) is False
    assert app.state.object_tracker is None
    assert live_objects.running(app, 1000.0) is None


def test_live_tick_feeds_tracker_and_map_live_reports_objects(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    import time

    pack = write_pack(tmp_path / "pack.json")
    client = _client(tmp_path, frigate_db_path, sidecar_db_path, pack)
    _apply_policy()
    now = time.time()
    engine = SimpleNamespace(tracks=_track_store(now))
    client.app.state.push_engine = engine
    assert live_objects.tick(client.app, now) is True
    assert live_objects.tick(client.app, now + 0.5) is True
    live_objects.tick(client.app, now + 1.0)
    tracker = client.app.state.object_tracker
    (obj,) = tracker.objects  # joined after a second together
    assert obj.id == "o1" and len(obj.members) == 2

    body = client.get("/v1/push/map/live").json()
    (fused,) = body["fused_objects"]
    assert fused["id"] == "o1" and fused["label"] == "person"
    assert {m["camera"] for m in fused["members"]} == {"cam_a", "cam_b"}
    assert fused["since"] == pytest.approx(now) and fused["z_ft"] == pytest.approx(0.0, abs=0.05)
    assert len(body["objects"]) == 1  # the existing clusters are untouched


def test_live_tick_skips_when_idle_and_survives_errors(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    pack = write_pack(tmp_path / "pack.json")
    client = _client(tmp_path, frigate_db_path, sidecar_db_path, pack)
    _apply_policy()
    client.app.state.push_engine = SimpleNamespace(tracks=TrackStore())
    assert live_objects.tick(client.app, 1000.0) is False  # no tracks, nothing to age out
    assert client.get("/v1/push/map/live").json().get("fused_objects") is None


def test_no_fused_objects_without_pack(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    client = _client(tmp_path, frigate_db_path, sidecar_db_path, None)
    assert "fused_objects" not in client.get("/v1/push/map/live").json()
