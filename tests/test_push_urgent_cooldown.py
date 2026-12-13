"""One Urgent banner per story per device per cooldown."""

from __future__ import annotations

from pathlib import Path

import pytest

from marcellus import db
from marcellus.config import PushSection
from marcellus.push import policy_settings
from marcellus.push.delivery_wire import handle_delivery_event
from marcellus.push.models import Device, ReviewEvent
from marcellus.push.transport import LogTransport

T0 = 1_796_000_000.0


def _device(la: bool = False) -> Device:
    return Device(
        apns_token="tok1", device_id="d_tok1", bundle_id="com.example.Elsinore",
        environment="sandbox", min_severity="detection",
        push_to_start_token="pts" if la else "", la_capable=la,
    )


def _event(zone: str) -> ReviewEvent:
    return ReviewEvent(
        review_id="r1", camera="yard-cam", severity="alert", labels=("person",),
        track_ids=("trk1",), zones=(zone,),
    )


async def _flip(path: Path, device: Device, **config: float) -> LogTransport:
    """Urgent, back to Glance, Urgent again 4 s later, and once more after
    the cooldown. The last rise is at another off-limits zone: a rise that
    says exactly what the row already said is not sent at all
    (tests/test_push_one_visit_one_sound.py)."""
    settings = policy_settings.default_settings()
    settings["zone_classes"] = {"garden": "yard", "pool": "off_limits", "shed": "off_limits"}
    policy_settings.apply_settings(settings)
    conn = db.open_sidecar(path)
    transport = LogTransport()
    cfg = PushSection(delivery_enabled=True, **config)
    try:
        for zone, at in (("pool", 0), ("garden", 2), ("pool", 4), ("garden", 200), ("shed", 300)):
            await handle_delivery_event(
                _event(zone), conn=conn, devices=[device], transport=transport,
                config=cfg, now=T0 + at,
            )
    finally:
        conn.close()
    return transport


def _urgent_cards(transport: LogTransport) -> list[str]:
    return [
        s["payload"]["aps"]["interruption-level"]
        for s in transport.sent
        if not s.get("live_activity") and s["payload"]["level"] == "urgent"
        and s["payload"]["mutation"] in ("create", "escalate")
    ]


@pytest.mark.asyncio
async def test_a_repeat_rise_inside_the_cooldown_is_passive(sidecar_db_path: Path) -> None:
    transport = await _flip(sidecar_db_path, _device())
    # First banner, the repeat 4 s later demoted, a new banner after 5 min.
    assert _urgent_cards(transport) == ["time-sensitive", "passive", "time-sensitive"]


@pytest.mark.asyncio
async def test_cooldown_off_banners_every_rise(sidecar_db_path: Path) -> None:
    transport = await _flip(sidecar_db_path, _device(), delivery_urgent_banner_cooldown_s=0.0)
    assert _urgent_cards(transport) == ["time-sensitive"] * 3


@pytest.mark.asyncio
async def test_live_activity_alerts_follow_the_same_cooldown(sidecar_db_path: Path) -> None:
    """On a phone with a Live Activity the banner is the activity's alert."""
    from marcellus.push import store

    device = _device(la=True)
    settings = policy_settings.default_settings()
    settings["zone_classes"] = {"garden": "yard", "pool": "off_limits"}
    policy_settings.apply_settings(settings)
    conn = db.open_sidecar(sidecar_db_path)
    transport = LogTransport()
    cfg = PushSection(delivery_enabled=True)
    try:
        await handle_delivery_event(
            _event("garden"), conn=conn, devices=[device], transport=transport,
            config=cfg, now=T0,
        )
        row = conn.execute("SELECT activity_id FROM push_activities").fetchone()
        store.attach_activity_token(
            conn, activity_id=row["activity_id"], apns_token=device.apns_token,
            situation_id=store.DEVICE_SITUATION_ID, track_id=store.DEVICE_TRACK_ID,
            token="perAct1",
        )
        for zone, at in (("pool", 10), ("garden", 12), ("pool", 14)):
            await handle_delivery_event(
                _event(zone), conn=conn, devices=[device], transport=transport,
                config=cfg, now=T0 + at,
            )
    finally:
        conn.close()
    urgent_updates = [
        s["payload"]["aps"].get("alert") is not None
        for s in transport.sent
        if s.get("live_activity") and s["event"] == "update"
        and s["payload"]["aps"]["content-state"].get("level") == "urgent"
    ]
    assert urgent_updates == [True, False]


@pytest.mark.asyncio
async def test_a_second_camera_in_the_same_encounter_sends_no_second_banner(
    sidecar_db_path: Path,
) -> None:
    settings = policy_settings.default_settings()
    settings["zone_classes"] = {"pool": "off_limits", "deck": "off_limits"}
    policy_settings.apply_settings(settings)
    conn = db.open_sidecar(sidecar_db_path)
    transport = LogTransport()
    cfg = PushSection(delivery_enabled=True)

    def event(camera: str, track: str, zone: str) -> ReviewEvent:
        return ReviewEvent(
            review_id=f"r-{camera}", camera=camera, severity="alert", labels=("person",),
            track_ids=(track,), zones=(zone,),
        )

    try:
        for at, (camera, track, zone, encounter) in enumerate(
            [
                ("cam-a", "trkA", "pool", "enc1"),
                ("cam-b", "trkB", "deck", "enc1"),  # same person, next camera
                ("cam-c", "trkC", "pool", "enc2"),  # someone else
            ]
        ):
            await handle_delivery_event(
                event(camera, track, zone), conn=conn, devices=[_device()],
                transport=transport, config=cfg, now=T0 + 30 * at, encounter_id=encounter,
            )
    finally:
        conn.close()
    levels = {
        s["payload"]["camera"]: s["payload"]["aps"]["interruption-level"]
        for s in transport.sent
        if not s.get("live_activity") and s["payload"]["mutation"] == "create"
    }
    assert levels == {"cam-a": "time-sensitive", "cam-b": "passive", "cam-c": "time-sensitive"}
