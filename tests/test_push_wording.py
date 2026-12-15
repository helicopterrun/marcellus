"""Notification wording, round 4 (2026-12-12): title = who and where,
subtitle = the path, body = what they are doing and for how long."""

from __future__ import annotations

from pathlib import Path

import pytest

from marcellus import db
from marcellus.config import PushSection
from marcellus.push import delivery_wire, policy_settings, wording
from marcellus.push.delivery_wire import handle_delivery_event, handle_delivery_resolve
from marcellus.push.engine import PushEngine
from marcellus.push.models import Device, ReviewEvent
from marcellus.push.transport import LogTransport

NAMES = {
    "charger": "Charger", "parking_area": "Parking Area", "alley": "Alley",
    "back_walkway": "Back Walkway", "wildlife": "Wildlife", "front_door": "Front Door",
    "nw_49th_st": "NW 49th ST", "garden": "Garden",
}
CLASSES = {
    "alley": "street", "parking_area": "yard", "charger": "off_limits",
    "back_walkway": "yard", "front_door": "yard", "wildlife": "yard",
}
PHRASES = {"wildlife": "in the garden", "@stairway-tight": "on the stairway side"}
T0 = 1_796_000_000.0


def _compose(scene: wording.Scene, **kw: object) -> wording.Copy:
    return wording.compose(scene, display=NAMES.get, phrases=PHRASES, **kw)  # type: ignore[arg-type]


# -- the brief's section 7 examples ------------------------------------------


def test_person_crossing_to_the_charger() -> None:
    copy = _compose(wording.Scene(
        "person", ("person",), camera="shed", zone="charger", place_class="off_limits",
        zones_path=("@shed", "alley", "parking_area", "charger"), heading="approaching",
        speed="running", approaching=True, elapsed_s=40, cameras=2, zone_classes=CLASSES,
    ))
    assert copy == wording.Copy(
        "Person near the Charger", "Alley → Parking Area → Charger",
        "Running toward the house · 40 s",
    )


def test_same_visit_leaving() -> None:
    copy = _compose(wording.Scene(
        "person", ("person",), camera="shed", zone="back_walkway",
        zones_path=("@shed", "alley", "parking_area", "charger", "back_walkway"),
        heading="leaving", elapsed_s=125, cameras=3, zone_classes=CLASSES,
    ))
    # Last seen on the Back Walkway, no street zone ahead: name where they
    # left from, never a guessed direction (owner, 2026-12-13).
    assert copy.body == "Leaving the Back Walkway · 2 min"


def test_same_visit_end() -> None:
    copy = _compose(
        wording.Scene(
            "person", camera="shed", zones_path=("@shed", "charger", "parking_area", "alley"),
            zone="alley", cameras=4, who_text="Person", zone_classes=CLASSES,
        ),
        closing=True, duration_s=70.0,
    )
    assert copy.title == "Person · Charger to Alley"
    assert copy.body == "Left toward the Alley after 1 min · 4 cameras"


def test_cat_at_night() -> None:
    copy = _compose(wording.Scene(
        "animal", ("cat",), camera="stairway-tight", zone="wildlife", zones_path=("wildlife",),
        heading="passing", night=True, elapsed_s=3, first_push=True,
    ))
    assert copy == wording.Copy("Cat in the garden", "", "Passing through at night")


def test_car_with_no_zone() -> None:
    scene = wording.Scene(
        "vehicle", ("car",), camera="stairway-tight", heading="stationary", elapsed_s=20,
        zones_path=("@stairway-tight",),
    )
    assert _compose(scene) == wording.Copy("Car on the stairway side", "", "Parked · 20 s")
    # Without a configured phrase the camera is named as a camera.
    plain = wording.compose(scene, display=NAMES.get, phrases={})
    assert plain.title == "Car · Stairway Tight camera"


def test_delivery_brand() -> None:
    copy = _compose(wording.Scene(
        "person", ("person",), sub_labels=("amazon",), camera="doorbell", zone="front_door",
        place_class="doors", zones_path=("front_door",), heading="approaching",
        speed="walking", approaching=True, elapsed_s=15,
    ))
    assert copy == wording.Copy("Amazon at the Front Door", "", "Walking to the door · 15 s")


# -- rules ---------------------------------------------------------------------


def test_names_never_reach_the_words() -> None:
    """A face sub_label (a name) is dropped; only delivery brands are used."""
    copy = _compose(wording.Scene(
        "person", ("person",), sub_labels=("Chris", "verified", "unknown"), camera="doorbell",
        zone="front_door", zones_path=("front_door",),
    ))
    assert copy.title == "Person at the Front Door"
    assert "Chris" not in f"{copy.title} {copy.subtitle} {copy.body}"
    assert wording.brands_of(["Chris", "ups", "Amazon"]) == ["UPS", "Amazon"]


@pytest.mark.parametrize(
    ("zone", "phrase"),
    [
        ("front_door", "at the Front Door"),
        ("garden", "in the Garden"),
        ("parking_area", "in the Parking Area"),
        ("alley", "in the Alley"),
        ("back_walkway", "on the Back Walkway"),
        ("charger", "near the Charger"),
        ("nw_49th_st", "on NW 49th ST"),
        ("wildlife", "in the garden"),  # configured phrase wins
    ],
)
def test_place_phrases(zone: str, phrase: str) -> None:
    assert wording.place_phrase(zone, NAMES.get, PHRASES) == phrase


def test_label_mix_and_people() -> None:
    def who(labels: tuple[str, ...], people: int = 0) -> str:
        return wording.who(wording.Scene("person", labels, people=people))

    assert who(("person", "dog")) == "Person and dog"
    assert who(("person",), people=2) == "2 people"
    assert who(("person", "dog"), people=3) == "3 people and dog"
    assert wording.who(wording.Scene("vehicle", ("car",))) == "Car"
    assert wording.who(wording.Scene("opening", ("gate",))) == "Gate activity"


def test_subtitle_only_from_two_zones_and_without_bounces() -> None:
    def sub(path: tuple[str, ...]) -> str:
        return wording.subtitle(wording.Scene("person", zones_path=path), NAMES.get)

    assert sub(("charger",)) == ""
    assert sub(("@shed", "charger")) == ""  # camera markers are not places
    assert sub(("alley", "charger")) == "Alley → Charger"
    # Nested zones bounce; the route reads once, ending where they are now.
    assert sub(("parking_area", "charger", "parking_area", "charger")) == (
        "Parking Area → Charger"
    )
    assert sub(("parking_area", "charger", "parking_area")) == (
        "Parking Area → Charger → Parking Area"
    )
    assert sub(("a", "b", "c", "d", "e")) == "… C → D → E"


def test_subtitle_omitted_when_it_only_repeats_the_title() -> None:
    """Owner, 2026-12-13: "Person · Charger to Alley" over "Charger → Alley"
    says nothing new. A third place, or a live title naming one, keeps it."""
    ends = _compose(wording.Scene(
        "person", ("person",), zone="alley", zones_path=("charger", "alley"),
    ), closing=True, duration_s=60)
    assert ends.title == "Person · Charger to Alley"
    assert ends.subtitle == ""
    longer = _compose(wording.Scene(
        "person", ("person",), zone="alley",
        zones_path=("charger", "parking_area", "alley"),
    ), closing=True, duration_s=60)
    assert longer.subtitle == "Charger → Parking Area → Alley"
    live = _compose(wording.Scene(
        "person", ("person",), zone="charger", zones_path=("alley", "charger"),
    ))
    assert live.title == "Person near the Charger"
    assert live.subtitle == "Alley → Charger"


def test_lingering_and_night() -> None:
    linger = _compose(wording.Scene(
        "person", ("person",), zone="front_door", place_class="doors",
        zones_path=("front_door",), heading="stationary", dwell_s=150, elapsed_s=150,
    ))
    assert linger.body == "Standing at the door · still there after 2 min"
    unknown = _compose(wording.Scene(
        "person", ("person",), zone="charger", zones_path=("charger",), dwell_s=130,
        night=True,
    ))
    assert unknown.body == "Still there after 2 min at night"


def test_static_subjects_get_a_sentence_and_claim_nothing() -> None:
    for kind, label, title in (
        ("package", "package", "Package at the Front Door"),
        ("bin", "waste_bin", "Waste bin at the Front Door"),
        ("opening", "gate", "Gate activity at the Front Door"),
    ):
        live = _compose(wording.Scene(
            kind, (label,), camera="doorbell", zone="front_door", zones_path=("front_door",),
            elapsed_s=30,
        ))
        assert live.title == title
        assert live.body == "Seen from the Doorbell camera · 30 s"
        end = _compose(
            wording.Scene(kind, (label,), camera="doorbell", zone="front_door"),
            closing=True, duration_s=200.0,
        )
        assert end.body == "No longer seen after 3 min"
        for word in ("deliver", "taken", "picked", "open", "closed"):
            assert word not in f"{live.body} {end.body}".lower()


def test_visit_class_shapes_words() -> None:
    car = _compose(wording.Scene(
        "person", ("person",), zone="front_door", zones_path=("front_door",),
        visit_class="car_arrival",
    ))
    assert car.subtitle == "Arrived by car → Front Door"
    passing = _compose(wording.Scene(
        "person", ("person",), zone="alley", zones_path=("alley",), heading="passing",
        visit_class="pass_by",
    ))
    assert passing.body == "Passing by on the street"


def test_never_an_empty_body() -> None:
    for kind in ("person", "animal", "vehicle", "package", "thing", ""):
        for closing in (False, True):
            copy = _compose(wording.Scene(kind), closing=closing)
            assert copy.title and copy.body


def test_steady_text_ignores_the_running_time() -> None:
    a = wording.Copy("Person near the Charger", "", "Running toward the house · 40 s")
    b = wording.Copy("Person near the Charger", "", "Running toward the house · 1 min")
    assert a.steady() == b.steady()


# -- through the pipeline --------------------------------------------------------


def _device() -> Device:
    return Device(
        apns_token="tok", device_id="d_tok", bundle_id="com.example.Elsinore",
        environment="sandbox", min_severity="detection",
    )


def _apply() -> None:
    settings = policy_settings.default_settings()
    settings["zone_classes"] = {"garden": "yard", "pool": "off_limits"}
    policy_settings.apply_settings(settings)


@pytest.mark.asyncio
async def test_night_shapes_words_never_the_level(
    sidecar_db_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _apply()
    levels: dict[bool, tuple[str, str]] = {}
    for night in (False, True):
        monkeypatch.setattr(delivery_wire, "_night_now", lambda engine, now, n=night: n)
        conn = db.open_sidecar(sidecar_db_path)
        transport = LogTransport()
        try:
            await handle_delivery_event(
                ReviewEvent(
                    review_id=f"r{night}", camera="yard-cam", severity="alert",
                    labels=("person",), track_ids=(f"trk{night}",), zones=("garden",),
                ),
                conn=conn, devices=[_device()], transport=transport,
                config=PushSection(delivery_enabled=True), now=T0,
            )
        finally:
            conn.close()
        payload = transport.sent[-1]["payload"]
        levels[night] = (payload["level"], payload["aps"]["alert"]["body"])
    assert levels[False][0] == levels[True][0]
    assert "at night" not in levels[False][1]
    assert levels[True][1].endswith("at night")


@pytest.mark.asyncio
async def test_brand_and_subtitle_reach_the_payload_and_the_resolve_keeps_who(
    sidecar_db_path: Path,
) -> None:
    _apply()
    conn = db.open_sidecar(sidecar_db_path)
    transport = LogTransport()
    config = PushSection(delivery_enabled=True)
    try:
        for i, zone in enumerate(("garden", "pool")):
            await handle_delivery_event(
                ReviewEvent(
                    review_id="r1", camera="yard-cam", severity="alert", labels=("person",),
                    sub_labels=("ups",), track_ids=("trk1",), zones=(zone,),
                ),
                conn=conn, devices=[_device()], transport=transport, config=config,
                now=T0 + i * 10,
            )
        await handle_delivery_resolve(
            "yard-cam", "trk1", conn=conn, devices=[_device()], transport=transport,
            config=config, now=T0 + 60,
        )
    finally:
        conn.close()
    cards = [s["payload"] for s in transport.sent if not s.get("live_activity")]
    assert cards[0]["aps"]["alert"]["title"] == "UPS in the Garden"
    assert "subtitle" not in cards[0]["aps"]["alert"]
    assert cards[1]["aps"]["alert"]["title"] == "UPS near the Pool"
    assert cards[1]["aps"]["alert"]["subtitle"] == "Garden → Pool"
    assert cards[-1]["mutation"] == "resolve"
    assert cards[-1]["aps"]["alert"]["title"] == "UPS · Garden to Pool"
    assert cards[-1]["aps"]["alert"]["body"].startswith("Left after 1 min")


# -- the 2026-12-13 19:24 Charger visit ----------------------------------------


def test_leaving_with_no_street_zone_names_where_they_left_from() -> None:
    """19:23:59 escalate and 19:24:19 resolve: Back Walkway → Charger, then
    off. Both said "toward the Back Walkway", the zone they came FROM."""
    scene = dict(
        camera="stairway-wide", zone="charger", place_class="off_limits",
        zones_path=("@shed", "back_walkway", "charger"), zone_classes=CLASSES,
    )
    live = _compose(wording.Scene(
        "person", ("person",), heading="leaving", speed="running", elapsed_s=11,
        **scene,  # type: ignore[arg-type]
    ))
    assert live.body == "Running off from the Charger · 11 s"
    ends = _compose(
        wording.Scene("person", cameras=4, who_text="Person", **scene),  # type: ignore[arg-type]
        closing=True, duration_s=32.0,
    )
    assert ends.title == "Person · Back Walkway to Charger"
    assert ends.body == "Left after 32 s · 4 cameras"
    # "toward" stays for a street zone they actually headed into.
    out = _compose(wording.Scene(
        "person", ("person",), zone="alley", heading="leaving", elapsed_s=30,
        zones_path=("charger", "parking_area", "alley"), zone_classes=CLASSES,
    ))
    assert out.body == "Leaving toward the Alley · 30 s"
    car = _compose(wording.Scene(
        "vehicle", ("car",), zone="parking_area", heading="leaving",
        zones_path=("parking_area",), zone_classes=CLASSES,
    ))
    assert car.body == "Driving off from the Parking Area"


def test_ending_drops_from_when_the_title_names_that_zone() -> None:
    """Owner 2026-12-15: "Cat in the Garden / Left after 1 min", not
    "Left from the Garden": the title already says where."""
    ends = _compose(
        wording.Scene("cat", ("cat",), zone="garden", zones_path=("garden",)),
        closing=True, duration_s=60.0,
    )
    assert ends.title == "Cat in the Garden"
    assert ends.body == "Left after 1 min"


def test_ending_keeps_from_when_the_last_zone_differs_from_the_title() -> None:
    ends = _compose(
        wording.Scene("cat", ("cat",), zone="garden", zones_path=("pool",)),
        closing=True, duration_s=60.0,
    )
    assert ends.title == "Cat in the Garden"
    assert ends.body == "Left from the Pool after 1 min"


def _engine(sidecar_db_path: Path) -> PushEngine:
    return PushEngine(db_path=str(sidecar_db_path), transport=LogTransport(), server_id="s")


async def _visit_with_a_car(
    sidecar_db_path: Path, *, car_track: str, car_stationary: bool, car_leaves: bool = False,
) -> list[dict]:
    """A person on the stairway camera with a car in the same review, then
    the resolve. Returns the card pushes."""
    _apply()
    engine = _engine(sidecar_db_path)
    person = f"{T0:.6f}-person"
    engine.tracks.observe_object("stairway", person, ("garden",), now=T0, label="person")
    engine.tracks.observe_object(
        "stairway", car_track, ("garden",), now=T0, label="car", stationary=car_stationary,
    )
    conn = db.open_sidecar(sidecar_db_path)
    transport = LogTransport()
    config = PushSection(delivery_enabled=True)
    try:
        steps: list[tuple[tuple[str, ...], tuple[str, ...], str]] = [
            (("person", "car"), (person, car_track), "garden"),
        ]
        if car_leaves:
            # The car has gone: the next review is the person alone.
            steps.append((("person",), (person,), "pool"))
        for i, (labels, tids, zone) in enumerate(steps):
            await handle_delivery_event(
                ReviewEvent(
                    review_id="r1", camera="stairway", severity="alert", labels=labels,
                    track_ids=tids, zones=(zone,),
                ),
                conn=conn, devices=[_device()], transport=transport, config=config,
                engine=engine, now=T0 + 5 + i * 10,
            )
        await handle_delivery_resolve(
            "stairway", person, conn=conn, devices=[_device()], transport=transport,
            config=config, engine=engine, now=T0 + 60,
        )
    finally:
        conn.close()
    return [s["payload"] for s in transport.sent if not s.get("live_activity")]


@pytest.mark.asyncio
async def test_a_car_parked_for_the_whole_visit_is_not_in_the_title(
    sidecar_db_path: Path,
) -> None:
    """19:24:02: encounter_merge adopted a car track that began about four
    hours earlier, and the resolve read "Person and car · Back Walkway to
    Charger". A vehicle parked through the whole visit is scenery."""
    cards = await _visit_with_a_car(
        sidecar_db_path, car_track=f"{T0 - 14_190:.6f}-car", car_stationary=True,
    )
    titles = [c["aps"]["alert"]["title"] for c in cards]
    assert titles[0] == "Person in the Garden"
    assert cards[-1]["mutation"] == "resolve"
    assert titles[-1].startswith("Person")
    assert not any("car" in t for t in titles)


@pytest.mark.asyncio
async def test_a_car_that_moved_during_the_visit_stays_in_the_title(
    sidecar_db_path: Path,
) -> None:
    """A car that drove in during the visit (track began 20 s in) is part of
    it, and stays named after it has gone."""
    cards = await _visit_with_a_car(
        sidecar_db_path, car_track=f"{T0 + 20:.6f}-car", car_stationary=False,
        car_leaves=True,
    )
    titles = [c["aps"]["alert"]["title"] for c in cards]
    assert titles[0] == "Person and car in the Garden"
    assert cards[-1]["mutation"] == "resolve"
    assert titles[-1].startswith("Person and car")


@pytest.mark.asyncio
async def test_a_parked_car_card_still_names_the_car(sidecar_db_path: Path) -> None:
    """The rule is about a visit's scenery: a vehicle card is the vehicle."""
    _apply()
    engine = _engine(sidecar_db_path)
    car = f"{T0 - 14_190:.6f}-car"
    engine.tracks.observe_object("stairway", car, ("garden",), now=T0, label="car",
                                 stationary=True)
    conn = db.open_sidecar(sidecar_db_path)
    transport = LogTransport()
    try:
        await handle_delivery_event(
            ReviewEvent(review_id="r1", camera="stairway", severity="alert", labels=("car",),
                        track_ids=(car,), zones=("garden",)),
            conn=conn, devices=[_device()], transport=transport,
            config=PushSection(delivery_enabled=True), engine=engine, now=T0 + 5,
        )
    finally:
        conn.close()
    cards = [s["payload"] for s in transport.sent if not s.get("live_activity")]
    assert cards and cards[0]["aps"]["alert"]["title"].startswith("Car")
