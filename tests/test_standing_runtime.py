"""Standing vehicles: the wiring around the reducer (frames, polling, the
database, restart, the loop) with a fake clock, fake Frigate answers and
synthetic data. No network, no sleeps beyond a few milliseconds.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from marcellus import db
from marcellus.config import PushSection, Settings, SiteModelSection, StandingSection
from marcellus.push import site_pack
from marcellus.push.mqtt import MqttReviewSubscriber
from marcellus.standing import runtime, store
from marcellus.standing.rules import Item
from tests.synth_site_pack import build_pack_dict
from tests.test_standing_rules import locator

SIZE = (1000, 500)


def _settings(tmp_path: Path, *, standing: bool = True, pack: str = "pack.json") -> Settings:
    from marcellus.config import SidecarSection

    return Settings(
        sidecar=SidecarSection(db_path=tmp_path / "sidecar.db"),
        site_model=SiteModelSection(
            enabled=True, pack_path=pack, standing=StandingSection(enabled=standing)
        ),
    )


class FakeFrigate:
    def __init__(self) -> None:
        self.open: dict[str, dict[str, Any]] = {}
        self.fail = False
        self.calls: list[str] = []

    async def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append(path)
        if self.fail:
            raise ConnectionError("frigate away")
        if path == "/api/config":
            return {"cameras": {"cam-a": {"detect": {"width": SIZE[0], "height": SIZE[1]}},
                                "cam-b": {"detect": {"width": 640, "height": 360}},
                                "broken": {"detect": {}}}}
        assert path == "/api/events" and params == {"in_progress": 1, "limit": 500}
        return list(self.open.values())


class Rig:
    """A tracker on a temp database with a fake clock and fake Frigate."""

    def __init__(self, tmp_path: Path, frigate: FakeFrigate | None = None) -> None:
        self.now = 1_000.0
        self.mqtt = True
        self.online = True
        self.frigate = frigate or FakeFrigate()
        self.tmp_path = tmp_path
        self.tracker = self.make()

    def make(self) -> runtime.StandingTracker:
        n = {"i": 0}

        def new_id() -> str:
            n["i"] += 1
            return f"s-{n['i']}"

        tr = runtime.StandingTracker(
            _settings(self.tmp_path), db_path=str(self.tmp_path / "sidecar.db"),
            clock=lambda: self.now, locate=locator(),
            mqtt_connected=lambda: self.mqtt, frigate_online=lambda: self.online, new_id=new_id,
        )
        tr._get_json = self.frigate.get_json  # type: ignore[method-assign]
        return tr

    def frame(self, eid: str, *, kind: str = "update", stationary: bool = True,
              box: list[float] | None = None, label: str = "car", camera: str = "cam-a") -> None:
        after = {"id": eid, "camera": camera, "label": label, "stationary": stationary,
                 "box": box if box is not None else [400, 250, 600, 350]}
        self.tracker.observe_frame({"type": kind, "before": after, "after": after})
        if kind == "end":
            self.frigate.open.pop(eid, None)
        else:  # what Frigate would list as open: normalised [x, y, w, h]
            b = after["box"]
            self.frigate.open[eid] = {
                "id": eid, "camera": camera, "label": label, "start_time": self.now - 10.0,
                "data": {"box": [b[0] / SIZE[0], b[1] / SIZE[1],
                                 (b[2] - b[0]) / SIZE[0], (b[3] - b[1]) / SIZE[1]]},
            }

    async def advance(self, seconds: float, eid: str | None = None, *, hb: float = 60.0,
                      step: float = 5.0) -> None:
        end = self.now + seconds
        next_hb = self.now
        while self.now < end:
            if eid is not None and self.now >= next_hb:
                self.frame(eid)
                next_hb += hb
            await self.tracker.step()
            self.now += step

    def rows(self) -> list[sqlite3.Row]:
        conn = db.open_sidecar(self.tmp_path / "sidecar.db")
        try:
            return conn.execute("SELECT * FROM standing_items ORDER BY id").fetchall()
        finally:
            conn.close()


async def test_frames_poll_and_persistence_end_to_end(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    await rig.tracker.start()
    rig.frame("e1", kind="new", stationary=False)
    await rig.advance(300.0, "e1")
    item = next(iter(rig.tracker.state.items.values()))
    assert item.state == "present" and (item.x_ft, item.y_ft) == (50.0, 70.0)
    assert rig.tracker.sizes["cam-a"] == SIZE and "broken" not in rig.tracker.sizes
    rows = rig.rows()
    assert len(rows) == 1 and rows[0]["state"] == "present" and rows[0]["kind"] == "vehicle"
    assert json.loads(rows[0]["sources"]) == {"e1": "open"}
    assert json.loads(rows[0]["cameras"]) == ["cam-a"]
    assert rig.frigate.calls.count("/api/config") == 1
    assert rig.frigate.calls.count("/api/events") >= 4  # polled about once a minute


async def test_restart_round_trip_keeps_since_and_reattaches(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    await rig.tracker.start()
    rig.frame("e1", kind="new", stationary=False)
    await rig.advance(300.0, "e1")
    before = next(iter(rig.tracker.state.items.values()))
    await rig.tracker.aclose()

    rig.now += 4000.0  # sidecar was down a while
    again = rig.make()
    await again.start()
    loaded = next(iter(again.state.items.values()))
    # The whole row round-trips; a confirmation is persisted at most every 2 min.
    assert 0 <= before.last_confirmed - loaded.last_confirmed < 120.0
    assert replace(loaded, last_confirmed=before.last_confirmed) == before
    assert again.state.sources == {}  # nothing held in memory but the item
    rig.tracker = again
    await again.step()  # health, one poll: e1 is still open in Frigate
    assert again.state.items[loaded.id].state == "present"
    assert again.state.items[loaded.id].since == before.since
    assert again.state.items[loaded.id].last_confirmed == rig.now


async def test_restart_with_nothing_open_holds_the_item(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    await rig.tracker.start()
    rig.frame("e1", kind="new", stationary=False)
    await rig.advance(300.0, "e1")
    await rig.tracker.aclose()
    again = rig.make()
    await again.start()
    rig.frigate.open.clear()
    await again.step()
    assert next(iter(again.state.items.values())).state == "unconfirmed"


async def test_poll_failure_is_stale_not_departure(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    await rig.tracker.start()
    rig.frame("e1", kind="new", stationary=False)
    await rig.advance(300.0, "e1")
    rig.frigate.fail = True
    await rig.advance(900.0)  # Frigate unreachable for 15 minutes, no frames
    item = next(iter(rig.tracker.state.items.values()))
    assert item.state == "present"
    assert not rig.tracker.state.healthy


async def test_poll_deadline_does_not_park_the_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "HTTP_DEADLINE_S", 0.05)
    rig = Rig(tmp_path)

    async def hang(path: str, params: dict[str, Any] | None = None) -> Any:
        client = SimpleNamespace(get=lambda *_a, **_k: asyncio.sleep(3600))
        rig.tracker._client = client  # type: ignore[assignment]
        return await runtime.StandingTracker._get_json(rig.tracker, path, params)

    rig.tracker._get_json = hang  # type: ignore[method-assign]
    await asyncio.wait_for(rig.tracker.step(), 5.0)
    assert not rig.tracker.state.healthy


async def test_pixel_box_without_a_known_size_is_dropped_and_size_is_asked_for(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    await rig.tracker.start()
    rig.frame("e1", kind="new")
    src = rig.tracker.state.sources["e1"]
    assert src.foot is None and rig.tracker._need_sizes
    await rig.tracker.refresh_sizes()
    rig.frame("e1")
    assert src.foot == pytest.approx((0.5, 0.7))
    assert not rig.tracker._need_sizes


def test_box_normalisers() -> None:
    px = runtime.normalise_pixel_box([100, 50, 300, 150], (1000, 500))
    assert px is not None and (px.x0, px.y0, px.x1, px.y1) == pytest.approx((0.1, 0.1, 0.3, 0.3))
    assert runtime.normalise_pixel_box([100, 50, 300, 150], None) is None
    assert runtime.normalise_pixel_box([300, 50, 100, 150], (1000, 500)) is None
    assert runtime.normalise_pixel_box("x", (1000, 500)) is None
    assert runtime.normalise_pixel_box([100, 50, 3000, 150], (1000, 500)) is None
    api = runtime.normalise_api_box([0.1, 0.2, 0.3, 0.4])
    assert api is not None
    assert (api.x0, api.y0, api.x1, api.y1) == pytest.approx((0.1, 0.2, 0.4, 0.6))
    assert runtime.normalise_api_box([100, 50, 300, 150]) is None  # pixels: wrong units


async def test_non_vehicle_and_garbage_frames_are_ignored(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    await rig.tracker.start()
    rig.frame("p1", label="person")
    rig.tracker.observe_frame({"type": "update", "after": "nope"})
    rig.tracker.observe_frame({"type": "bogus", "after": {"id": "x", "camera": "c"}})
    rig.tracker.observe_frame({})
    assert rig.tracker.state.sources == {}


async def test_loop_survives_a_failing_step_and_stops_on_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(runtime, "TICK_S", 0.01)
    rig = Rig(tmp_path)
    calls = {"n": 0}
    real = rig.tracker.step

    async def flaky() -> None:
        calls["n"] += 1
        if calls["n"] <= 3:
            raise RuntimeError("boom")
        await real()

    rig.tracker.step = flaky  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR, logger="marcellus.standing.runtime"):
        task = asyncio.create_task(runtime.run(rig.tracker))
        await asyncio.sleep(0.2)
        assert calls["n"] > 3 and not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    # One distinct error, logged once inside the minute.
    assert len([r for r in caplog.records if "step failed" in r.getMessage()]) == 1


async def test_one_failing_part_does_not_skip_the_others(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    await rig.tracker.start()

    async def bad() -> None:
        raise RuntimeError("poll exploded")

    rig.tracker._step_poll = bad  # type: ignore[method-assign]
    rig.frame("e1", kind="new", stationary=False)
    await rig.tracker.step()  # tick and flush still ran, nothing raised


async def test_locked_database_is_retried_not_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path)
    await rig.tracker.start()
    rig.frame("e1", kind="new", stationary=False)
    await rig.advance(200.0, "e1")
    assert rig.tracker.state.items
    rig.tracker._pending.update({i.id: i for i in rig.tracker.state.items.values()})
    real = store.upsert_many
    monkeypatch.setattr(
        store, "upsert_many",
        lambda *_a, **_k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
    )
    await rig.tracker.flush()
    assert rig.tracker._pending  # kept for the next tick
    monkeypatch.setattr(store, "upsert_many", real)
    await rig.tracker.flush()
    assert not rig.tracker._pending and len(rig.rows()) == 1


async def test_prune_drops_only_old_gone_rows(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    now = rig.now

    def row(i: str, state: str, ended: float | None) -> Item:
        return Item(i, "vehicle", "car", state, 1.0, 2.0, 0.0, 3.0, now - 9e6, now - 9e6,
                    ended_at=ended, end_reason="left" if ended else None)

    conn = db.open_sidecar(tmp_path / "sidecar.db")
    store.upsert_many(conn, [
        row("old", "gone", now - 31 * 86400), row("new", "gone", now - 29 * 86400),
        row("live", "unconfirmed", None),
    ])
    conn.close()
    await rig.tracker.prune()
    assert [r["id"] for r in rig.rows()] == ["live", "new"]
    await rig.tracker.prune()  # once a day: nothing more is attempted before then
    assert rig.tracker._next_prune == now + runtime.PRUNE_EVERY_S


async def test_transition_lines_are_logged_without_coordinates(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rig = Rig(tmp_path)
    await rig.tracker.start()
    rig.frame("e1", kind="new", stationary=False)
    with caplog.at_level(logging.INFO, logger="marcellus.standing.runtime"):
        await rig.advance(250.0, "e1")
        rig.frame("e1", kind="end")
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("standing: s-")]
    assert lines == [
        "standing: s-1 vehicle new->present reason=parked place=- sources=1",
        "standing: s-1 vehicle present->unconfirmed reason=held place=- sources=0",
    ]


# ---- start-up must finish before anything is processed -----------------------------


async def test_failed_start_drops_frames_retries_and_then_reattaches_by_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path)
    conn = db.open_sidecar(tmp_path / "sidecar.db")
    stored = Item("s-old", "vehicle", "car", "present", 50.0, 70.0, 0.0, 3.0, 100.0, 900.0,
                  cameras=["cam-a"], sources={"e1": "open"})
    store.upsert_many(conn, [stored])
    conn.close()
    real = store.load_live
    boom = {"n": 2}

    def flaky(conn: sqlite3.Connection) -> list[Item]:
        if boom["n"] > 0:
            boom["n"] -= 1
            raise sqlite3.OperationalError("database is locked")
        return real(conn)

    monkeypatch.setattr(store, "load_live", flaky)
    rig.frame("e1", kind="new", stationary=False)  # before the load: dropped
    assert rig.tracker.state.sources == {}
    await rig.tracker.step()  # attempt 1 fails
    assert not rig.tracker.started and rig.frigate.calls == []  # nothing else ran
    rig.frame("e1")
    assert rig.tracker.state.sources == {} and rig.tracker.state.items == {}
    await rig.tracker.step()  # inside the backoff: not even tried
    assert boom["n"] == 1
    rig.now += runtime.START_BACKOFF_S + 1
    await rig.tracker.step()  # attempt 2 fails, backoff doubled
    assert boom["n"] == 0 and not rig.tracker.started
    rig.now += runtime.START_BACKOFF_S + 1
    await rig.tracker.step()  # still inside the doubled backoff
    assert not rig.tracker.started
    rig.now += runtime.START_BACKOFF_S * 2
    await rig.tracker.step()  # attempt 3 succeeds and the rest of the step runs
    assert rig.tracker.started and "/api/events" in rig.frigate.calls
    rig.frame("e1")
    st = rig.tracker.state
    assert list(st.items) == ["s-old"] and st.sources["e1"].item_id == "s-old"  # no new id


def test_standing_runtime_is_not_imported_when_standing_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from fastapi.testclient import TestClient

    from marcellus.server import create_app

    monkeypatch.setitem(sys.modules, "marcellus.standing.runtime", None)  # an import would fail
    settings = _app_settings(tmp_path, standing=False, push=True)
    with TestClient(create_app(settings)) as client:
        assert client.get("/healthz").status_code in (200, 503)


# ---- inert by default -------------------------------------------------------------------


def test_disabled_creates_nothing(tmp_path: Path) -> None:
    sub = SimpleNamespace(connected=True, frigate_online=True)
    assert runtime.create(Settings(), sub) is None
    assert runtime.create(_settings(tmp_path, standing=False), sub) is None
    # site_model off, standing on: still nothing.
    off = Settings(site_model=SiteModelSection(standing=StandingSection(enabled=True)))
    assert runtime.create(off, sub) is None
    # no pack path: nothing to place with, so nothing starts.
    assert runtime.create(_settings(tmp_path, pack=""), sub) is None
    assert runtime.create(_settings(tmp_path), sub) is not None


def test_defaults_are_off_and_serve_is_unused() -> None:
    s = Settings().site_model.standing
    assert (s.enabled, s.serve, s.poll_s, s.confirm_window_s) == (False, False, 60.0, 150.0)
    assert (s.vehicle.park_min_s, s.vehicle.merge_ft, s.vehicle.unconfirmed_max_h) == (120, 6, 12)
    assert (s.vehicle.leave_window_s, s.vehicle.leave_move_frac) == (300, 0.15)
    assert (s.package.merge_ft, s.package.merge_window_s) == (6, 120)
    assert (s.package.unconfirmed_after_s, s.package.max_age_h) == (600, 48)


def test_config_block_loads_from_yaml_shape() -> None:
    s = Settings(site_model={"enabled": True, "standing": {"enabled": True, "poll_s": 30,
                                                           "vehicle": {"park_min_s": 90}}})
    assert s.site_model.standing.poll_s == 30
    assert s.site_model.standing.vehicle.park_min_s == 90
    assert s.site_model.standing.vehicle.merge_ft == 6


async def test_disabled_subscriber_is_untouched_and_writes_nothing(tmp_path: Path) -> None:
    from marcellus.push.engine import PushEngine
    from marcellus.push.transport import LogTransport

    engine = PushEngine(db_path=str(tmp_path / "sidecar.db"), transport=LogTransport(),
                        server_id="s1")
    # dwell_source="reviews": the events topic is subscribed only on behalf of standing.
    sub = MqttReviewSubscriber(PushSection(dwell_source="reviews"), engine,
                               frigate_base_url="http://frigate.test:5000")
    assert sub.standing is None
    topics: list[str] = []
    client = sub.build_client()
    client.on_connect(SimpleNamespace(subscribe=topics.append), None, None, 0)  # type: ignore[misc,arg-type]
    assert "frigate/events" not in topics
    sub._loop = asyncio.get_running_loop()
    payload = {"type": "update", "after": {"id": "e1", "camera": "cam-a", "label": "car",
                                           "stationary": True, "box": [1, 2, 3, 4]}}
    sub._handle_events_message(json.dumps(payload).encode())
    sub.start_consumer()
    await asyncio.sleep(0.05)
    sub.stop()
    conn = db.open_sidecar(tmp_path / "sidecar.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM standing_items").fetchone()[0] == 0
    finally:
        conn.close()


def _app_settings(tmp_path: Path, *, standing: bool, push: bool = False) -> Settings:
    from marcellus.config import FrigateSection, SidecarSection

    return Settings(
        frigate=FrigateSection(base_url="http://frigate.test:5000", db_path=tmp_path / "f.db"),
        sidecar=SidecarSection(db_path=tmp_path / "sidecar.db", bind_port=5001,
                               require_frigate_auth=False),
        push=PushSection(enabled=push, push_settings_path=str(tmp_path / "push_settings.json")),
        site_model=SiteModelSection(
            enabled=True, pack_path=str(tmp_path / "pack.json"),
            standing=StandingSection(enabled=standing),
        ),
    )


def test_app_with_standing_off_starts_no_tracker_and_writes_no_rows(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from marcellus.server import create_app

    app = create_app(_app_settings(tmp_path, standing=False))
    with TestClient(app):
        assert not hasattr(app.state, "standing")
    conn = db.open_sidecar(tmp_path / "sidecar.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM standing_items").fetchone()[0] == 0
    finally:
        conn.close()


def test_app_with_standing_on_but_push_off_warns_and_stays_off(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from fastapi.testclient import TestClient

    from marcellus.server import create_app

    app = create_app(_app_settings(tmp_path, standing=True, push=False))
    with caplog.at_level(logging.WARNING), TestClient(app):
        assert not hasattr(app.state, "standing")
    assert "standing tracking is off" in caplog.text


async def test_enabled_subscriber_subscribes_to_events_and_feeds_the_tracker(
    tmp_path: Path,
) -> None:
    from marcellus.push.engine import PushEngine
    from marcellus.push.transport import LogTransport

    engine = PushEngine(db_path=str(tmp_path / "sidecar.db"), transport=LogTransport(),
                        server_id="s1")
    sub = MqttReviewSubscriber(PushSection(dwell_source="reviews"), engine,
                               frigate_base_url="http://frigate.test:5000")
    rig = Rig(tmp_path)
    await rig.tracker.start()
    rig.tracker.sizes["cam-a"] = SIZE
    sub.standing = rig.tracker
    topics: list[str] = []
    sub.build_client().on_connect(  # type: ignore[misc]
        SimpleNamespace(subscribe=topics.append), None, None, 0
    )
    assert "frigate/events" in topics
    sub._loop = asyncio.get_running_loop()
    payload = {"type": "update", "after": {"id": "e1", "camera": "cam-a", "label": "car",
                                           "stationary": True, "box": [400, 250, 600, 350]}}
    sub._handle_events_message(json.dumps(payload).encode())
    sub.start_consumer()
    await asyncio.sleep(0.05)
    sub.stop()
    assert "e1" in rig.tracker.state.sources


# ---- places on a real (synthetic) pack ---------------------------------------------------------


def _pack_file(tmp_path: Path, places: list[dict[str, Any]] | None) -> Path:
    data = build_pack_dict()
    if places is not None:
        data["places"] = places
    path = tmp_path / "pack.json"
    path.write_text(json.dumps(data))
    return path


def test_locator_snaps_to_place_or_keeps_its_own_point(tmp_path: Path) -> None:
    plain = _pack_file(tmp_path, None)
    site_pack.configure(True, str(plain))
    try:
        free = runtime.make_locator()("cam_a", 0.5, 0.75)
        assert free is not None and free.place_id is None
        assert free.heading_deg is None and free.length_ft is None and free.width_ft is None
        assert free.radius_ft > 1.0  # base + a share of the range
        near = {"id": "bay-1", "kind": "parking", "x_ft": free.x_ft + 1.0, "y_ft": free.y_ft,
                "heading_deg": 90.0, "length_ft": 15.0, "width_ft": 6.0, "radius_ft": 4.0}
        far = {"id": "bay-2", "kind": "parking", "x_ft": free.x_ft + 30.0, "y_ft": free.y_ft,
               "heading_deg": 0.0, "length_ft": 15.0, "width_ft": 6.0, "radius_ft": 4.0}
        door = {"id": "door-1", "kind": "door", "x_ft": free.x_ft, "y_ft": free.y_ft,
                "radius_ft": 4.0}
        path = _pack_file(tmp_path, [far, door, near])
        site_pack.configure(True, str(path))
        snapped = runtime.make_locator()("cam_a", 0.5, 0.75)
        assert snapped is not None and snapped.place_id == "bay-1"  # a door never takes a car
        assert (snapped.x_ft, snapped.y_ft) == (free.x_ft + 1.0, free.y_ft)
        assert (snapped.heading_deg, snapped.length_ft, snapped.width_ft) == (90.0, 15.0, 6.0)
        # A camera the pack does not know, or a foot below the frame: no placement.
        assert runtime.make_locator()("cam-unknown", 0.5, 0.75) is None
        assert runtime.make_locator()("cam_a", 0.5, 0.995) is None
    finally:
        site_pack.reset_for_tests()
