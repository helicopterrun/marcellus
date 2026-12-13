"""One visit, one row, one sound (round 4, 2026-12-12).

The case to beat: on 12-10 15:15-15:25 the identical Urgent "Person near
Charger / moving fast · Shed camera" went out three times, with "leaving"
pushes between them. A mutation that would leave the row saying what it has
already said (running time aside), no louder, is not sent; de-escalates and
"leaving" updates replace the row silently."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from marcellus import db
from marcellus.config import PushSection
from marcellus.push import decision_trace, delivery_wire, ladder, policy_settings, wording
from marcellus.push.delivery_wire import handle_delivery_event
from marcellus.push.models import Device, ReviewEvent
from marcellus.push.transport import LogTransport

T0 = 1_796_000_000.0
TRACK = f"{T0 - 2}-abc"


def _device() -> Device:
    # No Live Activity: every mutation that is sent arrives as a card.
    return Device(
        apns_token="tok", device_id="d_tok", bundle_id="com.example.Elsinore",
        environment="sandbox", min_severity="detection", la_capable=False,
    )


def _event() -> ReviewEvent:
    return ReviewEvent(
        review_id="r1", camera="shed", severity="alert", labels=("person",),
        track_ids=(TRACK,), zones=("charger",),
    )


class _Script:
    """Drives the level and the action word per step, as the real ladder
    and heading would on a person running, turning back, running again."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, steps: list[tuple[str, str]]) -> None:
        self.steps = steps
        self.i = 0
        real_eval = ladder.evaluate_ladder_explained

        def fake_eval(snapshot: Any) -> Any:
            return replace(real_eval(snapshot), level=self.steps[self.i][0])

        monkeypatch.setattr(delivery_wire, "evaluate_ladder_explained", fake_eval)
        monkeypatch.setattr(wording, "action", lambda scene, display: self.steps[self.i][1])


async def _run(
    sidecar_db_path: Path, script: _Script, gap_s: float = 60.0, *, visit_rows: bool = False,
) -> list[dict]:
    settings = policy_settings.default_settings()
    settings["zone_classes"] = {"charger": "off_limits"}
    policy_settings.apply_settings(settings)
    conn = db.open_sidecar(sidecar_db_path)
    transport = LogTransport()
    try:
        for i in range(len(script.steps)):
            script.i = i
            await handle_delivery_event(
                _event(), conn=conn, devices=[_device()], transport=transport,
                config=PushSection(
                    delivery_enabled=True, delivery_urgent_banner_cooldown_s=0,
                    encounter_merge=visit_rows,
                ),
                now=T0 + i * gap_s, encounter_id="enc-1" if visit_rows else None,
            )
        script.conn_rows = decision_trace.recent(conn)  # type: ignore[attr-defined]
    finally:
        conn.close()
    return [s["payload"] for s in transport.sent if not s.get("live_activity")]


@pytest.mark.asyncio
@pytest.mark.parametrize("visit_rows", [False, True], ids=["card_rows", "visit_rows"])
async def test_the_identical_urgent_push_goes_out_once(
    sidecar_db_path: Path, monkeypatch: pytest.MonkeyPatch, visit_rows: bool,
) -> None:
    """Also with the visit owning the row (`push.encounter_merge`): the
    de-escalate is a silent replacement of the same row, never a sound."""
    script = _Script(monkeypatch, [
        ("urgent", "Running toward the house"),
        ("quiet", "Leaving toward the Alley"),
        ("urgent", "Running toward the house"),
        ("quiet", "Leaving toward the Alley"),
        ("urgent", "Running toward the house"),
    ])
    cards = await _run(sidecar_db_path, script, visit_rows=visit_rows)
    bodies = [(c["mutation"], c["aps"]["alert"]["body"]) for c in cards]
    assert bodies == [
        ("create", "Running toward the house"),
        ("deescalate", "Leaving toward the Alley · 1 min"),
    ], bodies
    # Only the first push alerted; the de-escalate replaced the row silently.
    assert cards[0]["aps"]["interruption-level"] == "time-sensitive"
    assert "sound" not in cards[1]["aps"]
    assert cards[1]["aps"]["interruption-level"] == "passive"
    assert {c["card_key"] for c in cards} == {f"shed:person:{TRACK}"}
    # The audit can count the skips.
    rows = script.conn_rows  # type: ignore[attr-defined]
    skipped = [r for r in rows if "identical_skipped" in r["reasons"]]
    # The repeat "leaving" was already said too.
    assert sorted(r["mutation"] for r in skipped) == ["deescalate", "escalate", "escalate"]
    assert all(r["sent"] == 0 for r in skipped)


@pytest.mark.asyncio
async def test_new_words_or_a_louder_level_still_go_out(
    sidecar_db_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _Script(monkeypatch, [
        ("silent", "Walking toward the house"),
        ("urgent", "Walking toward the house"),  # same words, louder: sent
        ("quiet", "Standing still"),
        ("urgent", "Standing still"),  # louder than it was ever said: sent
    ])
    cards = await _run(sidecar_db_path, script)
    assert [c["mutation"] for c in cards] == ["create", "escalate", "deescalate", "escalate"]


@pytest.mark.asyncio
async def test_a_running_time_alone_is_not_news(
    sidecar_db_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _Script(monkeypatch, [("silent", "Standing still")] * 4)
    cards = await _run(sidecar_db_path, script, gap_s=20.0)
    assert [c["mutation"] for c in cards] == ["create"]


@pytest.mark.asyncio
async def test_feed_records_the_picture_flag(
    sidecar_db_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = _Script(monkeypatch, [("urgent", "Running toward the house")])
    await _run(sidecar_db_path, script)
    (row,) = script.conn_rows  # type: ignore[attr-defined]
    # No engine/external URL in this test: nothing to attach, and it says so.
    assert row["picture"] is False
