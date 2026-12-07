"""The card model and mutation classifier (Elsinore Phase 2: delivery pipeline).

Pure logic, no I/O -- like `ladder.py`/`ladder_policy.py`, this module is
testable without a database, a transport, or a running app. `card_store.py`
is the sqlite-backed persistence that wraps it; `delivery.py` is the
orchestration that calls `evaluate_ladder`, classifies the mutation with this
module, and builds/sends the APNs payload.

A **card** is the unit of user-facing state: one card per subject. The same
person producing five detections over two minutes is one card, mutated in
place -- not five pushes. `Card` holds exactly the fields the mutation
classifier and sound-accounting policy need; everything else (camera name,
zone, copy) lives on the caller's side and is threaded through
`delivery.py`'s payload builder instead of duplicated here.
"""

from __future__ import annotations

from dataclasses import dataclass

from marcellus.push import ladder_policy as policy

#: Mutation kinds a new evaluation against an existing (or absent) card can
#: produce. Matches the payload contract's `mutation` field 1:1 except for
#: `SUPPRESSED`, which never reaches a payload -- it tears the card down
#: instead.
CREATE = "create"
ENRICH = "enrich"  # "gains detail": same level, new facts
ESCALATE = "escalate"  # "gets louder": new level > old level
DEESCALATE = "deescalate"  # "gets quieter": new level < old level
RESOLVE = "resolve"
SUPPRESSED = "suppressed"

#: One sound per story: a card that sounded at create doesn't sound again
#: at escalation. If create was silent (a Quiet or Glance level), escalation
#: can still sound. The urgent re-sound cadence is separate
#: (`Card.resound_count`).
SOUND_BUDGET = 1

#: The ONE definition of which ladder levels carry a card push (ladder v3
#: §5.1; `delivery.LEVEL_APNS` derives its `push` flags from this, so the two
#: can no longer disagree). `silent` is a passive, kept Notification Center
#: row; `urgent` the time-sensitive banner. `quiet` (Glance) is a Live
#: Activity and pushes no card -- except to a device that can't show a Live
#: Activity, where it is delivered as a `silent` card instead
#: (`GLANCE_FALLBACK_LEVELS`, `delivery.send_card_mutation`). `log` and
#: `suppressed` never push.
PUSHABLE_LEVELS = ("silent", "urgent")

#: Levels whose card push exists only as the Glance fallback (§5.3): built
#: and sent, as a `silent` card, to devices without Live Activity support.
GLANCE_FALLBACK_LEVELS = ("quiet",)

#: Levels that carry sound on their *own* push (subject to the budget above).
#: Only `urgent` (v3 §5.1): `silent` never sounds, at create or on any
#: mutation, and `quiet` pushes no card at all.
SOUNDED_LEVELS = ("urgent",)


def _level_index(level: str) -> int:
    # `canonical_level`: a card row persisted before ladder v3 may still read
    # `notify` -- §6 translates it to `silent` at this boundary.
    return policy.LEVELS.index(policy.canonical_level(level))


@dataclass
class Card:
    """Server-side, mutable state for one ongoing subject.

    `card_key` is also the APNs collapse id (delivery.py's job to build it
    consistently across re-detections of the same tracked object -- see its
    module docstring for the exact scheme). Everything below is what the
    mutation classifier and sound accounting need to decide the next push;
    copy/camera/zone context is not duplicated here because it changes on
    every mutation and belongs to the caller (`delivery.py` threads it
    through the payload builder instead).
    """

    card_key: str
    level: str
    created_at: float
    updated_at: float
    #: When the *current* level became true. Resets on create/escalate/
    #: deescalate (the state changed); held steady across enrich (same level,
    #: new facts) and resolve (the elapsed time being reported is how long
    #: the resolved state held, not the instant of resolution). This is the
    #: clock the payload's `state_since_ts` reports -- "how long the state
    #: has been true", not since the first detector event ever seen.
    state_since_at: float = 0.0
    #: Highest level this card has ever reached. Used to decide whether a
    #: resolve push is worth sending (§2: quiet-only cards resolve silently).
    peak_level: str = "log"
    #: Sounds already spent against `SOUND_BUDGET` (create + first escalate).
    #: Does *not* include the urgent re-sound, which is tracked separately.
    sound_count: int = 0
    #: True once this card has been marked handled (config-gated, urgent
    #: only) -- stops any further urgent re-sound.
    handled: bool = False
    handled_at: float | None = None
    #: When this card last emitted a sound at all (ordinary budget or
    #: re-sound) -- the clock the urgent re-sound timer measures against.
    last_sound_at: float | None = None
    #: How many urgent re-sounds have fired. Capped by
    #: `push.delivery_urgent_resound_max` (default 5), one every
    #: `push.delivery_urgent_resound_s` while the card stays urgent and
    #: unhandled.
    resound_count: int = 0
    resolved: bool = False
    closed: bool = False  # true after SUPPRESSED or a terminal resolve is acked
    #: Sticky: true once a zone override has fired for this story at any
    #: point in its lifetime (set by the wire-up layer, never cleared).
    #: Read at resolve time to decide whether the final resolve push is
    #: worth keeping around (`ephemeral` payload field in `delivery.py`).
    zone_override_hit: bool = False
    #: Sticky: the most recently minted media handle for this card's
    #: thumbnail (delivery_wire.py's `_media_for`), set by the wire-up layer
    #: only on mutations that mint fresh media (create/enrich) and never
    #: cleared otherwise -- an escalate/resolve mutation mints no media of
    #: its own but the story keeps its picture. `""` means "none minted yet".
    media_handle: str = ""
    #: Sticky (ladder v3 §5.2): a Quiet (`silent`) or Urgent card push was
    #: delivered for this story -- it left a Notification Center row that
    #: stays until opened/cleared, so its resolve is never ephemeral. Set by
    #: `delivery.send_card_mutation`, never cleared.
    kept_row: bool = False
    #: Sticky: a Glance card reached a device without Live Activities as its
    #: silent fallback (§5.3) -- a kept row on *those* devices only.
    fallback_row: bool = False

    @property
    def sound_budget_remaining(self) -> bool:
        return self.sound_count < SOUND_BUDGET


def classify_mutation(existing: Card | None, new_level: str, *, resolved: bool = False) -> str:
    """Classify a new evaluation against the card store's current state for
    this card key. `new_level` is `ladder.SUPPRESSED` or one of
    `ladder_policy.LEVELS`; `resolved` is a separate, explicit signal --
    "the subject is gone" (door closed, package brought inside, camera back
    online) -- because that is not something re-running the ladder can
    infer on its own. A `thing` at a non-street place, for instance, never
    evaluates below `quiet` (`ladder_policy.TABLE`), so there is no `new_level`
    a caller could pass that would mean "resolved" -- the wire-up layer has
    to say so directly, off whatever end-of-object/end-of-condition signal
    the source (Frigate object end, door-closed sensor, `frigate/available`)
    actually provides.

    This function does not decide *whether* to push (that's the level->APNs
    table) or *whether it sounds* (that's `should_sound`) -- it only answers
    "what kind of change is this", which both of those consult.

    Mute beats resolve, matching the ladder's own "mute beats everything"
    rule: a muted, now-gone subject is still reported as `SUPPRESSED`, not
    `RESOLVE`, so it closes the same way every other muted card does.
    """
    if new_level == SUPPRESSED:
        return SUPPRESSED
    if resolved:
        return RESOLVE
    if existing is None or existing.closed:
        return CREATE
    old_idx, new_idx = _level_index(existing.level), _level_index(new_level)
    if new_idx > old_idx:
        return ESCALATE
    if new_idx < old_idx:
        return DEESCALATE
    return ENRICH


def should_sound(card: Card, mutation: str, new_level: str) -> bool:
    """Whether *this* mutation spends a sound, against the per-card budget
    (`SOUND_BUDGET = 1`: one sound per story). A card that sounded at create
    doesn't sound again at escalation; if create was silent (quiet level),
    escalation can still sound. `silent`/`quiet` never sound even when budget
    remains. Deescalate/enrich/resolve never sound by definition. Only
    `urgent` sounds at all (`SOUNDED_LEVELS`).
    """
    if mutation not in (CREATE, ESCALATE):
        return False
    # A system card is not a ladder level: it keeps its own delivery, an
    # active push with sound (v3 §6).
    if new_level not in SOUNDED_LEVELS and new_level != policy.SYSTEM_CARD_LEVEL:
        return False
    return card.sound_budget_remaining


def urgent_resound_due(
    card: Card, *, now: float, interval_s: float, enabled: bool, max_resounds: int = 5,
) -> bool:
    """True if an `urgent` card that hasn't been handled should re-sound.

    Config-gated (`enabled`); fires every `interval_s` while urgent, up to
    `max_resounds` total. Measured from the card's last sound, not creation.
    """
    if not enabled:
        return False
    if card.level != "urgent" or card.resolved or card.closed or card.handled:
        return False
    if card.resound_count >= max_resounds:
        return False
    if card.last_sound_at is None:
        return False
    return (now - card.last_sound_at) >= interval_s
