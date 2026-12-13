"""The resolve push: real duration copy, a complete row built from the stored
card, no row created by a resolve, and brief Quiet visits removed."""

from __future__ import annotations

from pathlib import Path

import pytest

from marcellus import db
from marcellus.config import PushSection
from marcellus.push import policy_settings
from marcellus.push.delivery_wire import (
    _visit_started,
    handle_delivery_event,
    handle_delivery_resolve,
)
from marcellus.push.engine import PushEngine
from marcellus.push.models import Device, ReviewEvent
from marcellus.push.transport import LogTransport

BASE = "http://sidecar.test:5001"
T0 = 1_796_000_000.0


def _device(token: str = "tok1") -> Device:
    return Device(
        apns_token=token, device_id=f"d_{token}", bundle_id="com.example.Elsinore",
        environment="sandbox", min_severity="detection",
    )


def _apply(**overrides: dict) -> None:
    settings = policy_settings.default_settings()
    settings["zone_classes"] = {"garden": "yard", "pool": "off_limits"}
    settings["zone_overrides"] = overrides
    policy_settings.apply_settings(settings)


def _event(label: str, zone: str, track: str) -> ReviewEvent:
    return ReviewEvent(
        review_id="r1", camera="back-yard", severity="alert", labels=(label,),
        track_ids=(track,), zones=(zone,),
    )


def _cards(transport: LogTransport) -> list[dict]:
    return [s["payload"] for s in transport.sent if not s.get("live_activity")]


@pytest.mark.parametrize(
    ("duration", "text"),
    [
        (None, "Brief visit"),
        (0.0, "Brief visit"),
        (4.0, "Brief visit"),
        (40.0, "Left after 40 s"),
        (300.0, "Left after 5 min"),
        (3700.0, "Left after 1 hr 1 min"),
    ],
)
def test_resolve_copy_states_a_real_duration(duration: float | None, text: str) -> None:
    from marcellus.push import wording

    body = wording.ending_body(
        wording.Scene("person", ("person",)), lambda z: None, duration_s=duration,
    )
    assert body == text
    assert "just now" not in body


def test_visit_start_prefers_frigates_own_start_when_sane() -> None:
    assert _visit_started(f"{T0 - 9.5}-abc123", T0) == T0 - 9.5
    assert _visit_started("trk1", T0) == T0  # no epoch in the id
    assert _visit_started(f"{T0 + 5}-abc123", T0) == T0  # starts after the card
    assert _visit_started(f"{T0 - 90000}-abc123", T0) == T0  # absurdly early


@pytest.mark.asyncio
async def test_resolve_row_keeps_what_the_row_it_replaces_said(sidecar_db_path: Path) -> None:
    _apply()
    conn = db.open_sidecar(sidecar_db_path)
    transport = LogTransport()
    engine = PushEngine(db_path=str(sidecar_db_path), transport=transport, server_id="s_test")
    config = PushSection(delivery_enabled=True, external_base_url=BASE)
    device = _device()
    track = f"{T0 - 9.5}-abc123"
    try:
        await handle_delivery_event(
            _event("cat", "garden", track), conn=conn, devices=[device],
            transport=transport, config=config, engine=engine, now=T0,
        )
        await handle_delivery_resolve(
            "back-yard", track, conn=conn, devices=[device], transport=transport,
            config=config, engine=engine, now=T0 + 40.0,
        )
        create, resolve = _cards(transport)
        assert (create["mutation"], resolve["mutation"]) == ("create", "resolve")
        # Same title, same group: the resolve replaces the row in place.
        assert resolve["aps"]["alert"]["title"] == create["aps"]["alert"]["title"]
        assert "Garden" in resolve["aps"]["alert"]["title"]
        assert resolve["aps"]["thread-id"] == create["aps"]["thread-id"]
        assert resolve["aps"]["alert"]["body"].startswith("Left from the Garden after 49 s")
        assert resolve["zone_name"] == "garden"
        assert resolve["label"] == "cat"
        assert resolve["place_class"] == create["place_class"]
        assert resolve["duration_s"] == 49.5
        assert resolve["started_ts"] == T0 - 9.5
        assert resolve["ended_ts"] == T0 + 40.0
        assert resolve["media"].startswith(f"{BASE}/v1/push/thumbnail/h_")
        assert resolve["media"] != create["media"]  # a fresh fetch of the final snapshot
        assert resolve["ephemeral"] is False  # a 49 s Quiet visit keeps its row
        # The stored context survives the resolve too.
        row = conn.execute("SELECT zone_name, label FROM push_cards").fetchone()
        assert (row["zone_name"], row["label"]) == ("garden", "cat")
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_resolve_without_an_engine_reuses_the_cards_picture(sidecar_db_path: Path) -> None:
    _apply()
    conn = db.open_sidecar(sidecar_db_path)
    transport = LogTransport()
    engine = PushEngine(db_path=str(sidecar_db_path), transport=transport, server_id="s_test")
    config = PushSection(delivery_enabled=True, external_base_url=BASE)
    try:
        await handle_delivery_event(
            _event("cat", "garden", "trk1"), conn=conn, devices=[_device()],
            transport=transport, config=config, engine=engine, now=T0,
        )
        await handle_delivery_resolve(
            "back-yard", "trk1", conn=conn, devices=[_device()], transport=transport,
            config=config, now=T0 + 40.0,
        )
        create, resolve = _cards(transport)
        assert resolve["media"] == create["media"]
    finally:
        conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "zone", "threshold", "ephemeral"),
    [
        ("cat", "garden", 20.0, True),  # Quiet, gone in 10 s: row removed
        ("cat", "garden", 0.0, False),  # threshold off: every Quiet row kept
        ("person", "pool", 20.0, False),  # Urgent is never removed
    ],
)
async def test_brief_quiet_visit_resolves_ephemeral(
    sidecar_db_path: Path, label: str, zone: str, threshold: float, ephemeral: bool
) -> None:
    _apply()
    conn = db.open_sidecar(sidecar_db_path)
    transport = LogTransport()
    config = PushSection(delivery_enabled=True, delivery_quiet_brief_resolve_s=threshold)
    try:
        await handle_delivery_event(
            _event(label, zone, "trk1"), conn=conn, devices=[_device()],
            transport=transport, config=config, now=T0,
        )
        await handle_delivery_resolve(
            "back-yard", "trk1", conn=conn, devices=[_device()], transport=transport,
            config=config, now=T0 + 10.0,
        )
        resolve = _cards(transport)[-1]
        assert resolve["mutation"] == "resolve"
        assert resolve["ephemeral"] is ephemeral
    finally:
        conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("level", "hit"), [("log", 0), ("silent", 1), ("urgent", 1)])
async def test_only_a_delivering_zone_override_marks_the_story(
    sidecar_db_path: Path, level: str, hit: int
) -> None:
    """An override to Ignore left no row, so it must not mark the story as
    one whose resolve is kept (and, before, sent to every device)."""
    _apply(garden={"person": level})
    conn = db.open_sidecar(sidecar_db_path)
    transport = LogTransport()
    config = PushSection(delivery_enabled=True)
    try:
        await handle_delivery_event(
            _event("person", "garden", "trk1"), conn=conn, devices=[_device()],
            transport=transport, config=config, now=T0,
        )
        row = conn.execute("SELECT zone_override_hit FROM push_cards").fetchone()
        assert row["zone_override_hit"] == hit
        await handle_delivery_resolve(
            "back-yard", "trk1", conn=conn, devices=[_device()], transport=transport,
            config=config, now=T0 + 40.0,
        )
        resolves = [c for c in _cards(transport) if c["mutation"] == "resolve"]
        # A resolve never creates a row: none for the Ignore override.
        assert len(resolves) == hit
    finally:
        conn.close()
