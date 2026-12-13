"""Re-entry coalescing: a new Frigate track on the same camera, for the same
kind of subject, shortly after a delivered story reuses that story's card."""

from __future__ import annotations

from pathlib import Path

import pytest

from marcellus import db
from marcellus.config import PushSection
from marcellus.push import policy_settings
from marcellus.push.delivery_wire import handle_delivery_event, handle_delivery_resolve
from marcellus.push.models import Device, ReviewEvent
from marcellus.push.transport import LogTransport

T0 = 1_796_000_000.0


def _device(la: bool = False) -> Device:
    return Device(
        apns_token="tok1", device_id="d_tok1", bundle_id="com.example.Elsinore",
        environment="sandbox", min_severity="detection",
        push_to_start_token="pts" if la else None, la_capable=la,
    )


def _apply() -> None:
    settings = policy_settings.default_settings()
    settings["zone_classes"] = {
        "garden": "yard", "lawn": "yard", "pool": "off_limits", "road": "street",
    }
    policy_settings.apply_settings(settings)


def _event(track: str, zone: str = "garden", label: str = "cat", camera: str = "yard-cam"):
    return ReviewEvent(
        review_id=f"r-{track}", camera=camera, severity="alert", labels=(label,),
        track_ids=(track,), zones=(zone,),
    )


class _Run:
    def __init__(self, path: Path, **config: float) -> None:
        self.conn = db.open_sidecar(path)
        self.transport = LogTransport()
        self.config = PushSection(delivery_enabled=True, **config)
        self.devices = [_device()]

    async def see(self, event: ReviewEvent, at: float) -> None:
        await handle_delivery_event(
            event, conn=self.conn, devices=self.devices, transport=self.transport,
            config=self.config, now=T0 + at,
        )

    async def gone(self, track: str, at: float, camera: str = "yard-cam") -> int:
        return await handle_delivery_resolve(
            camera, track, conn=self.conn, devices=self.devices,
            transport=self.transport, config=self.config, now=T0 + at,
        )

    def cards(self) -> list[dict]:
        return [s["payload"] for s in self.transport.sent if not s.get("live_activity")]

    def rows(self) -> list[tuple[str, int, int]]:
        return [
            (r["card_key"], r["resolved"], r["closed"])
            for r in self.conn.execute(
                "SELECT card_key, resolved, closed FROM push_cards ORDER BY created_at"
            )
        ]


@pytest.mark.asyncio
async def test_a_new_track_reopens_the_resolved_card(sidecar_db_path: Path) -> None:
    _apply()
    run = _Run(sidecar_db_path)
    try:
        await run.see(_event("trkA"), 0)
        await run.gone("trkA", 30)
        await run.see(_event("trkB"), 60)  # same cat, new Frigate id
        key = "yard-cam:animal:trkA"
        assert run.rows() == [(key, 0, 0)]
        # One collapse id throughout; the re-entry is a passive enrich.
        assert {c["card_key"] for c in run.cards()} == {key}
        assert [c["mutation"] for c in run.cards()] == ["create", "resolve", "enrich"]
        assert run.cards()[-1]["aps"]["interruption-level"] == "passive"
        assert "sound" not in run.cards()[-1]["aps"]

        # The reopening track now keeps the card open: its end resolves it,
        # with the duration of the whole visit.
        assert await run.gone("trkB", 100) == 1
        assert run.rows() == [(key, 1, 1)]
        last = run.cards()[-1]
        assert (last["mutation"], last["card_key"]) == ("resolve", key)
        assert last["aps"]["alert"]["body"].startswith("Left from the Garden after 1 min")
    finally:
        run.conn.close()


@pytest.mark.asyncio
async def test_a_second_track_beside_a_live_one_is_its_own_story(sidecar_db_path: Path) -> None:
    """Only a resolved card is reopened: a new track while the first is still
    there is more likely a second subject."""
    _apply()
    run = _Run(sidecar_db_path)
    try:
        await run.see(_event("trkA", zone="garden"), 0)
        await run.see(_event("trkB", zone="lawn"), 20)
        assert [r[0] for r in run.rows()] == ["yard-cam:animal:trkA", "yard-cam:animal:trkB"]
    finally:
        run.conn.close()


@pytest.mark.asyncio
async def test_re_entry_sounds_only_when_the_level_rises(sidecar_db_path: Path) -> None:
    _apply()
    run = _Run(sidecar_db_path)
    try:
        await run.see(_event("trkA", label="person"), 0)  # yard: Glance fallback row
        await run.gone("trkA", 10)
        await run.see(_event("trkB", zone="pool", label="person"), 30)  # off limits: Urgent
        escalate = run.cards()[-1]
        assert escalate["mutation"] == "escalate"
        assert escalate["card_key"] == "yard-cam:person:trkA"
        assert escalate["level"] == "urgent"
    finally:
        run.conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second", "at", "config"),
    [
        (_event("trkB"), 200, {}),  # outside the window
        (_event("trkB", camera="other-cam"), 60, {}),  # another camera
        (_event("trkB", label="person"), 60, {}),  # another kind of subject
        (_event("trkB"), 60, {"delivery_reentry_window_s": 0.0}),  # switched off
    ],
)
async def test_what_does_not_coalesce(
    sidecar_db_path: Path, second: ReviewEvent, at: float, config: dict
) -> None:
    _apply()
    run = _Run(sidecar_db_path, **config)
    try:
        await run.see(_event("trkA"), 0)
        await run.gone("trkA", 30)
        await run.see(second, at)
        assert len(run.rows()) == 2
    finally:
        run.conn.close()


@pytest.mark.asyncio
async def test_an_ignored_story_is_never_reused(sidecar_db_path: Path) -> None:
    """An Ignore card has no row to reuse, and reusing it would hide the
    second track's decision from Recent Decisions."""
    _apply()
    run = _Run(sidecar_db_path)
    try:
        await run.see(_event("trkA", zone="road", label="person"), 0)
        await run.gone("trkA", 10)
        await run.see(_event("trkB", zone="road", label="person"), 30)
        assert len(run.rows()) == 2
        assert run.cards() == []
    finally:
        run.conn.close()


@pytest.mark.asyncio
async def test_reopened_card_names_the_track_the_visit_began_with(
    sidecar_db_path: Path,
) -> None:
    """A tap lands on the start of the visit: every mutation carries the
    founding track as `first_event_id` and the visit's start as `started_ts`,
    while `event_id` follows the track the mutation is about."""
    _apply()
    run = _Run(sidecar_db_path)
    first, again = f"{T0:.1f}-first1", f"{T0 + 60:.1f}-again2"
    try:
        await run.see(_event(first), 2)
        await run.gone(first, 30)
        await run.see(_event(again), 62)
        await run.gone(again, 90)
    finally:
        run.conn.close()
    cards = run.cards()
    assert [c["mutation"] for c in cards] == ["create", "resolve", "enrich", "resolve"]
    assert {c["first_event_id"] for c in cards} == {first}
    assert {c["started_ts"] for c in cards} == {T0}
    assert cards[-1]["event_id"] == again
    assert cards[-1]["duration_s"] == 90.0
    assert cards[-1]["aps"]["alert"]["body"].startswith("Left from the Garden after 1 min")
