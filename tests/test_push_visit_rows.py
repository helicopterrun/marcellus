"""One Notification Center row per visit (`push.encounter_merge`).

A person walking past several cameras leaves one row: the first camera's
card, under its ordinary key, which later cameras update. These tests drive
`handle_delivery_event` / `handle_delivery_resolve` the way the MQTT streams
do and read what a phone would receive.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from marcellus import db
from marcellus.config import PushSection
from marcellus.push import decision_trace, policy_settings, store
from marcellus.push.delivery_wire import handle_delivery_event, handle_delivery_resolve
from marcellus.push.models import Device, ReviewEvent
from marcellus.push.transport import LogTransport

T0 = 1_796_000_000.0
ENC = "enc-1"


def _track(offset: float, tag: str) -> str:
    """A Frigate-shaped track id that started `offset` s into the test."""
    return f"{T0 + offset:.1f}-{tag}"


def _apply() -> None:
    settings = policy_settings.default_settings()
    settings["zone_classes"] = {
        "alley": "street", "parking_area": "yard", "back_walkway": "yard",
        "charger": "off_limits", "stairs": "yard",
    }
    # Quiet everywhere a person can be, Urgent at the charger: every
    # sighting leaves a row on a phone without Live Activities.
    for place in ("street", "yard", "doors"):
        settings["ladder"]["person"][place] = "silent"
    settings["ladder"]["person"]["off_limits"] = "urgent"
    policy_settings.apply_settings(settings)


def _event(camera: str, track: str, zone: str = "") -> ReviewEvent:
    return ReviewEvent(
        review_id=f"r-{camera}-{track}", camera=camera, severity="alert",
        labels=("person",), track_ids=(track,), zones=(zone,) if zone else (),
    )


class _Phone:
    def __init__(self, path: Path, **config: Any) -> None:
        self.conn = db.open_sidecar(path)
        self.transport = LogTransport()
        self.config = PushSection(delivery_enabled=True, encounter_merge=True, **config)
        self.device = Device(
            apns_token="tok1", device_id="d_tok1", bundle_id="com.example.Elsinore",
            environment="sandbox", min_severity="detection",
        )

    async def see(
        self, camera: str, track: str, zone: str, at: float, encounter: str | None = ENC,
    ) -> None:
        await handle_delivery_event(
            _event(camera, track, zone), conn=self.conn, devices=[self.device],
            transport=self.transport, config=self.config, now=T0 + at,
            encounter_id=encounter,
        )

    async def gone(self, camera: str, track: str, at: float) -> int:
        return await handle_delivery_resolve(
            camera, track, conn=self.conn, devices=[self.device],
            transport=self.transport, config=self.config, now=T0 + at,
        )

    @property
    def pushes(self) -> list[dict[str, Any]]:
        return [s["payload"] for s in self.transport.sent if not s.get("live_activity")]

    def rows_left(self) -> set[str]:
        """Collapse ids still in Notification Center: every key that got a
        push, minus those whose last push was an ephemeral resolve."""
        last: dict[str, dict[str, Any]] = {}
        for p in self.pushes:
            last[p["card_key"]] = p
        return {k for k, p in last.items() if not p.get("ephemeral")}


@pytest.fixture
def phone(sidecar_db_path: Path):
    _apply()
    p = _Phone(sidecar_db_path)
    yield p
    p.conn.close()


@pytest.mark.asyncio
async def test_four_cameras_one_row(phone: _Phone) -> None:
    a, b, c, d = (_track(i * 10, t) for i, t in enumerate("abcd"))
    await phone.see("alley_wide", a, "alley", 1)
    await phone.see("stairway_wide", b, "parking_area", 11)
    assert await phone.gone("alley_wide", a, 14) == 0  # B still has them: no push
    await phone.see("stairway_tight", c, "stairs", 21)
    await phone.gone("stairway_wide", b, 24)
    await phone.see("shed", d, "back_walkway", 31)
    await phone.gone("stairway_tight", c, 34)
    assert await phone.gone("shed", d, 48) == 1

    key = f"alley_wide:person:{a}"
    pushes = phone.pushes
    assert {p["card_key"] for p in pushes} == {key}
    assert phone.rows_left() == {key}
    assert [p["mutation"] for p in pushes] == ["create", "enrich", "enrich", "enrich", "resolve"]
    assert {p["aps"]["thread-id"] for p in pushes} == {ENC}
    # Only the create can alert; everything after replaces the row silently.
    assert [p["aps"]["interruption-level"] for p in pushes[1:]] == ["passive"] * 4
    assert all("sound" not in p["aps"] for p in pushes[1:])
    # The row keeps the first camera throughout.
    assert {p["camera"] for p in pushes} == {"alley_wide"}

    titles = [p["aps"]["alert"]["title"] for p in pushes]
    bodies = [p["aps"]["alert"]["body"] for p in pushes]
    subtitles = [p["aps"]["alert"].get("subtitle") for p in pushes]
    # Wording round 4: live title = who and where now, subtitle = the path,
    # body = doing and how long; the close is a summary sentence.
    assert titles[0] == "Person in the Alley" and subtitles[0] is None
    assert titles[1] == "Person in the Parking Area"
    assert subtitles[1] == "Alley → Parking Area"
    assert bodies[1] == "Still around · 11 s"
    assert titles[-1] == "Person · Alley to Back Walkway"
    assert subtitles[-1] == "… Parking Area → Stairs → Back Walkway"
    assert bodies[-1] == "Left from the Back Walkway after 48 s · 4 cameras"

    close = pushes[-1]
    assert close["cameras_path"] == ["alley_wide", "stairway_wide", "stairway_tight", "shed"]
    assert close["zones_path"] == ["alley", "parking_area", "stairs", "back_walkway"]
    assert close["cameras_count"] == 4
    assert (close["first_event_id"], close["started_ts"]) == (a, T0)
    assert (close["event_id"], close["event_camera"]) == (d, "shed")
    assert close["duration_s"] == 48.0 and close["ephemeral"] is False


@pytest.mark.asyncio
async def test_late_link_folds_the_second_row_into_the_first(phone: _Phone) -> None:
    """The encounter link missed for both creates, so each camera opened a
    row. The first evaluation that knows the encounter folds the younger row
    into the older: an ephemeral resolve naming the survivor, then the
    survivor's update."""
    a, b = _track(0, "a"), _track(5, "b")
    await phone.see("alley_wide", a, "alley", 1, encounter=None)
    await phone.see("stairway_wide", b, "parking_area", 6, encounter=None)
    key_a, key_b = f"alley_wide:person:{a}", f"stairway_wide:person:{b}"
    assert phone.rows_left() == {key_a, key_b}

    await phone.see("alley_wide", a, "alley", 8)  # A learns its encounter: nothing to fold yet
    assert phone.rows_left() == {key_a, key_b}
    await phone.see("stairway_wide", b, "parking_area", 9)  # and now B does
    fold, update = phone.pushes[-2:]
    assert (fold["card_key"], fold["mutation"]) == (key_b, "resolve")
    assert fold["ephemeral"] is True and fold["merged_into"] == key_a
    assert fold["aps"]["interruption-level"] == "passive"
    assert (update["card_key"], update["mutation"]) == (key_a, "enrich")
    assert update["cameras_path"] == ["alley_wide", "stairway_wide"]
    assert update["encounter_id"] == ENC
    assert phone.rows_left() == {key_a}

    # B's track now feeds the surviving card, and A's end alone no longer
    # closes it: the visit ends with its last track.
    assert await phone.gone("alley_wide", a, 12) == 0
    assert await phone.gone("stairway_wide", b, 30) == 1
    assert phone.pushes[-1]["card_key"] == key_a
    assert phone.rows_left() == {key_a}
    assert store.counters(phone.conn)["encounter_merge.folded"]["count"] == 1
    kinds = [e["kind"] for e in decision_trace.recent(phone.conn, limit=50)]
    assert kinds.count("fold") == 1


@pytest.mark.asyncio
async def test_a_person_and_their_car_are_never_folded(phone: _Phone) -> None:
    a, car = _track(0, "a"), _track(1, "car")
    await phone.see("alley_wide", a, "parking_area", 1)
    await handle_delivery_event(
        ReviewEvent(
            review_id="r-car", camera="alley_wide", severity="alert", labels=("car",),
            track_ids=(car,), zones=("parking_area",),
        ),
        conn=phone.conn, devices=[phone.device], transport=phone.transport,
        config=phone.config, now=T0 + 2, encounter_id=ENC,
    )
    assert all("merged_into" not in p for p in phone.pushes)
    open_keys = {
        r["card_key"] for r in phone.conn.execute(
            "SELECT card_key FROM push_cards WHERE closed = 0"
        )
    }
    assert len(open_keys) == 2


@pytest.mark.asyncio
async def test_reopen_follows_the_visit_and_the_banner_rule(sidecar_db_path: Path) -> None:
    """A resolved visit row reopens for as long as the linker puts the new
    sighting in the same encounter (capped). Inside the banner cooldown the
    reopen is silent; a genuine return later may alert again, once."""
    _apply()
    phone = _Phone(sidecar_db_path)
    try:
        a, b, c = _track(0, "a"), _track(60, "b"), _track(400, "c")
        await phone.see("alley_wide", a, "charger", 1)
        key = f"alley_wide:person:{a}"
        assert phone.pushes[-1]["aps"]["interruption-level"] == "time-sensitive"
        await phone.gone("alley_wide", a, 20)

        # 40 s later on another camera, same encounter: same row, no banner.
        await phone.see("stairway_wide", b, "charger", 60)
        back = phone.pushes[-1]
        assert (back["card_key"], back["mutation"]) == (key, "enrich")
        assert back["aps"]["interruption-level"] == "passive" and "sound" not in back["aps"]
        await phone.gone("stairway_wide", b, 80)

        # Well past the old 120 s re-entry window and the banner cooldown:
        # still the same row, and Urgent again is news.
        await phone.see("stairway_wide", c, "charger", 400)
        again = phone.pushes[-1]
        assert (again["card_key"], again["mutation"]) == (key, "escalate")
        assert again["aps"]["interruption-level"] == "time-sensitive"
        assert phone.rows_left() == {key}

        # Beyond the cap the old row is left alone.
        await phone.gone("stairway_wide", c, 420)
        d = _track(2000, "d")
        await phone.see("stairway_wide", d, "charger", 2000)
        assert phone.pushes[-1]["card_key"] == f"stairway_wide:person:{d}"
    finally:
        phone.conn.close()


@pytest.mark.asyncio
async def test_an_urgent_row_names_the_place_that_made_it_urgent(phone: _Phone) -> None:
    a, b, c = _track(0, "a"), _track(10, "b"), _track(20, "c")
    await phone.see("alley_wide", a, "alley", 1)
    await phone.see("stairway_wide", b, "charger", 11)
    at_charger = phone.pushes[-1]
    assert at_charger["mutation"] == "escalate" and at_charger["level"] == "urgent"
    # The title already says Charger: no extra clue.
    assert at_charger["aps"]["alert"]["title"] == "Person near the Charger"
    assert at_charger["aps"]["alert"]["body"] == "Still around · 11 s"

    await phone.gone("alley_wide", a, 12)
    await phone.gone("stairway_wide", b, 20)
    await phone.see("shed", c, "back_walkway", 21)
    moved_on = phone.pushes[-1]
    assert moved_on["aps"]["alert"]["title"] == "Person on the Back Walkway"
    # The subtitle carries the Charger, so the body needs no clue.
    assert moved_on["aps"]["alert"]["subtitle"] == "Alley → Charger → Back Walkway"
    assert moved_on["aps"]["alert"]["body"] == "Still around · 21 s"

    await phone.gone("shed", c, 40)
    assert phone.pushes[-1]["aps"]["alert"]["body"] == (
        "Left from the Back Walkway after 40 s · 3 cameras"
    )


def test_urgent_clue_when_nothing_else_names_the_place() -> None:
    from marcellus.push import wording

    scene = wording.Scene(
        "person", ("person",), camera="shed", zone="back_walkway",
        zones_path=("back_walkway",), urgent_zone="charger", elapsed_s=30,
    )
    copy = wording.compose(scene, display=lambda z: None)
    assert copy.body == "Still around · 30 s · was at Charger"


@pytest.mark.asyncio
async def test_not_this_lowers_the_cell_that_set_the_level(phone: _Phone) -> None:
    """The row went Urgent at the charger on the second camera and was then
    updated from a third camera elsewhere. "Not this" must lower the charger
    cell, not the back walkway's."""
    from marcellus.push import card_store
    from marcellus.routes.push_settings import _scope_for_card

    a, b, c = _track(0, "a"), _track(10, "b"), _track(20, "c")
    await phone.see("alley_wide", a, "alley", 1)
    await phone.see("stairway_wide", b, "charger", 11)
    await phone.see("shed", c, "back_walkway", 13)
    row = card_store.get_card_row(phone.conn, f"alley_wide:person:{a}")
    assert row["level"] == "urgent" and row["zone_name"] == "back_walkway"
    scope = _scope_for_card(row)
    assert (scope["kind"], scope["zone"], scope["camera"], scope["place"]) == (
        "zone_override", "charger", "stairway_wide", "off_limits",
    )


@pytest.mark.asyncio
async def test_flag_off_changes_nothing(sidecar_db_path: Path) -> None:
    _apply()
    phone = _Phone(sidecar_db_path)
    phone.config = PushSection(delivery_enabled=True, encounter_merge=False)
    try:
        a, b = _track(0, "a"), _track(5, "b")
        await phone.see("alley_wide", a, "alley", 1)
        await phone.see("stairway_wide", b, "parking_area", 6)
        assert len(phone.rows_left()) == 2
        assert all(
            k not in p for p in phone.pushes
            for k in ("merged_into", "event_camera", "zones_path", "cameras_count")
        )
        assert phone.pushes[1]["aps"]["alert"]["title"] == "Person in the Parking Area"
    finally:
        phone.conn.close()


@pytest.mark.asyncio
async def test_fold_finds_a_card_that_never_learned_its_encounter(phone: _Phone) -> None:
    """A's card got no further update after its link missed, so it is never
    stamped. The linker still put A's track in the encounter, and that is
    enough to fold B's row into A's."""
    a, b = _track(0, "a"), _track(5, "b")
    await phone.see("alley_wide", a, "alley", 1, encounter=None)
    await phone.see("stairway_wide", b, "parking_area", 6, encounter=None)
    phone.conn.execute(
        "INSERT INTO encounters (id, start_time, updated_at) VALUES (?, ?, ?)", (ENC, T0, T0)
    )
    for atom, camera, track in (("r1", "alley_wide", a), ("r2", "stairway_wide", b)):
        phone.conn.execute(
            "INSERT INTO encounter_members (atom_id, encounter_id, camera, start_time, "
            "severity, labels_json, zones_json, event_ids_json, sub_labels_json, link_reason, "
            "confidence, joined_at) VALUES (?, ?, ?, ?, 'alert', '[\"person\"]', '[]', ?, "
            "'[]', 'new', 1.0, ?)",
            (atom, ENC, camera, T0, f'["{track}"]', T0),
        )
    phone.conn.commit()

    await phone.see("stairway_wide", b, "parking_area", 9)
    key_a, key_b = f"alley_wide:person:{a}", f"stairway_wide:person:{b}"
    fold, update = phone.pushes[-2:]
    assert (fold["card_key"], fold["merged_into"], fold["ephemeral"]) == (key_b, key_a, True)
    assert update["card_key"] == key_a
    assert phone.rows_left() == {key_a}
