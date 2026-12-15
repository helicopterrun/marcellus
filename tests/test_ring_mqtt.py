"""Ring -> MQTT announcement (`unifi_protect.ring_mqtt_topic`): topic shape,
payload, off states, its own dedup window, and that `_make_on_ring` publishes
before (and independently of) the push send."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from marcellus.config import FrigateSection, Settings, SidecarSection, UnifiProtectSection
from marcellus.push import doorbell
from marcellus.push.unifi_protect import RingEvent

CAMS = {"prot-1": "doorbell"}


@pytest.fixture(autouse=True)
def _reset() -> Any:
    doorbell.reset_ring_dedup_for_tests()
    yield
    doorbell.reset_ring_dedup_for_tests()


def _msg(**kw: Any) -> tuple[str, str] | None:
    args: dict[str, Any] = {
        "protect_camera_id": "prot-1",
        "protect_event_id": "ev-1",
        "cameras": CAMS,
        "topic_prefix": "marcellus/ring",
        "ring_dedup_seconds": 20.0,
        "now": 1000.0,
    }
    args.update(kw)
    return doorbell.ring_mqtt_message(**args)


def test_topic_and_payload() -> None:
    msg = _msg(topic_prefix=" marcellus/ring/ ")
    assert msg is not None
    topic, payload = msg
    assert topic == "marcellus/ring/doorbell"
    assert json.loads(payload) == {
        "camera": "doorbell",
        "protect_camera_id": "prot-1",
        "protect_event_id": "ev-1",
        "ts": 1000.0,
    }


@pytest.mark.parametrize("prefix", ["", "  ", "/", "marcellus/#", "marcellus/+/x"])
def test_off_or_wildcard_prefix_sends_nothing(prefix: str) -> None:
    assert _msg(topic_prefix=prefix) is None


def test_unmapped_camera_sends_nothing() -> None:
    assert _msg(protect_camera_id="other") is None


def test_dedup_window() -> None:
    assert _msg(now=1000.0) is not None
    assert _msg(now=1010.0) is None  # duplicate "add" for the same press
    assert _msg(now=1021.0) is not None  # a new press after the window


def test_dedup_is_independent_of_push_send_window() -> None:
    # A push sent (arming the push window) must not swallow the announcement.
    doorbell._last_ring_sent_at["doorbell"] = 1000.0
    assert _msg(now=1001.0) is not None


class _FakeSub:
    def __init__(self, connected: bool = True) -> None:
        self.connected = connected
        self.sent: list[tuple[str, str]] = []

    def publish(self, topic: str, payload: str) -> bool:
        if not self.connected:
            return False
        self.sent.append((topic, payload))
        return True


def _app(tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path, topic: str) -> Any:
    from marcellus.server import create_app

    cfg = tmp_path / "frigate-config.yml"
    cfg.write_text("cameras: {}\n")
    settings = Settings(
        frigate=FrigateSection(
            base_url="http://frigate.test:5000", config_path=cfg, db_path=frigate_db_path
        ),
        sidecar=SidecarSection(db_path=sidecar_db_path, bind_port=5001, require_frigate_auth=False),
        unifi_protect=UnifiProtectSection(cameras=CAMS, ring_mqtt_topic=topic),
    )
    return create_app(settings)


def test_on_ring_publishes_before_push(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from marcellus.server import _make_on_ring

    app = _app(tmp_path, frigate_db_path, sidecar_db_path, "marcellus/ring")
    sub = _FakeSub()
    app.state.push_subscriber = sub
    app.state.push_transport = None
    order: list[str] = []

    async def fake_handle_ring(**kw: Any) -> doorbell.RingOutcome:
        order.append(f"push after {len(sub.sent)} publish(es)")
        return doorbell.RingOutcome(frigate_camera="doorbell", sent=0)

    monkeypatch.setattr(doorbell, "handle_ring", fake_handle_ring)
    on_ring = _make_on_ring(app)
    asyncio.run(on_ring(RingEvent(protect_camera_id="prot-1", protect_event_id="ev-9")))
    asyncio.run(on_ring(RingEvent(protect_camera_id="prot-1", protect_event_id="ev-9b")))

    assert [t for t, _ in sub.sent] == ["marcellus/ring/doorbell"]  # 2nd = duplicate
    assert json.loads(sub.sent[0][1])["protect_event_id"] == "ev-9"
    assert order == ["push after 1 publish(es)", "push after 1 publish(es)"]


def test_on_ring_push_still_runs_when_announcement_fails(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from marcellus.server import _make_on_ring

    app = _app(tmp_path, frigate_db_path, sidecar_db_path, "marcellus/ring")

    class _Boom:
        def publish(self, topic: str, payload: str) -> bool:
            raise RuntimeError("broker gone")

    app.state.push_subscriber = _Boom()
    app.state.push_transport = None
    calls: list[int] = []

    async def fake_handle_ring(**kw: Any) -> doorbell.RingOutcome:
        calls.append(1)
        return doorbell.RingOutcome(frigate_camera="doorbell", sent=0)

    monkeypatch.setattr(doorbell, "handle_ring", fake_handle_ring)
    asyncio.run(_make_on_ring(app)(RingEvent(protect_camera_id="prot-1")))
    assert calls == [1]
