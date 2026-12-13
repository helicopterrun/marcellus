"""The delivery pipeline (Elsinore Phase 2): wraps the ladder evaluator with
card state, mutation semantics, and APNs payload construction.

`ladder.evaluate_ladder` stays a pure function with no notion of "the same
subject seen five times" -- this module is what turns a *stream* of
evaluations into a card that mutates in place and a bounded number of
sounds. Three layers, cleanest to unit-test in isolation:

1. **State transition** (`advance_card`) -- pure, no I/O: given the card
   store's current row for a key (or `None`) and a new ladder level, produce
   the next `Card` and the mutation kind (`cards.CREATE` etc.), per the
   mutation-classification table and the sound-accounting policy in
   `cards.py`.
2. **Payload construction** (`build_card_payload`) -- pure: the level->APNs
   mapping plus the versioned wire contract (`docs/apns-payload-spec.md`).
3. **Orchestration** (`send_card_mutation`, `sweep_urgent_resound`) --
   persists the card via `card_store` and sends through the sidecar's
   existing `PushTransport.send_situation` (no new transport invented; see
   `transport.py`). This is the only layer that touches the DB or the
   network, and it is a thin wrapper around 1 and 2.

Still no Live Activity code (Phase 3) -- every push here is an ordinary
alert or silent push, `mutable-content` set so the NSE can still attach a
thumbnail from `media`, but nothing here starts, updates, or ends an
Activity.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from typing import Any

from marcellus.push import card_store, decision_trace
from marcellus.push.cards import (
    CREATE,
    DEESCALATE,
    ENRICH,
    ESCALATE,
    GLANCE_FALLBACK_LEVELS,
    PUSHABLE_LEVELS,
    RESOLVE,
    SUPPRESSED,
    Card,
    _level_index,
    classify_mutation,
    should_sound,
    urgent_resound_due,
)
from marcellus.push.ladder_policy import SYSTEM_CARD_LEVEL
from marcellus.push.models import Device
from marcellus.push.payload import APNS_MAX_PAYLOAD_BYTES, payload_size
from marcellus.push.transport import PushTransport

logger = logging.getLogger(__name__)

#: Payload contract version (`docs/apns-payload-spec.md`). Bump on any
#: breaking change to the fields below; the app pins against this.
CONTRACT_VERSION = 1

#: Level -> APNs mapping (ladder v3 §5.1). Whether a level pushes a card at
#: all is `cards.PUSHABLE_LEVELS` -- the one definition -- so this table only
#: adds the `interruption-level` each level carries; sound is decided
#: separately by `cards.should_sound` / the urgent re-sound timer.
LEVEL_APNS: dict[str, dict[str, Any]] = {
    "urgent": {"interruption_level": "time-sensitive"},
    # Quiet: passive, never a sound, a kept Notification Center row.
    "silent": {"interruption_level": "passive"},
    # Glance: a Live Activity, no card push (2026-08-14: a parked car
    # re-detected every couple of minutes stacked seven passive rows in 11
    # minutes). Delivered as a `silent` card only to a device that can't show
    # a Live Activity (§5.3, `send_card_mutation`).
    "quiet": {"interruption_level": "passive"},
    "log": {"interruption_level": None},
    SUPPRESSED: {"interruption_level": None},
}
for _level, _row in LEVEL_APNS.items():
    _row["push"] = _level in PUSHABLE_LEVELS
del _level, _row

#: System cards (test pushes, the Connection Doctor round trip) keep their own
#: delivery outside the ladder (v3 §6): an active push with sound, as before.
SYSTEM_CARD_APNS: dict[str, Any] = {"push": True, "interruption_level": "active"}


def should_push(level: str) -> bool:
    """Whether a card at `level` pushes to every eligible device: a pushable
    ladder level, or a system card (its own path, v3 §6). The Glance fallback
    (§5.3) is separate: see `needs_card_payload`."""
    return level in PUSHABLE_LEVELS or level == SYSTEM_CARD_LEVEL


def needs_card_payload(level: str, mutation: str) -> bool:
    """Whether the caller must build a card payload for this mutation at all:
    a pushable level, a RESOLVE (always gets its final silent update), or a
    Glance level (`quiet`), whose payload goes only to devices that can't
    show a Live Activity, as a `silent` card."""
    return should_push(level) or mutation == RESOLVE or level in GLANCE_FALLBACK_LEVELS


def ephemeral_exempt(card: Card, *, fallback_device: bool = False) -> bool:
    """Whether a story's resolve keeps its Notification Center row (§5.2): the
    owner's rule is that a Quiet or Urgent row stays until opened or cleared,
    so `ephemeral = not kept_row and not zone_override_hit` -- `kept_row`
    being sticky once any `silent`/`urgent` card push was delivered for the
    story (even if it was later lifted to Glance). On a device that got the
    Glance fallback (`fallback_device`), that silent row counts too."""
    return (
        card.kept_row
        or card.zone_override_hit
        or (fallback_device and card.fallback_row)
    )


def as_silent_card(payload: dict[str, Any]) -> dict[str, Any]:
    """A Glance card payload re-shaped as the `silent` card a device without
    Live Activity support gets instead (§5.3): passive, no sound,
    `card.silent`, `level: "silent"`."""
    out = dict(payload)
    out["aps"] = dict(payload.get("aps", {}))
    out["aps"].pop("sound", None)
    out["aps"]["interruption-level"] = "passive"
    out["aps"]["category"] = "card.silent"
    out["level"] = "silent"
    return out


def _level_apns(level: str) -> dict[str, Any]:
    if level == SYSTEM_CARD_LEVEL:
        return SYSTEM_CARD_APNS
    return LEVEL_APNS.get(level, {})


def sound_name_for_card(
    level: str, subject_kind: str = "", label: str = "",
    escalation_sound: str = "urgent",
) -> str:
    """Per-family/level sound name from the app's .caf catalog."""
    if level == "urgent":
        return f"{escalation_sound}.caf"
    if subject_kind in ("stranger", "known", "person") and label == "person":
        return "at-the-door.caf"
    if label == "package":
        return "package-delivery.caf"
    return "general.caf"


def build_card_key(
    *, camera: str, subject_kind: str, subject_id: str, source: str = "detection"
) -> str:
    """The card key -- stable per ongoing subject, and also the APNs
    `apns-collapse-id`.

    **Zone is deliberately not part of identity.** An earlier version keyed
    on `{camera}:{zone}:{subject_kind}:{subject_id}`, matching the design
    brief's literal example -- but a tracked object that gains or changes
    zone mid-lifetime (a car first seen with no zone, then entering
    `parking_spot`) got a *new* card instead of mutating its existing one,
    observed live on the first supervised run
    (`alley-wide:_:thing:...-m0d7oe` then `alley-wide:parking_spot:thing:...
    -m0d7oe`, same track). That breaks the one-card-per-subject invariant
    the whole pipeline exists to provide. Zone is still carried on every
    payload (`zone_name`) and still drives mutation classification when it
    changes the routed level -- it's context, not identity.

    `subject_id` must survive Frigate re-detections of the *same* subject:
    for a tracked object that is the Frigate `track_id` (stable for the
    object's lifetime, per `situations.py`'s existing use of it); for an
    opening (garage door, gate) it is the opening/zone's configured id, since
    those have no track id at all. A system card (`source == "system"`) has
    no subject or place -- it is keyed on camera + a fixed reason instead
    (e.g. `"front:system:offline"`), so two different system conditions on
    the same camera never collide.

    The key is opaque to the app except for one documented rule: the camera
    is always the first `:`-separated component.
    """
    if source == "system":
        return f"{camera}:system:{subject_id}"
    return f"{camera}:{subject_kind}:{subject_id}"


def advance_card(
    existing: Card | None, new_level: str, *, card_key: str, now: float, resolved: bool = False,
) -> tuple[Card, str, bool]:
    """The pure state transition at the heart of the pipeline.

    Returns `(new_card, mutation, sound)`. `new_card` is always persisted by
    the caller, even for `SUPPRESSED` (as a closed row, so the *next*
    evaluation for this key -- unmuted -- correctly reads as a fresh
    `create` rather than an enrich of a card that no longer exists
    conceptually). Sound accounting (`cards.should_sound`) is applied here,
    against the card *before* this mutation's sound is added to its budget.
    """
    mutation = classify_mutation(existing, new_level, resolved=resolved)

    if mutation == SUPPRESSED:
        base = existing if existing is not None else Card(
            card_key=card_key, level=new_level, created_at=now, updated_at=now, state_since_at=now,
        )
        return (
            replace(base, level=new_level, updated_at=now, resolved=True, closed=True),
            mutation,
            False,
        )

    if mutation == RESOLVE:
        # Level is unchanged -- "resolved" reports how long the *last* state
        # held, not whatever level this call happened to re-evaluate with.
        base = existing if existing is not None else Card(
            card_key=card_key, level=new_level, created_at=now, updated_at=now, state_since_at=now,
        )
        return replace(base, updated_at=now, resolved=True, closed=True), mutation, False

    if mutation == CREATE:
        card = Card(
            card_key=card_key, level=new_level, peak_level=new_level,
            created_at=now, updated_at=now, state_since_at=now,
        )
    else:
        assert existing is not None
        state_since = now if mutation in (ESCALATE, DEESCALATE) else existing.state_since_at
        peak = existing.peak_level
        if _level_index(new_level) > _level_index(peak):
            peak = new_level
        card = replace(
            existing, level=new_level, peak_level=peak,
            updated_at=now, state_since_at=state_since,
        )

    sound = should_sound(card, mutation, new_level)
    if sound:
        card.sound_count += 1
        card.last_sound_at = now

    return card, mutation, sound


def apply_urgent_resound(card: Card, *, now: float) -> Card:
    """Spend the one urgent-only re-sound. Caller has already confirmed
    `cards.urgent_resound_due`; this just books it."""
    return replace(card, resound_count=card.resound_count + 1, last_sound_at=now, updated_at=now)


def build_card_payload(
    card: Card,
    mutation: str,
    *,
    sound: bool,
    subject_kind: str,
    place_class: str,
    label: str = "",
    camera: str,
    zone_name: str,
    glyph: str,
    primary: str,
    secondary: str,
    event_ts: float,
    media: str | None = None,
    deep_link: str | None = None,
    la_active: bool = False,
    escalation_sound: str = "urgent",
    encounter_id: str = "",
    cameras_path: list[str] | None = None,
    thread_by_encounter: bool = False,
    event_id: str = "",
    event_label: str = "",
    duration_s: float | None = None,
    started_ts: float | None = None,
    ended_ts: float | None = None,
    first_event_id: str = "",
    event_camera: str = "",
    merged_into: str = "",
    zones_path: list[str] | None = None,
    cameras_count: int | None = None,
    subtitle: str = "",
) -> dict[str, Any]:
    """The full APNs body for one card mutation (`docs/apns-payload-spec.md`).

    `subtitle` (wording round 4) is the path the visit took ("Alley →
    Parking Area → Charger"); sent as `aps.alert.subtitle` only when
    non-empty, so the app's extension can fill an empty slot itself.

    `first_event_id` is the Frigate event the story began with, on the card's
    own `camera`, and `started_ts` when that story began. Together they are
    where a tap should land: on a card that re-entry reopened, `event_id` is
    the track that reopened it, not the one the visit started with. Additive.

    Visit rows (`push.encounter_merge`), all additive: `event_camera` names
    the camera `event_id` is on when that is not the card's own `camera`;
    `merged_into` rides the ephemeral resolve of a card that was folded into
    the visit's card and names that card's key; `zones_path` and
    `cameras_count` are the zones crossed in order and how many cameras saw
    the visit.

    `event_id` is the Frigate event id this mutation is about, on the card's
    own `camera`; `event_label` that event's Frigate label. Both additive and
    omitted when unknown; `label` is never sent without `event_id`. An event id
    is an opaque Frigate key, not an identity: no name, handle, person id or
    sub_label ever rides this payload.

    `interruption-level` comes from the *card's* level, not the mutation --
    a silent deescalate to `quiet` still carries `passive`, since that is
    what the level->APNs table says about the level the card is at now, and
    the app's local notification-center presentation depends on it even when
    there is no sound. `sound` is the one field the caller (which alone
    knows the sound-accounting outcome) must supply rather than derive here.
    """
    interruption_level = _level_apns(card.level).get("interruption_level")
    # Silent enriches: same level, new facts — no new banner/sound (§2).
    if mutation == ENRICH:
        interruption_level = "passive"
        sound = False
    # A *confirmed* Live Activity is the alerting surface for this card:
    # demote the card push to a silent Notification Center entry rather
    # than dropping it, so the history survives even if the LA later dies.
    if la_active:
        interruption_level = "passive"
        sound = False
    alert: dict[str, Any] = {"title": primary, "body": secondary}
    if subtitle:
        alert["subtitle"] = subtitle
    aps: dict[str, Any] = {
        "alert": alert,
        "mutable-content": 1,
    }
    if interruption_level is not None:
        aps["interruption-level"] = interruption_level
    if sound:
        aps["sound"] = sound_name_for_card(card.level, subject_kind, label,
                                          escalation_sound=escalation_sound)
    # Notification-center grouping. By encounter when one is known and
    # `push.encounter_threading` is on (every camera of one crossing lands
    # in a single thread); otherwise by camera, exactly as before.
    aps["thread-id"] = encounter_id if (encounter_id and thread_by_encounter) else camera
    aps["category"] = f"card.{card.level}"

    state_since_ts = round(card.state_since_at, 3)
    payload: dict[str, Any] = {
        "aps": aps,
        "v": CONTRACT_VERSION,
        "card_key": card.card_key,
        "mutation": mutation,
        "level": card.level,
        "subject_kind": subject_kind,
        "place_class": place_class,
        "camera": camera,
        "zone_name": zone_name,
        "glyph": glyph,
        "primary": primary,
        "secondary": secondary,
        "event_ts": round(event_ts, 3),
        "state_since_ts": state_since_ts,
    }
    # Additive, optional (no `v` bump): the encounter this card belongs to
    # and the ordered cameras its story has crossed. Absent when encounters
    # couldn't name one in time -- older app builds ignore both.
    if encounter_id:
        payload["encounter_id"] = encounter_id
    # Additive, optional (no `v` bump): the event the card is about, so a tap
    # can draw its event card from the first frame. Absent when unknown.
    if event_id:
        payload["event_id"] = event_id
        if event_label:
            payload["label"] = event_label
        if event_camera and event_camera != camera:
            payload["event_camera"] = event_camera
    if merged_into:
        payload["merged_into"] = merged_into
    if zones_path:
        payload["zones_path"] = list(zones_path)
    if cameras_count:
        payload["cameras_count"] = cameras_count
    if first_event_id:
        payload["first_event_id"] = first_event_id
    if cameras_path:
        payload["cameras_path"] = list(cameras_path)
    # Additive, optional (no `v` bump): the visit's start on every mutation,
    # its end and length on the resolve, so the app can show a real duration
    # of its own and land a tap on the start of the visit.
    if duration_s is not None:
        payload["duration_s"] = round(duration_s, 1)
    if started_ts is not None:
        payload["started_ts"] = round(started_ts, 3)
    if ended_ts is not None:
        payload["ended_ts"] = round(ended_ts, 3)
    if media:
        payload["media"] = media
    if deep_link:
        # Additive, optional -- no `v` bump. `?t=<state_since_ts>` (same
        # float formatting as the other timestamp fields) lets the app open
        # the camera timeline parked at the moment the card's current state
        # became true, instead of falling back to the review feed.
        payload["deep_link"] = f"{deep_link}?t={state_since_ts}"
    return _fit_to_budget(payload)


def _fit_to_budget(payload: dict[str, Any]) -> dict[str, Any]:
    """Same trim rule as `payload.py`'s `_fit_to_budget`: a user-authored
    copy string is the one unbounded field, and an over-budget push is
    dropped outright by Apple rather than trimmed."""
    if payload_size(payload) <= APNS_MAX_PAYLOAD_BYTES:
        return payload
    payload["primary"] = str(payload["primary"])[:120]
    payload["secondary"] = str(payload["secondary"])[:180]
    payload["aps"]["alert"]["title"] = payload["primary"]
    payload["aps"]["alert"]["body"] = payload["secondary"]
    if payload["aps"]["alert"].get("subtitle"):
        payload["aps"]["alert"]["subtitle"] = str(payload["aps"]["alert"]["subtitle"])[:120]
    if payload_size(payload) > APNS_MAX_PAYLOAD_BYTES:  # pragma: no cover - unreachable today
        logger.warning("push: card payload still over %d bytes after trim", APNS_MAX_PAYLOAD_BYTES)
    return payload


#: Card level -> device-subscription severity (v3 §5.4). Glance and Quiet are
#: `detection`: a device registered at the old `alert` default silently lost
#: every Glance (the 2026-09-22 app bug), hence the registration default is
#: now `detection` too. System cards (`notify`) stay `alert`.
_LEVEL_TO_SEVERITY = {
    "urgent": "alert", "silent": "detection", "quiet": "detection", "log": "log",
    SYSTEM_CARD_LEVEL: "alert",
}
_SEVERITY_INDEX = {"log": 0, "detection": 1, "alert": 2}

_SOUND_RATE_KEY = "_card_sound"

# la_first RESOLVE deferral: the LA's end payload keeps it on the lock screen
# for a 30s dismissal window (build_la_end_payload's dismissal_offset). The
# history row landing during that window reads as a duplicate of the frozen
# LA (user feedback 2026-08-14, second round) -- hold it until the LA is gone.
RESOLVE_DEFER_S = 33.0
_DEFERRED_TASKS: set[asyncio.Task[None]] = set()


def _schedule_deferred_resolve(
    transport: PushTransport, device: Device, *,
    payload: dict[str, Any], collapse_id: str, delay_s: float,
) -> None:
    async def _later() -> None:
        try:
            await asyncio.sleep(delay_s)
            result = await transport.send_situation(
                device, payload=payload, collapse_id=collapse_id, apns_priority=5,
            )
            logger.info(
                "push: deferred resolve row sent device=%s card_key=%s ok=%s",
                device.device_id, collapse_id, result.ok,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "push: deferred resolve failed device=%s card_key=%s",
                device.device_id, collapse_id,
            )

    task = asyncio.get_running_loop().create_task(_later())
    _DEFERRED_TASKS.add(task)
    task.add_done_callback(_DEFERRED_TASKS.discard)


def cancel_deferred() -> None:
    """Cancel any in-flight deferred resolves. Call at shutdown so the
    process doesn't leave dangling tasks (or log "Task exception was never
    retrieved") when the lifespan tears down before a `_later()` fires."""
    for task in list(_DEFERRED_TASKS):
        task.cancel()


def urgent_banner_allowed(
    conn: Any, device: Device, card_key: str, *, now: float, cooldown_s: float,
    encounter_id: str = "",
) -> bool:
    """Whether this device may get another Urgent banner for this visit: at
    most one per `cooldown_s`, counted per card AND per encounter, so a
    second camera seeing the same person does not send a second banner. A
    card shared by two cameras could also flip between Urgent and Glance
    several times in seconds, and every rise used to send a time-sensitive
    push. Books the banner when it allows one; asking again at the same
    `now` (the Live Activity alert and the card push of one mutation) gets
    the same answer."""
    if cooldown_s <= 0:
        return True
    from marcellus.push import store

    keys = [f"urgent-banner:{card_key}"]
    if encounter_id:
        keys.append(f"urgent-banner:encounter:{encounter_id}")
    marks = ",".join("?" for _ in keys)
    rows = conn.execute(
        f"SELECT situation_id, sent_at FROM push_sends WHERE apns_token = ? "
        f"AND situation_id IN ({marks}) AND sent_at > ?",
        (device.apns_token, *keys, now - cooldown_s),
    ).fetchall()
    if any(float(r["sent_at"]) < now for r in rows):
        return False
    booked = {r["situation_id"] for r in rows}
    for key in keys:
        if key not in booked:
            store.record_send(conn, apns_token=device.apns_token, situation_id=key, now=now)
    return True


def _device_eligible(
    device: Device, *, camera: str, labels: tuple[str, ...], card_level: str,
) -> bool:
    if device.cameras and camera not in device.cameras:
        return False
    if device.labels and not (set(device.labels) & set(labels)):
        return False
    card_sev = _LEVEL_TO_SEVERITY.get(card_level, "log")
    return _SEVERITY_INDEX.get(card_sev, 0) >= _SEVERITY_INDEX.get(device.min_severity, 2)


def _is_snoozed(conn: Any, device: Device, camera: str, *, now: float) -> bool:
    from marcellus.push import store
    snoozed = store.active_snoozes(conn, device.apns_token, now=now)
    return "global" in snoozed or f"camera:{camera}" in snoozed


async def send_card_mutation(
    conn: Any,
    transport: PushTransport,
    devices: list[Device],
    card: Card,
    mutation: str,
    payload: dict[str, Any] | None,
    *,
    subject_kind: str = "",
    place_class: str = "",
    camera: str = "",
    zone_name: str = "",
    labels: tuple[str, ...] = (),
    zones: tuple[str, ...] = (),
    label: str = "",
    family: str = "",
    now: float | None = None,
    demote_tokens: frozenset[str] | set[str] = frozenset(),
    suppress_demoted: bool = False,
    encounter_id: str = "",
    event_camera: str = "",
    cameras_path: list[str] | None = None,
    summary_row: bool = True,
    fallback_out: list[str] | None = None,
    la_available: bool = True,
    brief_quiet_s: float = 0.0,
    record_out: dict[str, Any] | None = None,
    banner_cooldown_s: float = 0.0,
    level_cell: tuple[str, str, str] | None = None,
    urgent_zone: str = "",
    zones_path: list[str] | None = None,
    force_ephemeral: bool = False,
) -> int:
    """Persist `card` and send to eligible devices, honoring per-device
    filtering, snooze, quiet resolves, and the global sounding rate cap.

    `demote_tokens`: apns tokens whose own Live Activity demonstrably covers
    this mutation -- their card push is demoted to passive/silent (sound
    dropped, `interruption-level: passive`), while devices without a working
    LA keep the full alerting card. `mutable-content` and the card's
    `apns-collapse-id` are unchanged, so the app's Notification Service
    Extension still runs and history collapses to one row. Per-device on
    purpose: one device's confirmed LA must not silence another's banner.

    `suppress_demoted`: la_first-only. RESOLVE for a demoted device is held
    until just after the LA's own dismissal window (`_schedule_deferred_resolve`)
    so the durable history row doesn't land on top of the still-visible LA.
    Non-RESOLVE mutations for demoted devices always deliver passive --
    la_first and la_only behave identically there; the NSE must fire to
    pre-warm snapshots for the Live Activity.

    A Glance (`quiet`) card goes only to devices that can't show a Live
    Activity, as a `silent` card (§5.3); `fallback_out`, when given, collects
    the device ids that got that fallback (for the decision trace).
    `la_available` false (Live Activities switched off server-wide,
    `push.delivery_la_enabled`) means no device can show one: every device
    gets the Glance fallback, exactly like a device without LA support."""
    import time as _time

    from marcellus.push import store

    now = _time.time() if now is None else now
    card_store.upsert_card(
        conn, card, subject_kind=subject_kind, place_class=place_class,
        camera=camera, zone_name=zone_name, zones=zones, label=label, family=family,
        encounter_id=encounter_id, event_camera=event_camera or camera,
        cameras_path=cameras_path, level_cell=level_cell, urgent_zone=urgent_zone,
        zones_path=zones_path,
    )
    if payload is None:
        return 0

    # Resolve visibility (alerts-slice2 §E; ladder v3 §5.2): a resolve is one
    # final silent (`.passive`, no sound) update to a row the device already
    # has, so a device that never got a card for this story gets none (see
    # the loop below). A story that never left a kept row -- no Quiet
    # (`silent`) or Urgent card push was ever delivered for it, and no zone
    # override fired -- gets an *ephemeral* one (the app removes the delivered
    # row at once); a story that did keeps a non-ephemeral resolve so its row
    # is replaced in place, never removed (`ephemeral_exempt`).
    if mutation == RESOLVE:
        payload = dict(payload)
        payload["aps"] = dict(payload["aps"])
        payload["aps"].pop("sound", None)
        payload["aps"]["interruption-level"] = "passive"
        # Always explicit, never omitted: the app reads absent as "old
        # sidecar" and falls back to its 24 h sweep, while an explicit false
        # means "kept row, keep indefinitely".
        payload["ephemeral"] = not ephemeral_exempt(card)
        # A Quiet story that came and went inside `brief_quiet_s` is not worth
        # a kept row: its resolve removes it. Urgent rows, Glance fallbacks
        # and zone-override stories are untouched.
        if (
            brief_quiet_s > 0
            and card.peak_level == "silent"
            and not card.zone_override_hit
            and now - card.created_at < brief_quiet_s
        ):
            payload["ephemeral"] = True
        # A card folded into its visit's card: its row goes, whatever it was.
        if force_ephemeral:
            payload["ephemeral"] = True

    # Glance (§5.3): a `quiet` card is a Live Activity and pushes no card --
    # except to a device that can't show one (no push-to-start token, or
    # `la_capable` false, e.g. the Mac), which gets it as a `silent` card
    # (passive, no sound, `card.silent`, kept) instead of nothing.
    glance_card = card.level in GLANCE_FALLBACK_LEVELS
    glance_story = card.peak_level in GLANCE_FALLBACK_LEVELS

    has_sound = bool(payload.get("aps", {}).get("sound"))

    sent = 0
    fallback_sent: list[str] = []
    # For the decisions feed: which devices got a row now, and which get the
    # deferred summary row (after their Live Activity's dismissal window).
    row_devices: list[str] = []
    deferred_devices: list[str] = []
    kept_delivered = False
    fallback_delivered = False
    for device in devices:
        if not _device_eligible(device, camera=camera, labels=labels, card_level=card.level):
            continue
        if _is_snoozed(conn, device, camera, now=now):
            continue
        # No card reached this device, so there is no row to update, and an
        # alert push can't be silent: iOS would file it in Notification Center
        # and the NSE can't drop it. That left a row behind every Glance story
        # (its Live Activity is the whole surface, §5.3) and every Log one. No
        # exception: a resolve never creates a row, zone override or not.
        if (
            mutation == RESOLVE
            and not store.has_delivered_card(
                conn, apns_token=device.apns_token, card_key=card.card_key
            )
        ):
            continue

        dev_payload = payload
        is_fallback = False
        device_la = device.can_live_activity and la_available
        if mutation == RESOLVE and not device_la and card.fallback_row and not force_ephemeral:
            dev_payload = dict(payload)
            dev_payload["ephemeral"] = not ephemeral_exempt(card, fallback_device=True)
        if glance_card or (mutation == RESOLVE and glance_story):
            if device_la:
                if mutation != RESOLVE:
                    continue  # its Live Activity is the Glance surface
            else:
                dev_payload = as_silent_card(dev_payload)
                is_fallback = mutation != RESOLVE
                logger.info(
                    "push: glance fallback -> silent card device=%s card_key=%s "
                    "mutation=%s la_reason=%s",
                    device.device_id, card.card_key, mutation,
                    "device_not_la_capable" if la_available else "la_disabled",
                )
                fallback_sent.append(device.device_id)
        demoted = device.apns_token in demote_tokens
        if demoted and suppress_demoted and mutation == RESOLVE:
            if not summary_row:
                # User turned off the durable history row -- the LA was the
                # whole story, so drop the deferred resolve entirely instead
                # of scheduling it.
                continue
            # The one durable history row still gets written -- just after
            # the resolved LA's dismissal window, not on top of it. Payload
            # is already passive/silent (quiet-resolve block above).
            _schedule_deferred_resolve(
                transport, device, payload=payload,
                collapse_id=card.card_key, delay_s=RESOLVE_DEFER_S,
            )
            deferred_devices.append(device.device_id)
            continue
        if demoted:
            dev_payload = dict(dev_payload)
            dev_payload["aps"] = dict(dev_payload["aps"])
            dev_payload["aps"].pop("sound", None)
            dev_payload["aps"]["interruption-level"] = "passive"
        # One Urgent banner per story per device per cooldown: a repeat
        # inside it still updates the row, passively.
        cooled = (
            not demoted
            and mutation in (CREATE, ESCALATE)
            and dev_payload.get("aps", {}).get("interruption-level") == "time-sensitive"
            and not urgent_banner_allowed(
                conn, device, card.card_key, now=now, cooldown_s=banner_cooldown_s,
                encounter_id=encounter_id,
            )
        )
        if cooled:
            dev_payload = dict(dev_payload)
            dev_payload["aps"] = dict(dev_payload["aps"])
            dev_payload["aps"].pop("sound", None)
            dev_payload["aps"]["interruption-level"] = "passive"
        if has_sound and not demoted and not cooled:
            recent = store.count_sends_since(
                conn, apns_token=device.apns_token, situation_id=_SOUND_RATE_KEY,
                since=now - 3600.0,
            )
            if recent >= 10:
                dev_payload = dict(payload)
                dev_payload["aps"] = dict(dev_payload["aps"])
                dev_payload["aps"].pop("sound", None)
                dev_payload["aps"]["interruption-level"] = "passive"
                store.bump_suppressed(
                    conn, apns_token=device.apns_token, situation_id=_SOUND_RATE_KEY,
                )
                conn.commit()
            else:
                suppressed = store.take_suppressed(
                    conn, apns_token=device.apns_token, situation_id=_SOUND_RATE_KEY,
                )
                conn.commit()
                if suppressed:
                    dev_payload = dict(payload)
                    dev_payload["aps"] = dict(dev_payload["aps"])
                    body = dev_payload["aps"].get("alert", {}).get("body", "")
                    dev_payload["aps"]["alert"] = dict(dev_payload["aps"].get("alert", {}))
                    dev_payload["aps"]["alert"]["body"] = f"{body} · +{suppressed} more"
                store.record_send(
                    conn, apns_token=device.apns_token, situation_id=_SOUND_RATE_KEY, now=now,
                )
                conn.commit()

        priority = 10 if bool(dev_payload.get("aps", {}).get("sound")) else 5
        result = await transport.send_situation(
            device, payload=dev_payload, collapse_id=card.card_key,
            apns_priority=priority,
        )
        if not result.ok:
            logger.info(
                "push: card send failed device=%s card_key=%s mutation=%s error=%s",
                device.device_id, card.card_key, mutation, result.error,
            )
        if result.unregistered:
            # 410 Unregistered / 400 BadDeviceToken (spec §5): the token is
            # permanently dead -- drop the row now so the next card doesn't
            # rediscover it (the engine's situation/test paths already do this).
            logger.info(
                "push: pruning device %s after card send (%s)",
                device.device_id, result.error,
            )
            store.delete_device(conn, device.apns_token)
        store.record_card_send(
            conn, apns_token=device.apns_token, card_key=card.card_key, mutation=mutation,
            sent_at=now, ok=result.ok, error=result.error,
        )
        conn.commit()
        sent += 1
        if result.ok:
            row_devices.append(device.device_id)
        if result.ok and mutation != RESOLVE:
            if is_fallback:
                fallback_delivered = True
            elif card.level in PUSHABLE_LEVELS:
                kept_delivered = True
    if (kept_delivered and not card.kept_row) or (fallback_delivered and not card.fallback_row):
        card.kept_row = card.kept_row or kept_delivered
        card.fallback_row = card.fallback_row or fallback_delivered
        card_store.mark_kept_rows(
            conn, card.card_key, kept_row=kept_delivered, fallback_row=fallback_delivered,
        )
    if fallback_out is not None:
        fallback_out.extend(fallback_sent)
    if record_out is not None:
        alert = payload.get("aps", {}).get("alert", {})
        record_out.update(
            title=alert.get("title"), subtitle=alert.get("subtitle") or None,
            body=alert.get("body"),
            collapse_id=card.card_key, thread_id=payload.get("aps", {}).get("thread-id"),
            ephemeral=payload.get("ephemeral"),
            rows=row_devices, deferred=deferred_devices,
        )
    logger.info(
        "push: card mutation=%s level=%s card_key=%s sound=%s devices=%d",
        mutation, card.level, card.card_key, has_sound, sent,
    )
    return sent


async def sweep_urgent_resound(
    conn: Any,
    transport: PushTransport,
    devices: list[Device],
    *,
    now: float | None = None,
    interval_s: float = 120.0,
    enabled: bool = True,
    max_resounds: int = 5,
    payload_for_resound: Any = None,
    muted: bool = False,
) -> int:
    """Check every open `urgent` card for repeating re-sounds (§2). Each
    re-sound counts against the global sounding rate cap.

    `muted` (`mute_sounds`): no repeats are scheduled at all. A re-sound exists
    to sound again; muted, it would only re-post the same alarm. The Alarm
    still arrives once, without sound."""
    if not enabled or muted or payload_for_resound is None:
        return 0
    now = time.time() if now is None else now
    resounded = 0
    for card, context in card_store.list_open_urgent_cards(conn):
        if not urgent_resound_due(
            card, now=now, interval_s=interval_s, enabled=enabled, max_resounds=max_resounds,
        ):
            continue
        card = apply_urgent_resound(card, now=now)
        payload = payload_for_resound(card, context)
        record: dict[str, Any] = {}
        sent = await send_card_mutation(
            conn, transport, devices, card, ESCALATE, payload, now=now,
            subject_kind=context.get("subject_kind", ""),
            place_class=context.get("place_class", ""),
            camera=context.get("camera", ""),
            zone_name=context.get("zone_name", ""),
            # Without these the upsert blanked the story's label and Live
            # Activity family on its first re-sound.
            label=context.get("label", ""),
            family=context.get("family", ""),
            record_out=record,
        )
        # A re-sound is a delivery of its own: record it in the decisions feed.
        event_id = card.card_key.rsplit(":", 1)[-1]
        decision_trace.append(
            conn, camera=context.get("camera", ""), label=context.get("label", ""),
            subject=context.get("subject_kind", ""),
            zones=[context["zone_name"]] if context.get("zone_name") else [],
            place=context.get("place_class", ""), level=card.level, reasons=["resound"],
            event_id=event_id, card_key=card.card_key, mutation="resound",
            zone=context.get("zone_name", ""), sound=True, sent=sent,
            encounter_id=context.get("encounter_id", ""), kind="resound",
        )
        rows = set(record.get("rows") or ())
        decision_trace.annotate(
            conn, event_id,
            delivery={
                **record,
                "devices": {
                    d.device_id: "row" if d.device_id in rows else "nothing" for d in devices
                },
            },
        )
        resounded += 1
    return resounded
