"""The notification picture (round 4, 2026-12-12): cropped to the subject
with no box drawn, the full frame as fallback; escalate carries a picture;
the picture is of the card's own track."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from marcellus import db
from marcellus.config import PushSection
from marcellus.push import policy_settings
from marcellus.push.delivery_wire import handle_delivery_event
from marcellus.push.engine import PushEngine
from marcellus.push.models import Device, ReviewEvent
from marcellus.push.thumbnails import fetch_thumbnail
from marcellus.push.transport import LogTransport

BASE = "http://frigate.test:5000"


def _jpeg() -> bytes:
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (640, 360), (40, 80, 120)).save(out, format="JPEG")
    return out.getvalue()


async def _fetch(handler, **kw) -> tuple[bytes | None, list[str]]:  # type: ignore[no-untyped-def]
    seen: list[str] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
        jpeg = await fetch_thumbnail(
            client, frigate_base_url=BASE, camera="shed", event_id="ev1", **kw,
        )
    return jpeg, seen


@pytest.mark.asyncio
async def test_asks_for_the_crop_without_a_box_first() -> None:
    jpeg, seen = await _fetch(lambda r: httpx.Response(200, content=_jpeg()))
    assert jpeg
    assert seen == [f"{BASE}/api/events/ev1/snapshot.jpg?crop=1&bbox=0"]


@pytest.mark.asyncio
async def test_falls_back_to_the_clean_full_frame_then_latest() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "crop=1" in str(request.url):
            return httpx.Response(404)
        return httpx.Response(200, content=_jpeg())

    jpeg, seen = await _fetch(handler)
    assert jpeg
    assert seen == [
        f"{BASE}/api/events/ev1/snapshot.jpg?crop=1&bbox=0",
        f"{BASE}/api/events/ev1/snapshot.jpg?bbox=0",
    ]
    _, seen = await _fetch(lambda r: httpx.Response(404))
    assert seen[-1] == f"{BASE}/api/shed/latest.jpg"


@pytest.mark.asyncio
async def test_crop_can_be_switched_off() -> None:
    _, seen = await _fetch(lambda r: httpx.Response(200, content=_jpeg()), crop=False)
    assert seen == [f"{BASE}/api/events/ev1/snapshot.jpg?bbox=0"]


def _device() -> Device:
    return Device(
        apns_token="tok", device_id="d_tok", bundle_id="com.example.Elsinore",
        environment="sandbox", min_severity="detection", la_capable=False,
    )


@pytest.mark.asyncio
async def test_escalate_carries_a_picture_of_the_cards_own_track(
    sidecar_db_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = policy_settings.default_settings()
    settings["zone_classes"] = {"garden": "yard", "pool": "off_limits"}
    policy_settings.apply_settings(settings)
    conn = db.open_sidecar(sidecar_db_path)
    transport = LogTransport()
    engine = PushEngine(db_path=str(sidecar_db_path), transport=transport, server_id="s")
    warmed: list[str] = []

    async def fake_prewarm(handle: str, *, camera: str, event_id: str) -> bool:
        warmed.append(event_id)
        return False

    monkeypatch.setattr(engine, "prewarm_thumbnail", fake_prewarm)
    config = PushSection(delivery_enabled=True, external_base_url="https://sidecar.test")
    try:
        for i, zone in enumerate(("garden", "pool")):
            await handle_delivery_event(
                # The review's first detection is another object (trkA): the
                # card for trkB must still show trkB.
                ReviewEvent(
                    review_id="r1", camera="yard-cam", severity="alert", labels=("person",),
                    track_ids=("trkB",), zones=(zone,), event_id="trkA",
                ),
                conn=conn, devices=[_device()], transport=transport, config=config,
                engine=engine, now=1_796_000_000.0 + i * 10,
            )
    finally:
        conn.close()
    cards = [
        s["payload"] for s in transport.sent
        if not s.get("live_activity") and s["payload"]["card_key"].endswith(":trkB")
    ]
    assert [c["mutation"] for c in cards] == ["create", "escalate"]
    assert all(c.get("media", "").startswith("https://sidecar.test/v1/push/thumbnail/")
               for c in cards)
    assert cards[0]["media"] != cards[1]["media"]
    # Every picture minted was of the track its card is about.
    assert warmed and set(warmed) == {"trkB"}
