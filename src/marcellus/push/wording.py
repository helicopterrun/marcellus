"""Notification wording (round 4, 2026-12-12): title, subtitle and body for a
card push and its Live Activity, as words a person would say.

    title     who and where        "Person near the Charger"
    subtitle  the path             "Alley → Parking Area → Charger"
    body      doing, how long      "Running toward the house · 40 s"

Pure: plain facts in, strings out. The delivery pipeline (`delivery_wire.py`)
gathers the facts (`Scene`) and decides when to send; this module only words.

**Never takes an identity.** `who()` reads the label mix and *delivery
brands* only (`encounters.title.BRANDS`): a person's name, handle or id has
no way in -- `Scene.brands` is filtered against the brand table before it is
used, so a face sub_label passed by mistake is dropped, not printed.

What the words may say (owner, 2026-12-12): visit class and delivery brands
may shape the wording; neither changes a push's level. Nothing here claims a
package was delivered or taken, or that a door is open or closed: nothing
tracks either.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from marcellus.encounters.title import BRANDS
from marcellus.encounters.title import who as _who_from_labels

#: A visit shorter than this reads "brief visit"; a live body shows no time
#: under it (a second or two is noise).
BRIEF_S = 5.0
#: Still in place this long: the body says "still there after 2 min".
LINGER_S = 120.0
#: Path entries shown in a subtitle; a longer path keeps the tail.
PATH_MAX = 3  # the subtitle keeps the last three places (owner, 2026-12-13)

ARROW = " → "
DOT = " · "

#: Subjects with no movement of their own: their body names where they were
#: seen, never a verb.
STATIC_SUBJECTS = frozenset({"package", "bin", "opening"})
#: Opening labels read as "<label> activity": Frigate saw the door/gate in a
#: review, nothing says whether it is open or closed.
_OPENING_WORD = "activity"

#: Zone-name keywords -> preposition, first match wins. A name with a digit
#: in it is a street address and takes no article ("on NW 49th ST").
_PREPOSITIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("at", ("door", "porch", "gate", "doorbell", "entrance", "stoop", "step")),
    ("on", ("walkway", "sidewalk", "path", "street", "road", "stair", "roof", "deck", "curb")),
    ("in", ("garden", "yard", "lawn", "patio", "parking", "driveway", "alley", "garage", "lot")),
)
_DEFAULT_PREPOSITION = "near"


@dataclass(frozen=True)
class Copy:
    title: str
    subtitle: str
    body: str

    def steady(self) -> tuple[str, str, str]:
        """The text without its running time: what makes a push news. Two
        pushes that differ only in "· 40 s" vs "· 55 s" say the same thing."""
        return self.title, self.subtitle, strip_elapsed(self.body)


@dataclass(frozen=True)
class Scene:
    """Everything known at send time that the words may use."""

    subject_kind: str
    #: Frigate labels of the review (the mix: "person", "dog"), or the card's
    #: one stored label.
    labels: tuple[str, ...] = ()
    #: Review sub_labels; only delivery brands are ever used.
    sub_labels: tuple[str, ...] = ()
    #: Person tracks known on this review; 2+ reads "2 people".
    people: int = 0
    camera: str = ""
    #: Where the subject is now (the zone that routed), "" when none.
    zone: str = ""
    place_class: str = ""
    #: The visit's ordered path (`card_store` zones_path, `@camera` markers).
    zones_path: tuple[str, ...] = ()
    heading: str | None = None  # approaching | leaving | passing | stationary
    speed: str | None = None  # running | walking
    approaching: bool = False  # confirmed (two updates in a row)
    nearest_ft: int | None = None
    night: bool = False
    #: Seconds in the current place (dwell); 0 when unknown.
    dwell_s: float = 0.0
    #: Seconds since the visit began.
    elapsed_s: float = 0.0
    visit_class: str = ""
    cameras: int = 1
    #: Zone that made the story Urgent, for the "was at" clue.
    urgent_zone: str = ""
    first_push: bool = False
    #: Pre-formatted who ("Amazon"), used instead of the labels when set (a
    #: resolve rebuilt from the stored card).
    who_text: str = ""
    zone_classes: Mapping[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------- helpers


def fmt_duration(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    return f"{s // 3600} hr {(s % 3600) // 60} min"


_ELAPSED_TAIL = re.compile(r"( · \d+ (s|min)| · \d+ hr \d+ min)$")
_STILL_THERE = re.compile(r"(?i)(still there) after \d+( s| min| hr \d+ min)")


def strip_elapsed(body: str) -> str:
    """`body` without a trailing running time or a lingering time."""
    return _STILL_THERE.sub(r"\1", _ELAPSED_TAIL.sub("", body))


def pretty_camera(camera: str) -> str:
    return re.sub(r"[_-]+", " ", camera).strip().title()


def brands_of(sub_labels: Iterable[str]) -> list[str]:
    """The delivery brands among `sub_labels`, canonical spelling, in order.
    Everything else (a name, a handle, "verified") is dropped here."""
    out: list[str] = []
    for raw in sub_labels:
        brand = BRANDS.get((raw or "").strip().lower())
        if brand and brand not in out:
            out.append(brand)
    return out


def who(scene: Scene) -> str:
    """"Cat", "Car", "Person and dog", "2 people", "Amazon"."""
    if scene.who_text:
        return scene.who_text
    labels = [lbl for lbl in scene.labels if lbl]
    brand_keys = [b.lower() for b in brands_of(scene.sub_labels)]
    if not labels:
        fallback = {"person": "Person", "stranger": "Person", "known": "Person",
                    "vehicle": "Vehicle", "animal": "Animal"}
        return fallback.get(scene.subject_kind, "Motion")
    text = _who_from_labels(labels, brand_keys)
    if text == "Activity":
        return "Motion"
    if scene.people >= 2 and not brand_keys and text.startswith("Person"):
        text = f"{scene.people} people" + text[len("Person"):]
    if scene.subject_kind == "opening":
        text = f"{text} {_OPENING_WORD}"
    return text


def place_name(entry: str, display: Callable[[str], str | None]) -> str:
    """A zone's display name, or the pretty camera for an `@camera` entry."""
    if entry.startswith("@"):
        return pretty_camera(entry[1:])
    return display(entry) or entry.replace("_", " ").title()


def place_phrase(
    zone: str, display: Callable[[str], str | None], phrases: Mapping[str, str],
) -> str:
    """"at the Front Door", "in the Garden", "near the Charger", "on NW 49th
    ST". A phrase configured for the zone (`push.copy_zone_phrases`) wins."""
    if zone in phrases and phrases[zone]:
        return phrases[zone]
    name = place_name(zone, display)
    key = zone.lower()
    if any(ch.isdigit() for ch in name):
        return f"on {name}"
    # A display name that brings its own article ("the front path").
    article = "" if name.lower().startswith("the ") else "the "
    for prep, words in _PREPOSITIONS:
        if any(w in key for w in words):
            return f"{prep} {article}{name}"
    return f"{_DEFAULT_PREPOSITION} {article}{name}"


def zones_only(path: Sequence[str]) -> list[str]:
    return [z for z in path if z and not z.startswith("@")]


def route_names(path: Sequence[str], display: Callable[[str], str | None]) -> list[str]:
    """The path as a reader wants it: each zone once, in the order first
    reached, then where the subject is now if that is not already last.
    Nested zones (the Charger inside the Parking Area) otherwise bounce:
    "Parking Area → Charger → Parking Area → Charger"."""
    names = [place_name(z, display) for z in zones_only(path)]
    route = list(dict.fromkeys(names))
    if names and route[-1] != names[-1]:
        route.append(names[-1])
    return route


def path_text(names: Sequence[str]) -> str:
    if len(names) <= PATH_MAX:
        return ARROW.join(names)
    return "… " + ARROW.join(names[-PATH_MAX:])


def _the(name: str) -> str:
    """"the Alley", "NW 49th ST" (an address takes no article), "the front
    path" (a display name that brings its own)."""
    if any(ch.isdigit() for ch in name) or name.lower().startswith("the "):
        return name
    return f"the {name}"


def _last_place(scene: Scene) -> str:
    """The zone the subject was last seen in: the newest one on the path,
    else the scene's zone."""
    zones = zones_only(scene.zones_path)
    return zones[-1] if zones else scene.zone


def _where_off(scene: Scene, display: Callable[[str], str | None]) -> str:
    """Where a leaving subject went, or failing that where it left from:
    " toward the Alley" only when the zone it was last seen in is a street
    zone, so it actually headed there; else " from the Back Walkway"; else ""
    (owner, 2026-12-13: never guess a direction from where they came in)."""
    last = _last_place(scene)
    if not last:
        return ""
    name = _the(place_name(last, display))
    if scene.zone_classes.get(last) == "street":
        return f" toward {name}"
    return f" from {name}"


# ---------------------------------------------------------------- pieces


def _title_zone(scene: Scene, *, closing: bool) -> str:
    """The zone `title` names, "" when it names none (a camera title)."""
    zones = zones_only(scene.zones_path)
    if closing and len(zones) >= 2 and zones[0] != zones[-1]:
        return zones[-1]
    return scene.zone or (zones[-1] if zones else "")


def title(
    scene: Scene, display: Callable[[str], str | None], phrases: Mapping[str, str],
    *, closing: bool = False,
) -> str:
    subject = who(scene)
    zones = zones_only(scene.zones_path)
    if closing and len(zones) >= 2 and zones[0] != zones[-1]:
        return f"{subject}{DOT}{place_name(zones[0], display)} to {place_name(zones[-1], display)}"
    zone = _title_zone(scene, closing=closing)
    if zone:
        return f"{subject} {place_phrase(zone, display, phrases)}"
    marker = f"@{scene.camera}"
    if scene.camera and phrases.get(marker):
        return f"{subject} {phrases[marker]}"
    if scene.camera:
        return f"{subject}{DOT}{pretty_camera(scene.camera)} camera"
    return subject


def subtitle(scene: Scene, display: Callable[[str], str | None]) -> str:
    """The zones crossed, in order, when there are two or more. With one,
    nothing: the app fills an empty subtitle with the zone name when the
    title does not already say it. A car arrival leads with how they came."""
    collapsed = route_names(scene.zones_path, display)
    if scene.visit_class == "car_arrival" and _is_person(scene):
        if not collapsed and scene.zone:
            collapsed = [place_name(scene.zone, display)]
        return ARROW.join(["Arrived by car", path_text(collapsed)]) if collapsed else (
            "Arrived by car"
        )
    if len(collapsed) >= 2:
        return path_text(collapsed)
    return ""


def _is_person(scene: Scene) -> bool:
    return scene.subject_kind in ("person", "stranger", "known")


def action(scene: Scene, display: Callable[[str], str | None]) -> str:
    """What the subject is doing, from heading and pace. "" when nothing is
    known (the caller supplies a fallback)."""
    kind = scene.subject_kind
    heading = "approaching" if scene.approaching else scene.heading
    running = scene.speed == "running"
    walking = scene.speed == "walking"
    at_door = scene.place_class == "doors" or "door" in scene.zone.lower()
    if _is_person(scene) and scene.visit_class == "pass_by" and heading != "approaching":
        return "Passing by on the street"
    if kind == "vehicle":
        if heading == "stationary":
            return "Parked"
        if heading == "approaching":
            return "Driving toward the house"
        if heading == "leaving":
            off = _where_off(scene, display)
            return f"Driving off{off}" if off else "Driving away"
        if heading == "passing":
            return "Driving past"
        return ""
    if heading == "stationary":
        if _is_person(scene):
            return "Standing at the door" if at_door else "Standing still"
        return "Staying put"
    if heading == "approaching":
        if scene.nearest_ft == 0:
            return "At the house"
        if running:
            text = "Running toward the house"
        elif at_door and _is_person(scene):
            text = "Walking to the door"
        elif _is_person(scene):
            text = "Walking toward the house"
        else:
            text = "Heading toward the house"
        if scene.nearest_ft is not None and 0 < scene.nearest_ft <= 100:
            text = f"{text}, {scene.nearest_ft} ft away"
        return text
    if heading == "leaving":
        off = _where_off(scene, display)
        if running:
            return f"Running off{off}"
        # "Leaving the Back Walkway" reads better than "Leaving from the".
        if off.startswith(" from "):
            return f"Leaving {off[len(' from '):]}"
        return f"Leaving{off}"
    if heading == "passing":
        return "Running past" if running else "Passing through"
    if running:
        return "Running"
    if walking and _is_person(scene):
        return "Walking around"
    return ""


def live_body(scene: Scene, display: Callable[[str], str | None]) -> str:
    """Action · duration, never empty."""
    lingering = scene.dwell_s >= LINGER_S and scene.heading != "leaving"
    if scene.subject_kind in STATIC_SUBJECTS:
        doing = f"Seen from the {pretty_camera(scene.camera)} camera" if scene.camera else "Seen"
    else:
        doing = action(scene, display)
        if not doing and lingering:
            night = " at night" if scene.night else ""
            return f"Still there after {fmt_duration(scene.dwell_s)}{night}"
        if not doing:
            doing = "Just showed up" if scene.first_push else "Still around"
    if scene.night:
        doing = f"{doing} at night"
    if lingering:
        tail = f"still there after {fmt_duration(scene.dwell_s)}"
    elif scene.elapsed_s >= BRIEF_S:
        tail = fmt_duration(scene.elapsed_s)
    else:
        tail = ""
    return f"{doing}{DOT}{tail}" if tail else doing


def ending_body(
    scene: Scene, display: Callable[[str], str | None], *,
    duration_s: float | None, departed: bool = True, last_heading: str | None = None,
) -> str:
    """The summary sentence a resolve leaves in the row: "Left toward the
    Alley after 3 min · 4 cameras", "Left from the Charger after 32 s" ("from"
    only when the title names a different zone)."""
    if scene.subject_kind in STATIC_SUBJECTS:
        if duration_s is None or duration_s < BRIEF_S:
            text = "Seen briefly"
        else:
            text = f"No longer seen after {fmt_duration(duration_s)}"
    elif duration_s is None or duration_s < BRIEF_S:
        text = "Brief visit"
    elif not departed:
        text = f"Tracked for {fmt_duration(duration_s)}"
    else:
        off = _where_off(scene, display)
        # "Cat in the Garden / Left after 1 min": the title already says
        # where they left from (owner, 2026-12-15). "toward" always stays.
        if off.startswith(" from ") and _last_place(scene) == _title_zone(scene, closing=True):
            off = ""
        text = f"Left{off} after {fmt_duration(duration_s)}"
    if scene.cameras >= 2:
        text = f"{text}{DOT}{scene.cameras} cameras"
    return text


def _urgent_clue(
    scene: Scene, named: str, display: Callable[[str], str | None], *, closing: bool,
) -> str:
    """"at Charger" / "was at Charger" when the zone that made the row
    Urgent is named nowhere else, or the row gives no clue why it alerted."""
    if not scene.urgent_zone:
        return ""
    place = place_name(scene.urgent_zone, display)
    if place in named:
        return ""
    still = bool(scene.zone) and scene.zone == scene.urgent_zone and not closing
    return f"{'at' if still else 'was at'} {place}"


def _only_repeats_title(
    scene: Scene, title_text: str, display: Callable[[str], str | None],
) -> bool:
    """A two-place path whose both places the title already names
    ("Person · Charger to Alley" over "Charger → Alley") says nothing new.
    A car arrival's subtitle still says how they came, so it stays."""
    if scene.visit_class == "car_arrival" and _is_person(scene):
        return False
    names = route_names(scene.zones_path, display)
    return len(names) == 2 and all(n in title_text for n in names)


def compose(
    scene: Scene,
    *,
    display: Callable[[str], str | None],
    phrases: Mapping[str, str] | None = None,
    closing: bool = False,
    duration_s: float | None = None,
    departed: bool = True,
    last_heading: str | None = None,
) -> Copy:
    """Title, subtitle and body for one push."""
    phrases = phrases or {}
    t = title(scene, display, phrases, closing=closing)
    sub = subtitle(scene, display)
    if _only_repeats_title(scene, t, display):
        sub = ""
    if closing:
        body = ending_body(
            scene, display, duration_s=duration_s, departed=departed,
            last_heading=last_heading,
        )
    else:
        body = live_body(scene, display)
    clue = _urgent_clue(scene, f"{t} {sub}", display, closing=closing)
    if clue:
        body = f"{body}{DOT}{clue}"
    return Copy(t, sub, body or "Activity")
