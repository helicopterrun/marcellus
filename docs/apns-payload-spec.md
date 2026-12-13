---
title: "Card push payload contract (v1)"
banner:
  content: "Design note: written alongside the code and may lag behind it. The <a href=\"/marcellus/guide/welcome/\">guide</a> describes current behavior."
---

The wire contract the iOS app (Elsinore) and its Notification Service
Extension build against for the attention ladder's delivery pipeline
(`docs/push-notifications.md` § "Attention ladder: delivery pipeline
(Elsinore Phase 2)"). Every push the delivery pipeline sends -- create,
enrich, escalate, deescalate, resolve, and the urgent re-sound -- carries
this shape. It is a **different payload family** from the situations
payload (`push/payload.py`, `docs/push-notifications.md`'s "Situations"
section) and from the Live Activity payloads (`push/activity.py`) -- a
device can receive any mix of the three, distinguished by top-level shape
(`situation_id` vs. `card_key` vs. `attributes-type`), not by a shared
envelope. (The situations family is retired — its builder remains only for
the wire-shape record.)

Retired situations-era fields that no live sender emits any more (only the
unused `push/payload.py` builder still shapes them): `situation_id`,
`aps.category` `situation.<id>`, and the `mute-situation` action. Still on the
wire from live code: the relay route `/v1/relay/situation` (carries every
card payload), `attributes-type` in `push/live_activities.py`, and the
`device:elsinore` collapse id used for the device-level Live Activity.

This payload family covers ordinary alert or silent pushes. Nothing here
starts, updates, or ends a Live Activity (`push/activity.py`).

**Vocabulary note:** the wire speaks the legacy *level* names — `log`,
`quiet`, `notify`, `urgent`. The user-facing outcome ladder maps onto them
before payload building (`glance→quiet`, `alarm→urgent`; `off` suppresses
the event before any payload exists), so no payload ever carries an
outcome name.

## Versioning

`"v": 1`. A breaking change to any field's meaning or a removed field bumps
this; an additive, optional field does not. The app should treat an unknown
`v` as "don't parse the rest of this payload, fall back to the plain
`aps.alert` text" -- never crash on a version it doesn't recognize yet.

## Example

```json
{
  "aps": {
    "alert": {
      "title": "Person near the Charger",
      "subtitle": "Alley → Parking Area → Charger",
      "body": "Running toward the house · 40 s"
    },
    "sound": "urgent.caf",
    "interruption-level": "time-sensitive",
    "mutable-content": 1,
    "thread-id": "e_4c1d9a7b2f0e4a6c8d3b5f7a9c1e2d4f",
    "category": "card.urgent"
  },
  "v": 1,
  "card_key": "alley:person:1785952527.704-first1",
  "mutation": "escalate",
  "level": "urgent",
  "subject_kind": "person",
  "place_class": "off_limits",
  "camera": "alley",
  "zone_name": "alley",
  "glyph": "person.person",
  "primary": "Person near the Charger",
  "secondary": "Running toward the house · 40 s",
  "event_ts": 1785952567.704,
  "state_since_ts": 1785952560.0,
  "encounter_id": "e_4c1d9a7b2f0e4a6c8d3b5f7a9c1e2d4f",
  "event_id": "1785952527.704-first1",
  "label": "person",
  "first_event_id": "1785952527.704-first1",
  "started_ts": 1785952527.704,
  "media": "https://sidecar.local/v1/push/thumbnail/h_9f3a"
}
```

A silent mutation (enrich/deescalate/resolve, or a Quiet card at any
mutation) is the same shape with no `aps.sound` key and
`interruption-level: passive`. A resolve leaves a summary sentence in the row:

```json
{
  "aps": {
    "alert": {
      "title": "Person · Charger to Alley",
      "subtitle": "Charger → Parking Area → Alley",
      "body": "Left toward the Alley after 1 min · 4 cameras"
    },
    "interruption-level": "passive",
    "mutable-content": 1,
    "thread-id": "e_4c1d9a7b2f0e4a6c8d3b5f7a9c1e2d4f",
    "category": "card.urgent"
  },
  "mutation": "resolve",
  "ephemeral": false,
  "duration_s": 70.0,
  "…": "the other fields as above"
}
```

The checked-in fixtures (`fixtures/contract/card_push*.json`) are the exact
bytes; this page explains them.

## `aps`

| Field | Notes |
|---|---|
| `alert.title` / `alert.body` | Mirrors `primary` / `secondary` below. Some clients (widgets, watch complications) read `aps.alert` without parsing custom keys, so the human-readable text is duplicated here rather than assumed derivable. Never empty. |
| `alert.subtitle` | Optional (wording round 4, 2026-12-12). The zones the visit crossed, in order, when there are two or more (`Alley → Parking Area → Charger`; past three, the last three with a leading `…`). Also absent when it would only repeat the two places the title names (`Person · Charger to Alley` over `Charger → Alley`). A person who arrived by car (visit class `car_arrival`) reads `Arrived by car → Front Door`. **Absent** with one zone or none: the app's extension fills an empty subtitle with the zone name when the title does not already say it, so a subtitle the sidecar sends always wins. Not mirrored in a top-level field. |
| `sound` | Present (`"default"`) only when this mutation earned a sound -- see the sound-accounting rule below. **Absent, not `null` or `""`**, for a silent push -- APNs itself treats any present `sound` key as "play something". |
| `interruption-level` | `time-sensitive` (`urgent`), `active` (`notify`), or `passive` (`quiet`). Never `critical` -- there is no Critical Alerts entitlement, and none should be attempted. Reflects the **card's current level**, not the mutation -- a silent deescalate still carries the level it deescalated to. |
| `mutable-content` | Always `1`. Runs the NSE so it can attach `media`'s thumbnail; present even when `media` is absent so a later enrich on the same card can still deliver one. |

| `thread-id` | Notification Center group: the `encounter_id` when one is known and `push.encounter_threading` is on (every camera of one visit in one thread), else the camera name. A resolve keeps the thread its create used. |
| `category` | `card.<level>` (`card.urgent`, `card.silent`, `card.quiet`, ...), from the card's level after this mutation. The app selects notification actions by it. |

The row itself is identified by the `apns-collapse-id` HTTP header, which is
always the `card_key`: every mutation of one card replaces the same row.

## Top-level fields

| Field | Type | Notes |
|---|---|---|
| `v` | int | Contract version, `1`. |
| `card_key` | string | Stable per ongoing subject; also sent as the `apns-collapse-id` HTTP header (not duplicated into the JSON body a second time under a different name). Scheme: `{camera}:{subject_kind}:{tracked_object_id-or-opening-id}`, or `{camera}:system:{reason}` for a system card. **Zone is deliberately not part of it** -- a card's zone can change over its lifetime (`zone_name` below), and the key must not, or the same subject fragments into multiple cards as it moves. Opaque to the app beyond one documented rule: the camera is always the first `:`-separated component. See `delivery.build_card_key`. |
| `mutation` | string | One of `create`, `enrich`, `escalate`, `deescalate`, `resolve`. Never `suppressed` -- a suppressed card sends no push at all (design doc §2). |
| `level` | string | `log`, `quiet`, `notify`, or `urgent` -- the card's level *after* this mutation. (`log`-level cards never reach this payload; see "What never gets here" below.) |
| `subject_kind` | string | `stranger`, `known`, `animal`, or `thing`. Empty for a system card. |
| `place_class` | string | `street`, `yard`, `doors`, `private`, or `off_limits`. Empty for a system card. |
| `camera` | string | Frigate camera name. |
| `zone_name` | string | The zone this card is about; empty if none applies (e.g. a system card, or a detection with no zone). |
| `glyph` | string | A semantic glyph id, e.g. `package.delivered`, `bins.at-curb`, `person.identified`, `gate.open`. **The app maps ids to SF Symbols/custom assets -- the sidecar never sends an icon file name or asset catalog reference.** Unrecognized ids should fall back to a generic per-`subject_kind` icon client-side, not fail to render. |
| `primary` | string | Who and where (`push/wording.py`): the label mix (`Cat`, `Car`, `Person and dog`, `2 people`), or a delivery brand when Frigate's sub_labels name one at send time (`Amazon at the Front Door`), then a place phrase for the zone the subject is in now (`at the Front Door`, `in the Garden`, `near the Charger`, `on NW 49th ST`; `push.copy_zone_phrases` overrides the built-in guess). With no zone, `Car · Stairway Tight camera` (or the configured `@<camera>` phrase). A visit's resolve reads `Person · Charger to Alley` when it began and ended in different zones. A vehicle parked through a person's whole visit (its track began more than 5 min before the visit and it stands still) is left out of the label mix; one that arrived or moved during the visit stays for the rest of it (`Person and car`). A vehicle card always names its vehicle. Kept short (about 30 characters where possible): the expanded Live Activity truncates long titles. This is `aps.alert.title` verbatim. Never contains a person's name, handle or face id, even for a recognized person (they read as "Person ..."): nothing identifying leaves the sidecar via APNs or the relay. |
| `secondary` | string | What they are doing and for how long: direction and pace when known (`Walking toward the house`, `Running toward the house, 30 ft away`, `Passing through`, `Standing at the door`, `Leaving toward the Alley` (only when the zone last seen in is a street zone; else `Leaving the Back Walkway`, `Running off from the Charger`), `Parked`; `Passing by on the street` for visit class `pass_by`), `at night` when the sun is down, then the visit's elapsed time from 5 s (`· 40 s`), or `· still there after 2 min` once the subject has been in one zone that long. A package, bin or opening reads `Seen from the Doorbell camera`: nothing claims delivered, taken, open or closed. The resolve is a summary sentence: `Left toward the Alley after 3 min · 4 cameras` (a street zone last), `Left from the Charger after 32 s` (any other zone last), `Brief visit` under 5 s, `Tracked for 6 min` for a vehicle lost where it stood, `No longer seen after 3 min` for a package. Never empty. This is `aps.alert.body` verbatim. Visit class and the wording's other inputs never change the level. |
| `event_ts` | float | Unix epoch seconds, sub-second precision, stamped the moment this payload was built -- the last timestamp the sidecar controls before the bytes leave for the relay (same rationale as the situations payload's `sent_at`). |
| `state_since_ts` | float | When the **current level** became true -- not since the first detector event ever seen for this subject, and not reset by an `enrich` (same level, new facts) or a `resolve` (reports how long the resolved state held). Elapsed time for `secondary` is `event_ts - state_since_ts`. |
| `media` | string, optional | Snapshot URL for the NSE to fetch and attach (`GET {push.external_base_url}/v1/push/thumbnail/{handle}`, unauth, self-authorizing -- same mechanism as the situations payload's handle, just resolved to a complete URL server-side instead of left to the app). Present on `create`, `enrich` and `escalate` -- the card is still active and the snapshot may improve as Frigate refines the bounding box; an escalate carries its own so the alerting row never depends on the phone's cached picture (2026-12-12) -- and, additively, on `resolve`: since ladder v3 §5.2 a Quiet or Urgent row is kept, and the resolve replaces it, so it carries the event's final snapshot (a fresh handle; the story's last one when no fetch is possible). Never present on `deescalate`, a silent replacement of a row that already has its picture. The picture is of the card's own tracked object, cropped to it with some surroundings and no box drawn (`push.thumbnail_crop`; the full frame when the crop cannot be fetched). Omitted, not `null`, when there is nothing to show -- including when `push.external_base_url` isn't configured. The URL is sent optimistically alongside the push; if the Frigate fetch behind it is slow or fails, the notification simply lands without an image, never without existing at all. |
| `deep_link` | string, optional | `elsinore://card/<card_key>[?t=<state_since_ts>]`. Omitted, not `null`, when there is nothing more specific than "open the app" to link to. The `t` query param is always appended when `deep_link` is present -- same rounded-to-milliseconds float as `state_since_ts` above, formatted identically. With `t`, the app opens the camera timeline parked at that moment; without a `deep_link` at all, it falls back to the review feed. Additive per the versioning rule above -- adding `t` did not bump `v`. |
| `event_id` | string, optional | Additive (no `v` bump). The Frigate event id this mutation is about -- the tracked object whose review, `frigate/events` end or recognition produced it -- on the payload's own `camera`, so the app can draw that event's card from the first frame. **Omitted, not `null`**, when not known: a card that another camera's track enriched after a cross-camera merge (the payload's `camera` is the card owner's, so the contributing camera's event would be the wrong picture), the urgent re-sound, and the Push Doctor test card. An opaque Frigate key, not an identity. On a tracked-object card's `create` it equals the tail of `card_key` (`{camera}:{subject_kind}:{event_id}`): the key is minted from the founding track's Frigate event id and never changes, so on later mutations the tail still names the founding event while `event_id` names the current one. The app should read `event_id`, not parse `card_key`. |
| `label` | string, optional | Additive. The Frigate label of `event_id` (`person`, `car`, `dog`, `package`...): `subject_kind` is a coarser routing class (`vehicle` for car/truck/motorcycle, `animal` for every animal, `thing` for the rest), so it cannot stand in for it. Sent only alongside `event_id`; omitted when the label is not known (no tracked label for the object and a review carrying several labels). |
| `duration_s` | float, optional | Additive (no `v` bump). On `resolve` only: how long the visit lasted, in seconds (0.1 s precision), `ended_ts - started_ts`. The resolve body states the same duration in words (`Left from the Garden after 40 s`, `Left toward the Alley after 3 min`), or `Brief visit` under 5 s. For a vehicle whose track ended where it stood, the wording is `Tracked for 40 s` instead; `duration_s` is the same. |
| `first_event_id` | string, optional | Additive. The Frigate event the story began with, on the payload's own `camera`: the track the card was created for. Equal to `event_id` until another track takes the story over (a re-entry reopens the card under a new Frigate id, and `event_id` then names that newer track). A tap that should open the start of the visit lands on `first_event_id` at `started_ts`; one that should open the latest sighting lands on `event_id`. Omitted for a card not created for a Frigate track. |
| `started_ts` | float, optional | Additive. On every mutation of a detection card: when the visit began -- Frigate's own start for the card's founding track when the track id carries one, else when the card was created. |
| `ended_ts` | float, optional | Additive. On `resolve` only: when the tracked object ended. |
| `event_camera` | string, optional | Additive. Visit rows only (`push.encounter_merge`): the camera `event_id` is on, sent when that is not the row's own `camera` -- a later camera updating the first camera's row, or ending it. |
| `merged_into` | string, optional | Additive. Visit rows only: on the `resolve` (always `ephemeral: true`) of a row that was folded into its visit's row, the `card_key` of that surviving row. The app removes this row; the visit continues under the other key. |
| `zones_path` | [string], optional | Additive. Visit rows only: the zones the subject crossed, in order, as zone ids. |
| `cameras_count` | int, optional | Additive. Visit rows only, on `resolve`: how many distinct cameras saw the visit. |

Size: the two fields add at most ~60 bytes. With the longest realistic values everywhere (64-character camera and zone names, full-length `primary`/`secondary`, a 32-hex `encounter_id`, a five-camera `cameras_path`, `media` and `deep_link`) a card body is about 1.9 KB, under half of APNs' 4 KB (`tests/test_push_delivery_payload.py`).

## Sound-accounting summary (design doc §3)

A push either carries `aps.sound` or it doesn't; the app does not need to
compute the budget itself; the sidecar decides per-push whether this one
sounds. For reference, the rule this contract's `sound`/`mutation`
combinations follow:

- Sound at most **twice** per `card_key`: once at `create` (only if
  `level` is `notify` or `urgent` -- a `quiet` create never sounds), once
  at the first `escalate` past `quiet`.
- Budget is spent by *sounds emitted*, not by mutation count -- a silent
  `quiet` create doesn't spend it, so the card's first-ever `escalate` can
  still be sound #1.
- `enrich`, `deescalate`, and `resolve` never carry `aps.sound`.
- A third, **urgent-only** re-sound may fire once per card if it is still
  `urgent` and unhandled after a configurable interval (default 120s).
  On the wire this looks exactly like another `escalate` push with
  `aps.sound` set and the same `level` as before (the card didn't change
  level, it just re-alerted).
- **Nothing is sent twice** (round 4, 2026-12-12). An `enrich`, `escalate`
  or `deescalate` whose title, subtitle and body match text this row has
  already shown -- ignoring the running time (`· 40 s`, `still there after
  2 min`) -- at the same level or a louder one is not sent at all; the card
  state still moves. A louder level with the same words is sent. A `create`
  and a `resolve` are always sent, and a resolve clears the memory, so a
  reopened row starts fresh. `deescalate` and the `leaving` updates are
  always passive and silent: they replace the row, never sound.

## What never gets here

| Level | Push? |
|---|---|
| `log` | No push at all -- recorded server-side for the timeline/digest (out of scope this phase), never sent. |
| `suppressed` | No push, no card visible client-side. The card closes silently server-side. |

If a card's level is ever `log` or the evaluation is `suppressed`, no
payload of this shape (or any shape) is sent for that mutation.

## A fourth family: `doorbell.ring` (`push/doorbell.py`)

A UniFi Protect doorbell ring is **not** a card-pipeline payload -- it
bypasses the attention ladder, `card_key`/`mutation` vocabulary, and the
sound-accounting budget above entirely (see
[the UniFi Protect guide](https://helicopterrun.github.io/marcellus/guide/unifi-protect/)
and `docs/push-notifications.md` § "Event sources" for why). It is
distinguished on the wire by `aps.category == "doorbell.ring"`.

```json
{
  "aps": {
    "alert": {"title": "Someone's at the door", "body": "Front Door · 6:42 PM"},
    "sound": "default",
    "interruption-level": "time-sensitive",
    "category": "doorbell.ring",
    "thread-id": "doorbell",
    "mutable-content": 1
  },
  "media": "https://sidecar.local/v1/push/thumbnail/h_9f3a",
  "doorbell": {
    "camera": "front_door",
    "protect_event_id": "6183a1b200f1234500005678",
    "ts": 1785952622.704
  }
}
```

- `aps.sound` is always `"default"` and always present -- unlike card
  pushes, a ring is never silent; there is no `quiet`-equivalent level.
- `aps.category` is `"doorbell.ring"` and `aps.thread-id` is always
  `"doorbell"` -- both deliberately used here (unlike the card family
  above), so the app can group all rings in one thread and offer
  ring-specific notification actions by category.
- `media`, when present, is the same top-level handle-URL mechanism the
  card family uses (`push/delivery.py`'s NSE-fetched snapshot) -- here it
  is Frigate's `latest.jpg` for the mapped camera, not an event-specific
  crop, since a ring has no Frigate tracked-object event to snapshot.
- `doorbell.camera` is the Frigate camera name (from `unifi_protect.cameras`
  mapping), `doorbell.protect_event_id` is Protect's own event id (useful
  for correlating with Protect's own UI/logs), and `doorbell.ts` is the
  same unix-epoch-seconds-with-subsecond-precision convention as
  `event_ts` above.
- No `v`, `card_key`, `mutation`, `level`, or any other card-family field
  is present -- this is a separate contract, not an extension of `v: 1`.
- Delivery is recorded in `push_card_sends` like any other send, with
  `card_key = "doorbell:<camera>"` and `mutation = "ring"`, so Push Doctor
  and the receipts table can report on it the same way -- but it is a
  record of the send, not evidence this payload has `card_key`/`mutation`
  keys on the wire.
