"""Routing by where the subject is now, and a shared card that does not flip."""

from __future__ import annotations

from pathlib import Path

import pytest

from marcellus import db
from marcellus.config import PushSection
from marcellus.push import decision_trace, policy_settings
from marcellus.push.delivery_wire import handle_delivery_event, handle_delivery_resolve
from marcellus.push.engine import PushEngine
from marcellus.push.models import Device, ReviewEvent
from marcellus.push.transport import LogTransport

T0 = 1_796_000_000.0


def _device() -> Device:
    return Device(
        apns_token="tok1", device_id="d_tok1", bundle_id="com.example.Elsinore",
        environment="sandbox", min_severity="detection",
    )


def _apply() -> None:
    settings = policy_settings.default_settings()
    settings["zone_classes"] = {"parking": "yard", "charger": "off_limits"}
    policy_settings.apply_settings(settings)


def _review(camera: str, track: str, zones: tuple[str, ...]) -> ReviewEvent:
    return ReviewEvent(
        review_id=f"r-{camera}", camera=camera, severity="alert", labels=("person",),
        track_ids=(track,), zones=zones,
    )


class _Run:
    def __init__(self, path: Path) -> None:
        _apply()
        self.conn = db.open_sidecar(path)
        self.transport = LogTransport()
        self.engine = PushEngine(db_path=str(path), transport=self.transport, server_id="s")
        self.config = PushSection(delivery_enabled=True)
        self.devices = [_device()]

    def at(self, camera: str, track: str, zones: tuple[str, ...]) -> None:
        """What the object stream last said about where the track is."""
        self.engine._zones_now[(camera, track)] = zones

    async def review(self, camera: str, track: str, zones: tuple[str, ...], at: float) -> None:
        await handle_delivery_event(
            _review(camera, track, zones), conn=self.conn, devices=self.devices,
            transport=self.transport, config=self.config, engine=self.engine, now=T0 + at,
        )

    def card(self, key: str):
        return self.conn.execute(
            "SELECT level, peak_level FROM push_cards WHERE card_key = ?", (key,)
        ).fetchone()

    def banners(self) -> int:
        return sum(
            1 for s in self.transport.sent
            if not s.get("live_activity")
            and s["payload"]["aps"].get("interruption-level") == "time-sensitive"
        )


@pytest.mark.asyncio
async def test_a_brush_past_does_not_stay_urgent(sidecar_db_path: Path) -> None:
    """The review's zone list keeps `charger` for the whole visit; the
    subject left it after a moment."""
    run = _Run(sidecar_db_path)
    key = "cam-a:person:trk1"
    try:
        run.at("cam-a", "trk1", ("parking",))
        await run.review("cam-a", "trk1", ("parking",), 0)
        assert run.card(key)["level"] == "quiet"

        run.at("cam-a", "trk1", ("parking", "charger"))
        await run.review("cam-a", "trk1", ("parking", "charger"), 3)
        assert run.card(key)["level"] == "urgent"
        assert run.banners() == 1

        # Out of the charger zone again; Frigate's list still names it.
        run.at("cam-a", "trk1", ("parking",))
        await run.review("cam-a", "trk1", ("parking", "charger"), 30)
        row = run.card(key)
        assert (row["level"], row["peak_level"]) == ("quiet", "urgent")
        assert run.banners() == 1  # lowered silently

        newest = decision_trace.recent(run.conn)[0]
        assert newest["mutation"] == "deescalate"
        assert newest["zones"] == ["parking", "charger"]  # accumulated
        assert newest["zones_current"] == ["parking"]  # routed on
    finally:
        run.conn.close()


@pytest.mark.asyncio
async def test_falls_back_to_the_review_zones_until_the_object_stream_reports(
    sidecar_db_path: Path,
) -> None:
    run = _Run(sidecar_db_path)
    try:
        await run.review("cam-a", "trk1", ("parking", "charger"), 0)
        assert run.card("cam-a:person:trk1")["level"] == "urgent"
    finally:
        run.conn.close()


@pytest.mark.asyncio
async def test_two_cameras_on_one_card_send_one_urgent_banner(sidecar_db_path: Path) -> None:
    """The 2026-12-02 18:52:45 burst: alley-wide saw the person in the
    off-limits zone, stairway-wide did not, both fed one card, and each
    alternation back to Urgent sent a time-sensitive push -- four in seven
    seconds. The card now holds Urgent while a contributor supports it."""
    run = _Run(sidecar_db_path)
    key = "stairway-wide:person:trkS"
    try:
        run.at("stairway-wide", "trkS", ("parking",))
        run.at("alley-wide", "trkA", ("parking", "charger"))
        await run.review("stairway-wide", "trkS", ("parking",), 0)
        # alley-wide's track merges onto the same card (shared zone, <15 s).
        for at, (camera, track, zones) in enumerate(
            [
                ("alley-wide", "trkA", ("parking", "charger")),
                ("stairway-wide", "trkS", ("parking",)),
                ("alley-wide", "trkA", ("parking", "charger")),
                ("stairway-wide", "trkS", ("parking",)),
                ("alley-wide", "trkA", ("parking", "charger")),
                ("stairway-wide", "trkS", ("parking",)),
                ("alley-wide", "trkA", ("parking", "charger")),
            ],
            start=1,
        ):
            await run.review(camera, track, zones, float(at))
        assert [r["card_key"] for r in run.conn.execute("SELECT card_key FROM push_cards")] == [key]
        assert run.card(key)["level"] == "urgent"
        assert run.banners() == 1
        mutations = [d["mutation"] for d in decision_trace.recent(run.conn)]
        assert mutations.count("escalate") == 1 and "deescalate" not in mutations

        # Once the camera that saw the zone is gone, the card may come down.
        await handle_delivery_resolve(
            "alley-wide", "trkA", conn=run.conn, devices=run.devices,
            transport=run.transport, config=run.config, now=T0 + 9,
        )
        await run.review("stairway-wide", "trkS", ("parking",), 10)
        assert run.card(key)["level"] == "quiet"
        assert run.banners() == 1
    finally:
        run.conn.close()
