"""The decisions feed records what was actually sent: copy, collapse and
thread ids, the encounter, the delivery kind, and each device's outcome."""

from __future__ import annotations

from pathlib import Path

import pytest

from marcellus import db
from marcellus.config import PushSection
from marcellus.push import card_store, decision_trace, policy_settings
from marcellus.push.delivery import sweep_urgent_resound
from marcellus.push.delivery_wire import (
    handle_delivery_event,
    handle_delivery_resolve,
    resound_payload_for,
)
from marcellus.push.models import Device, ReviewEvent
from marcellus.push.transport import LogTransport

T0 = 1_796_000_000.0


def _device(token: str) -> Device:
    return Device(
        apns_token=token, device_id=f"d_{token}", bundle_id="com.example.Elsinore",
        environment="sandbox", min_severity="detection",
    )


def _apply(**extra: object) -> None:
    settings = policy_settings.default_settings()
    settings["zone_classes"] = {"garden": "yard", "pool": "off_limits", "road": "street"}
    settings.update(extra)
    policy_settings.apply_settings(settings)


def _event(label: str, zone: str, track: str = "trk1") -> ReviewEvent:
    return ReviewEvent(
        review_id="r1", camera="yard-cam", severity="alert", labels=(label,),
        track_ids=(track,), zones=(zone,),
    )


@pytest.mark.asyncio
async def test_create_and_resolve_rows_carry_what_was_sent(sidecar_db_path: Path) -> None:
    _apply()
    conn = db.open_sidecar(sidecar_db_path)
    transport = LogTransport()
    config = PushSection(delivery_enabled=True)
    devices = [_device("a"), _device("b")]
    try:
        await handle_delivery_event(
            _event("cat", "garden"), conn=conn, devices=devices, transport=transport,
            config=config, now=T0, encounter_id="enc123",
        )
        await handle_delivery_resolve(
            "yard-cam", "trk1", conn=conn, devices=devices, transport=transport,
            config=config, now=T0 + 40.0,
        )
        resolve, create = decision_trace.recent(conn)
        key = "yard-cam:animal:trk1"
        assert (create["mutation"], create["kind"]) == ("create", "create")
        assert create["title"] == "Cat in the Garden"
        assert create["collapse_id"] == key
        assert create["thread_id"] == "enc123"
        assert create["encounter_id"] == "enc123"
        assert create["devices"] == {"d_a": "row", "d_b": "row"}
        assert "ephemeral" not in create

        assert (resolve["mutation"], resolve["kind"]) == ("resolve", "resolve")
        assert resolve["body"].startswith("Left from the Garden after 40 s")
        assert resolve["collapse_id"] == key
        assert resolve["thread_id"] == "enc123"  # same group as the create
        assert resolve["encounter_id"] == "enc123"
        assert resolve["ephemeral"] is False
        assert resolve["sent"] == 2
        assert resolve["devices"] == {"d_a": "row", "d_b": "row"}
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_an_ignored_story_records_no_resolve_row(sidecar_db_path: Path) -> None:
    _apply()
    conn = db.open_sidecar(sidecar_db_path)
    transport = LogTransport()
    config = PushSection(delivery_enabled=True)
    try:
        await handle_delivery_event(
            _event("person", "road"), conn=conn, devices=[_device("a")],
            transport=transport, config=config, now=T0,
        )
        await handle_delivery_resolve(
            "yard-cam", "trk1", conn=conn, devices=[_device("a")], transport=transport,
            config=config, now=T0 + 40.0,
        )
        rows = decision_trace.recent(conn)
        assert [r["mutation"] for r in rows] == ["create"]
        assert rows[0]["devices"] == {"d_a": "nothing"}
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_a_re_sound_is_recorded(sidecar_db_path: Path) -> None:
    _apply()
    conn = db.open_sidecar(sidecar_db_path)
    transport = LogTransport()
    config = PushSection(delivery_enabled=True)
    devices = [_device("a")]
    try:
        await handle_delivery_event(
            _event("person", "pool"), conn=conn, devices=devices, transport=transport,
            config=config, now=T0,
        )
        conn.execute("UPDATE push_cards SET last_sound_at = ?", (T0,))
        conn.commit()
        count = await sweep_urgent_resound(
            conn, transport, devices, now=T0 + 130.0, interval_s=120.0,
            payload_for_resound=resound_payload_for,
        )
        assert count == 1
        newest = decision_trace.recent(conn)[0]
        assert (newest["mutation"], newest["kind"]) == ("resound", "resound")
        assert newest["collapse_id"] == "yard-cam:person:trk1"
        assert newest["devices"] == {"d_a": "row"}
        assert newest["sound"] is True
        # The re-sound no longer blanks the story's stored label.
        ctx = card_store.get_card_context(conn, "yard-cam:person:trk1")
        assert ctx is not None and ctx["label"] == "person"
    finally:
        conn.close()
