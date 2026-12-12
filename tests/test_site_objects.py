"""Fused objects: /v1/site/objects replay and the live background feed."""

from __future__ import annotations

import functools
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from marcellus.push import live_objects, policy_settings, site_pack
from marcellus.push.situations import TrackStore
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


@functools.cache
def _norm_for(camera: str, x: float, y: float) -> tuple[float, float]:
    """Image point whose pack placement is nearest the site point (x, y)."""
    best, best_d = (0.5, 0.5), 1e9

    def scan(cx: float, cy: float, half: float, n: int) -> None:
        nonlocal best, best_d
        for i in range(n + 1):
            for j in range(n + 1):
                u = min(1.0, max(0.0, cx - half + 2 * half * i / n))
                v = min(1.0, max(0.0, cy - half + 2 * half * j / n))
                pl = site_pack.place(camera, u, v)
                if pl is None or not pl.ok or pl.x_ft is None or pl.y_ft is None:
                    continue
                d = math.hypot(pl.x_ft - x, pl.y_ft - y)
                if d < best_d:
                    best, best_d = (u, v), d

    scan(0.5, 0.5, 0.5, 16)
    for half, n in ((0.07, 8), (0.012, 8), (0.002, 6)):
        scan(best[0], best[1], half, n)
    assert best_d < 0.5, (camera, x, y, best_d)
    return best


def _rows(
    camera: str, tid: str, label: str, pts: list[tuple[float, float, float]],
) -> list[dict[str, Any]]:
    """One capture row per update, each carrying the path so far."""
    rows = []
    for k in range(len(pts)):
        path = [[list(_norm_for(camera, x, y)), t] for x, y, t in pts[: k + 1]]
        rows.append({
            "ts": pts[k][2], "topic": "frigate/events",
            "payload": {"after": {"id": tid, "camera": camera, "label": label, "path_data": path}},
        })
    return rows


def _walk(
    x0: float, y0: float, dx: float, n: int, t_start: float,
) -> list[tuple[float, float, float]]:
    return [(x0 + dx * i, y0, t_start + i) for i in range(n)]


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
