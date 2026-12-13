---
title: "Push notifications"
banner:
  content: "Design note: written alongside the code and may lag behind it. The <a href=\"/marcellus/guide/welcome/\">guide</a> describes current behavior."
---

How the sidecar turns Frigate detections into APNs pushes and Live
Activities. This is the current-state design doc for everything under
`marcellus/push/`; the wire contract for card payloads lives in
`docs/apns-payload-spec.md`.

## The routing model: the four-level ladder (v3)

Full spec: [`docs/ladder-v3.md`](https://helicopterrun.github.io/marcellus/reference/ladder-v3/). One dial per **subject ×
place** answering "what happens?". Subjects are `person` / `vehicle` /
`animal` / `thing` / `package` / `bin` / `opening`; places are `street`
(Public) / `yard` (Grounds) / `doors` (Entrances) / `off_limits`
(Restricted). The old `private` place is retired and read as `yard`. Each
cell holds one of four levels. The user-facing word, the `ladder` wire value
and the engine level (`ladder_policy.LEVELS`, order `log < silent < quiet <
urgent`) differ, because installed app builds still read the engine names:

| Level | `ladder` value | Engine level | What happens |
|---|---|---|---|
| Ignore | `ignore` | `log` | recorded, visible in the app, nothing on the phone (non-person subjects are suppressed outright, traced as `off`) |
| Quiet | `silent` | `silent` | passive push, never a sound, row kept in Notification Center |
| Glance | `glance` | `quiet` | Live Activity only — no card push, banner or sound |
| Urgent | `urgent` | `urgent` | time-sensitive banner, sound per mute and budget |

`notify` is retired from routing; legacy input `notify` is translated to
`silent` at the boundary. System cards (test pushes, the Connection Doctor
round trip) are a separate path and still send an active push with sound.

In the settings document, **`ladder` is authoritative** (7 subjects × 4
places, values `ignore | silent | glance | urgent`). `outcomes` (the old
five-word grid) and `routing_table_v2` (old levels) are still served but are
**derived** from `ladder` on every normalize, so installed app builds keep
working:

| `ladder` | `outcomes` | `routing_table_v2` |
|---|---|---|
| `ignore` | `log` (person) / `off` (others) | `log` |
| `silent` | `notify` | `notify` |
| `glance` | `glance` | `quiet` |
| `urgent` | `alarm` | `urgent` |

The legacy `private` column in both is the `yard` value. A PUT from an
older client with no `ladder` key has its `outcomes` (or `routing_table_v2`)
translated into `ladder` (`off`/`log` → `ignore`, `notify` → `silent`,
`glance` → `glance`, `alarm` → `urgent`; `private` merges into `yard`,
louder wins). If a body carries both, `ladder` wins. An Ignore cell for a
non-person subject is enforced as **pre-evaluation suppression**:
`apply_settings` collects those cells into `ladder_policy.set_off_cells` and
the evaluator answers `SUPPRESSED` before any nudge could raise the result.
Ignore for a person is plain `log` and can still be nudged.

**Zone overrides outrank table cells** — including Ignore cells. An
explicit per-zone rule is the user's most specific statement.

The legacy `routing_table` (subjects `stranger`/`known`/`animal`/`thing`)
is still stored and validated for old clients; `startup` migrates a v1-only
file to v2 once (`migrate_v1_to_v2`: `person` := stranger row, `vehicle` :=
thing row bumped one tier at doors/off_limits, `recognition` inferred from
the stranger/known gap), and a v2 file to v3 once (see "Migration to v3").
The evaluator uses the table derived from `ladder`.

**Recognition** (`recognition.known_person` / `known_vehicle`, one of
`off` / `relax_one` / `relax_to_quiet`; `relax_one` drops one step,
`relax_to_quiet` caps at Glance) replaces the old `known` subject
row: a recognized subject relaxes the person/vehicle cell rather than
routing through a separate table row. `probe_recognition_available` checks
Frigate's config for face recognition and LPR so the app can hide the
controls when the capability doesn't exist.

## Event sources

`push/mqtt.py` subscribes to `frigate/reviews` and `frigate/events` over
MQTT (not `/api/events` polling). `frigate/available` is watched so a
Frigate outage is distinguished from "no devices matched";
`offline_silence_s` of broker silence triggers the same back-fill path
(`GET /api/events?after=...`) used on reconnect. Broker disconnects
reconnect with capped exponential backoff (`compute_backoff`).

Division of labor between the two topics, measured against this deployment:
`frigate/reviews` publishes only on *data* changes (a person standing still
generates no traffic), so it is the sole authority on whether anything is
push-worthy; `frigate/events` (~0.2–0.5s per object) carries
`current_zones` — live occupancy that drops a zone on exit — so dwell,
loiter, and resolution come from there. Backfilled events have no
`severity`; they are treated as `severity="alert"` (the conservative
choice) with the event's own `label` used for label filtering.

### A second source: UniFi Protect doorbell rings

`push/unifi_protect.py` owns a second, independent event source: a
websocket subscription to a UniFi OS console's Protect Integration API
(`/proxy/protect/integration/v1/subscribe/events`), turning "ring" events
into calls into `push/doorbell.py`. It does not feed the attention ladder
above -- a doorbell ring skips the card pipeline, the ladder, and
the rate limiter entirely and goes straight to a `doorbell.ring` payload
(`docs/apns-payload-spec.md` § "A fourth family"), because a ring is a
person at the door, not a detection to weigh subject×place odds on. See
[the UniFi Protect guide](https://helicopterrun.github.io/marcellus/guide/unifi-protect/)
for setup and troubleshooting.

## The attention ladder (evaluation)

`push/ladder.py` answers one question, statelessly: given a detection
snapshot, how loud is it? Output is one engine level (`log` / `silent` /
`quiet` / `urgent`) or `SUPPRESSED`. All
policy is data in `ladder_policy.py` — the live subject × place `TABLE`,
`OFF_CELLS`, `ZONE_OVERRIDES`, `WORRY_REASONS` / `CALM_REASONS` nudges,
`DANGEROUS_ANIMAL_LABELS` (reclassify as stranger/person),
`SYSTEM_CARD_LEVEL`. `policy_settings.apply_settings` rebinds these module
globals; `ladder.py` reads them at call time, so a settings PUT is live on
the very next evaluation with no cache to invalidate.

Evaluation order: mute → system-card short-circuit (`source == "system"`
has no subject/place and returns a fixed level) → safety exceptions
(`audio_safety`, `ai_flagged` → unconditional `urgent`) → dangerous-animal
reclassification → zone override (replaces the table result outright,
bypassing nudges/floor/caps — "always" is the point) → Ignore-cell
suppression (non-person subjects) → base table lookup → one net worry/calm
nudge (`animal` never nudges; recognized subjects never nudge up) →
child-hazard-zone floor (a person there is raised to at least Glance) →
street/unconfirmed-detector caps (at most Glance) → quiet-hours hold
(below).

**The nudge stops at Glance.** One step per evaluation over `log < silent <
quiet < urgent`, but a worry nudge never produces `urgent`: nudging up from
Glance stays Glance, and a cell already at Urgent stays Urgent (calm can
lower it). Escalation over time follows the same ceiling, so behaviour alone
takes a story to Glance at most. Urgent comes from the table, a zone
override, a Restricted place or a safety trigger.

**Quiet hours `hold_urgent`.** Applied last. During the window Urgent is
held at Glance (modifier `quiet_hours_hold`), except for place `off_limits`
and safety triggers.

To change built-in policy: edit `ladder_policy.py`, then run
`pytest tests/test_push_ladder.py`. `fixtures/ladder/ladder_cases.json` is
the golden suite — hand-authored, one row per precedence rule; a policy
change that alters a case's outcome must update its `expected` value
deliberately, in the same commit.

### Subject and place classification

`delivery_wire.classify_subject` is a deliberate MVP: `person` +
`sub_labels` (known if present, never the reverse), `_VEHICLE_LABELS`,
`_ANIMAL_LABELS`, else `thing`. `classify_place` checks the user's
`settings.zone_classes` first, then `policy_settings.guess_zone_class` — a
name heuristic checking doors → off_limits → street → yard
patterns in that order (most specific/alarming first; the order resolves
real collisions like "front_entry_person" and "sidewalk"; names that used to
map to `private` — back, side, rear, alley, fence — now map to `yard`),
falling back to
the camera name, defaulting to `yard`. Tightening either is a data change
in `delivery_wire.py`, never a change to `ladder.py`.

## Cards: the delivery pipeline

`push/cards.py` (pure), `push/card_store.py` (sqlite), `push/delivery.py`
(payload + orchestration), `push/delivery_wire.py` (wire-up), gated by
`push.delivery_enabled`.

A **card** is the unit of user-facing state: one card per ongoing subject.
Five detections of the same person over two minutes mutate one card.
`card_key` is stable and doubles as the `apns-collapse-id`:

```
{camera}:{subject_kind}:{tracked_object_id-or-opening-id}
{camera}:system:{reason}
```

Zone is deliberately **not** part of identity (a live run showed a car
crossing into a zone forking two cards when it was); zone travels on every
payload as `zone_name` and drives mutation classification, not identity.

### Mutation classification

Each new ladder evaluation against a card key is classified
(`cards.classify_mutation`):

| Mutation | Condition | Push |
|---|---|---|
| `create` | no existing (or closed) card | push at the routed level (Quiet passive, Urgent time-sensitive with sound per budget); Glance pushes no card |
| `enrich` | same level, new facts | silent, same collapse id |
| `escalate` | new level > old | alert with sound, subject to the budget |
| `deescalate` | new level < old | silent, same collapse id |
| `resolve` | explicit `resolved=True` signal | silent, never a sound |
| `suppressed` | ladder returns `SUPPRESSED` | no push; card closes |

`resolved` is never derived from the level — a `thing` at a non-street
place can evaluate at Glance or above, so "the subject is gone" must be an
explicit signal. It rides on `frigate/events`' object `end` message
(`handle_delivery_resolve`). Mute beats resolve.

#### Resolve visibility (alerts-slice2 §E)

A device that was sent a card for the story gets one final push when it
resolves: quiet (no sound, `interruption-level: passive`), same
`apns-collapse-id` as the story it's closing. A device that was never sent one
gets nothing, because it has no row to update and an alert push would create
one (iOS files it and the NSE can't drop it). So a Glance story leaves a device
with a Live Activity no Notification Center row. A zone override is the one
exception, below. Whether that push is **ephemeral** (`ephemeral: true` — the app removes the delivered
row from Notification Center at once) depends on whether the story ever
left a kept row:

`ephemeral = not kept_row and not zone_override_hit`

`kept_row` is sticky on the card (`push_cards.kept_row`): true once any Quiet
(`silent`) or Urgent card push was delivered for the story — even if it was
later lifted to Glance. A Glance story that reached a device without Live
Activities as a silent fallback card sets `fallback_row` instead, which keeps
the resolve row on those devices only.

| Story | Zone override ever hit | Resolve |
|---|---|---|
| this device was sent no card (e.g. Glance only, with a Live Activity) | no | no push |
| sent a card, but never a Quiet/Urgent one | no | `ephemeral: true` — removed, scoped to the event's lifetime |
| delivered a Quiet (`silent`) or Urgent card | — | `ephemeral: false` — row replaced in place, body `"…left after 4 min"` (`"…tracked for 4 min"` for a vehicle lost where it stands), kept until the person opens or clears it |
| any | yes | `ephemeral: false` |

`ephemeral` is always explicit, never omitted — an app reading it absent
treats the row as coming from an old sidecar and falls back to its own 24h
sweep, while an explicit `false` means "user-visible story, keep it around
until the user acts or the sweep ages it out".

### A vehicle that has not moved

A vehicle gets no card until its track has moved
(`delivery_vehicle_hold_stationary`, on by default). The detector sometimes
starts a new track on a car that is already parked, holds it for a few
minutes and drops it; routing only looks at subject, place and zone, so that
used to arrive as a new vehicle row and close as "left after 6 min".

- Movement is read from the object stream's `path_data`: the larger of the
  horizontal and vertical shift of the box's bottom-centre, as a fraction of
  the frame, since the object last stood still (`TrackState.moved_frac`). It
  is zeroed whenever Frigate reports the object `stationary`, so a car that
  drove in hours ago and has been parked since counts as not moved.
  Frigate's `stationary` flag alone is not used as evidence of movement: it
  is `false` for the first seconds of every new track, and it flips on
  parked cars when the box jitters.
- Below `delivery_vehicle_min_move_frac` (default `0.1`) the event is held:
  no card, no Live Activity, no row, and one `suppressed` decision with stage
  `stationary_vehicle`. The held event is kept in memory, and the first
  object update that shows enough movement runs it through delivery, so the
  card is created the moment the vehicle moves, at its normal level.
- A track the object stream has said nothing about is never held (there
  would be no later signal to release it on). A track that already has a
  card is never held either.
- The resolve of a vehicle card says `left after …` only when the vehicle
  left: its last position is within `delivery_vehicle_edge_frac` (default
  `0.05`) of a frame edge, it is outside every zone it had been in, or it was
  still moving when the track ended. Otherwise the body reads
  `tracked for 6 min` (`brief sighting` under 5 s).

Vehicles only. People, animals and packages are delivered as before.

### Sound accounting — the entire anti-spam policy

Sound at most twice per card: once at `create` (only if `urgent` — Quiet
and Glance never sound), once at the first escalation to `urgent`. Budget is
spent by sounds *emitted*, not beats. Further escalations update level and
content silently. An `urgent` card unhandled after
`push.delivery_urgent_resound_s` (default 120s) may re-alert exactly once
(`push.delivery_urgent_resound_enabled`, its own sweep loop in
`server.py`); this third sound doesn't touch `sound_count`. Settings-side,
`mute_sounds` and `quiet_hours` (below) can further quiet all of this.

### Level → APNs mapping (delivery table, ladder-v3 §5.1)

| Engine level | Card push | `interruption-level` | Sound | Live Activity | Category |
|---|---|---|---|---|---|
| `log` | no | — | — | no | — |
| `silent` (Quiet) | yes | `passive` | never | no (never a catch-all trigger) | `card.silent` |
| `quiet` (Glance) | no, for a device that can show a Live Activity | — | — | catch-all or family | — |
| `urgent` | yes | `time-sensitive` | default; per mute and budget (no Critical Alerts entitlement; `critical` is never attempted) | family as usual | `card.urgent` |

`SOUNDED_LEVELS` is `urgent`; `PUSHABLE_LEVELS` is `silent` and `urgent`
plus the Glance fallback below (one definition shared by `cards` and
`delivery`). Silent mutations reuse the alert channel with `aps.sound`
omitted and the same collapse id, so the card replaces in place.

**Glance fallback.** A device that cannot show a Live Activity (no
push-to-start token, or `la_capable` false, e.g. the Mac) gets a Glance
story as a Quiet card instead: passive, no sound, `card.silent`, kept. The
decision trace records `glance_fallback` and la_reason
`device_not_la_capable`. With Live Activities switched off server-wide
(`push.delivery_la_enabled: false`) every device gets this fallback (la_reason
`la_disabled`), so Glance never silently delivers nothing.

**Eligibility.** Device registration `min_severity` now defaults to
`"detection"` (it was `"alert"`, which silently dropped Glance for clients
that omitted the field). Level → severity: `urgent` alert; `silent` and
`quiet` detection; `log` log.

### Cross-camera deduplication

Overlapping fields of view mean one physical event can produce a card per
camera. When a fresh `(camera, track_id)` carries a zone,
`_resolve_card_for_track` looks for an open card with the same
`subject_kind` and `zone_name` created within the last 15s
(`_DEDUP_WINDOW_S`); a hit aliases the track onto it
(`push_card_track_aliases`) instead of minting a new card. The merged
card's `camera` stays whichever camera created it; the enriching camera
appears in the copy (`"… · also on {camera}"`). `camera_neighbors` in
settings extends this: declared-adjacent cameras merge same-kind cards even
with disjoint zone sets (symmetric at read time — declaring one direction
is enough). Resolution is asymmetric: an aliased track resolving drops its
alias silently; only the owning track's resolve closes the card.

### Encounter-aware push

Encounters (`docs/encounters.md`) already know that the alley-wide review
and the stairway-wide review three seconds later are one crossing. Push
uses that directly. `PushEngine.handle_event` resolves the review's
encounter *synchronously* before delivery — `EncounterService.link_now`
run through `asyncio.to_thread` under
`push.encounter_link_timeout_s` (0.25s) — because a payload needs the id
before it is built. On timeout or error the push goes out exactly as it did
before this feature (per-camera card, camera `thread-id`) and the log is
rate-limited to once a minute; the ordinary queued `on_review` worker links
the review a moment later regardless, and the two paths are idempotent
(`store.upsert_atom` only ever re-homes a sealed-donor or lone-founder
atom).

Two flags, independently useful:

- `push.encounter_threading` (default **on**) — presentation only. The APNs
  `thread-id` becomes the encounter id instead of the camera, so every
  camera of one crossing collapses into a single Notification Center group,
  and the payload carries `encounter_id`. Cards stay per-camera.
- `push.encounter_merge` (default **off**) — routing. A later camera's
  review of the same encounter is aliased onto the card the first camera
  already opened: one card, one collapse id, one notification that updates
  in place. With the flag off the would-be merge is logged at DEBUG
  (`"encounter_merge would have routed <track> onto <card_key>"`) so real
  duplicates can be counted against it before switching it on — the same
  validation shape `geometric_dedup` used.

#### One row per visit

With `push.encounter_merge` on, a visit that crosses cameras keeps one
Notification Center row, and `/v1/capabilities` reports
`push.visit_rows: true`.

- **Key.** The row is the first camera's card under its ordinary key,
  `{camera}:{subject}:{track_id}`, which is also the collapse id. No new key
  format exists; clients treat `card_key` as opaque and group by
  `encounter_id`.
- **Later cameras** send a passive `enrich` of that row. `camera` stays the
  first camera; `event_id` names the later camera's track and
  `event_camera` its camera. From the second camera on the title names
  where the visit started and where the subject is now
  ("Person · Alley to Parking Area") and the body counts cameras.
- **Level.** The row holds the highest level any live track of the visit
  supports. A row that is or was Urgent because of a zone its title does not
  name says so in the body ("was at Charger"). "Not this" lowers the cell
  that set the level, not the latest camera's.
- **Late link.** The encounter link has `encounter_link_timeout_s`. When it
  misses, a second camera opens a row of its own. The next evaluation that
  knows the encounter folds every other open card of the visit into the
  oldest delivered one: each folded card gets a `resolve` with
  `ephemeral: true` and `merged_into: <surviving card_key>`, its tracks are
  re-routed, and the survivor's update follows. A card that never learned
  its encounter is still found, through the tracks the linker has put in
  the encounter. Two encounters merged while their cards are open fold the
  same way. Rows whose card has resolved are never rewritten.
- **End and reopen.** The row resolves when the last track of the visit
  ends; that resolve is the visit's close and carries `cameras_path`,
  `zones_path`, `cameras_count`, `duration_s`, `started_ts`, `ended_ts`.
  Nothing is sent when the encounter seals. A new sighting the linker puts
  in the same encounter reopens the row for up to
  `delivery_visit_reopen_max_s`. Inside
  `delivery_urgent_banner_cooldown_s` the reopen is a silent update; after
  it the row starts over at the bottom of the ladder, so a return to Urgent
  can alert again, once.
- **Counters** (`/v1/push/status` `counters`): `encounter_merge.applied`,
  `.reopened`, `.folded`, and `.shadow` while the flag is off.

Routing order in `_resolve_card_for_track`: track alias → **encounter** →
zone/geo dedup → natural key. The encounter step is gated on subject
family (`encounters.linker.family_of` over the card's stored label and the
event's), so the person and the car they arrived in can share an encounter
without sharing a card. A card that has already resolved or closed is never
a merge target: the encounter's story does not reopen — the new review
mints its own card and is grouped by `thread-id` instead.

An encounter-stamped card records `cameras_path` (ordered distinct cameras,
first-seen order, persisted as `cameras_path_json`). Once it holds two or
more entries the notification body *becomes* the path — `"Alley Wide →
Stairway Wide → Gate Walkway"`, capped at four entries with a leading `…` —
replacing the `" · also on X"` suffix, which stays for ordinary
(non-encounter) zone/geo dedup merges. A camera-crossing update on an open
card is an ordinary ENRICH (visible, no re-sound) unless the ladder itself
says ESCALATE; no new mutation kind was added. `apns-collapse-id` remains
the card key.

`encounter_id` and `cameras_path` are additive payload fields (no `v` bump)
and additive Live Activity content-state fields, exactly like
`extra_stories`: both stay off the wire when absent, so a single-camera
story's content state is byte-identical to before.

### Payload contract

`docs/apns-payload-spec.md` is the versioned (`"v": 1`) contract:
`card_key`, `mutation`, `level`, `subject_kind`, `place_class`, `camera`,
`zone_name`, a semantic `glyph` id (icon mapping is client-side),
`primary`/`secondary` copy (state-what-is-true grammar), `event_ts`,
`state_since_ts`, optional `media`/`deep_link`, and optional
`event_id`/`label` (the Frigate event the mutation is about, on the card's
own camera, and its Frigate label; omitted after a cross-camera merge and on
re-sounds). Zone display names in copy:
the sidecar-edited `zone_names` setting wins, Frigate's `friendly_name` is
the fallback, humanized key last (`policy_settings.zone_display_name`).

`media` is minted on `create`/`enrich` only (never
escalate/deescalate/resolve): a handle is minted and the thumbnail
pre-warmed concurrently with the send — a slow or failed Frigate fetch
costs the notification its image, never its existence. `media` is one
complete URL built from `push.external_base_url` (omitted until set);
Frigate itself stays LAN-internal and the sidecar re-hosts the snapshot
behind the handle.

## Live Activities

`push/live_activities.py` (pure) plus `_deliver_live_activities` in
`delivery_wire.py`, gated by `push.delivery_la_enabled` (default on, only
reachable through `push.delivery_enabled`).

**Three tokens.** The device's alert token carries ordinary pushes.
`push_to_start_token` (one per install, on the registration) creates
activities. A per-activity token, uploaded via `POST
/v1/push/activity/token` once iOS mints it, carries updates and the end —
iOS rejects update/end on the push-to-start token. There is always a window
where an activity is on screen the sidecar cannot yet update; updates
resume on the next observation. A card that resolves before its token
arrives is flagged `pending_end` and the token-upload route sends the
deferred end immediately (`end_activity_if_card_closed`).

**Families** (`should_start_activity`, gated by the per-family booleans in
`settings.live_activities`): `package`, `bins`, `openings` (with
`opening_picks` — empty means "nothing curated yet, everything qualifies",
not "nothing qualifies"), `person` (starts at Glance or Urgent), `person_restricted` (any level at
`off_limits`), and an `activity` catch-all. The catch-all starts for any
Glance-level story with no native family, or when Live Activities are the
sole surface; a Quiet (`silent`) card never starts one. The content-state
`level` never carries `silent`. Relevance score: urgent 1.0, quiet 0.5,
log 0.25.

**Glance / la_only.** A Glance ladder cell is la_only applied per cell:
the card runs a Live Activity and pushes no card banner. The global `live_activities.la_only` flag does the same for
every pushable card — starts carry no sound, updates never carry an alert
dict, the urgent re-sound is silent. Both `la_only` and
`live_activities.delivery` (`la_first` | `notifications`) are **sticky**
across PUTs that omit them, because the app's settings model round-trips
through a fixed Codable type that drops unknown keys.

**Lifecycle.** `start` (push-to-start token, on a qualifying create;
carries `attributes` / `attributes-type: "ElsinoreActivityAttributes"` —
the exact Swift type ActivityKit routes by) → `update` (per-activity token,
on later mutations, silent by construction) → `end` (on resolve;
`dismissal-date` is timestamp + 30 so the resolved state shows briefly).
`content-state` field names are snake_case to match the Swift `CodingKeys`:
`level`, `mutation`, `glyph`, `primary`, `secondary`, `elapsed_seconds`,
`deep_link_card_key`, `thumbnail_handle`, `thumbnail_revision` (the same
handle the card push's `media` uses — no second handle per snapshot).
Updates are rate-limited per activity (`_LA_UPDATE_MIN_INTERVAL_S`, 3s) and
delta-gated (in-memory previous-state snapshot; a restart just means the
first post-restart push always goes out). `camera_headings` /
`camera_layout` / `secure_area` / `map_scale_ft` in settings feed the LA's
heading chip and map trail (`derived_camera_heading` projects "toward home"
from drawn geometry; an explicit heading always wins) — display only, never
routing.

Activities live in the `push_activities` table keyed on
`(apns_token, situation_id, track_id)` — one activity per (device, card),
which a nullable column on `push_cards` could not represent. The track id
is parsed from `card_key`'s final component, so cross-camera dedup keeps
updating the same activity. `DELETE /v1/push/activity/token/{activity_id}`
drops the row when the app ends the activity locally.

## Situations (retired — Phase 5 §1)

The situations pipeline (situation-only evaluation and the v1
camera/label/severity dispatch that preceded it) is retired: the
card/attention-ladder pipeline above (`push/delivery_wire.py`) is the only
alert path, and no review or object message emits a situation push. The
server no longer reads or stores situations: registrations carrying a
`situations` array (older app builds) are still accepted and the key is
ignored; new builds omit it. The `push_devices.situations` column is dead
(left in place; SQLite on CI cannot drop columns). What survives, for
back-compat: the starter library (`GET /v1/push/situations/library`) still
serves, `POST /v1/push/test/{situation_id}` always answers 404
`situation_not_found`, `situations_accepted` in the registration response is
always 0, and the relay route `/v1/relay/situation` is kept (it carries every
card payload now; the name is an external contract). The situation and Live
Activity payload builders (`push/payload.py`, `push/activity.py`) remain,
unused, as the wire-shape record (see `docs/apns-payload-spec.md`).

## The settings document

`push/policy_settings.py` owns the shape, defaults, validation,
persistence (`config/push_settings.json` — JSON, not YAML, because the app
PUTs JSON and YAML type coercion on the way back out is a bug factory), and
application. Top-level keys, per `default_settings()`:

| Key | Contents |
|---|---|
| `v` | `SETTINGS_VERSION` (3), bumped only on breaking shape changes |
| `ladder` | **authoritative** subject × place → `ignore \| silent \| glance \| urgent` (7 subjects × 4 places) |
| `outcomes`, `routing_table_v2` | derived from `ladder` on every normalize, served for older app builds (see above) |
| `routing_table` | legacy v1 (stranger/known) table, kept for old clients |
| `recognition` | `known_person` / `known_vehicle`: `off` \| `relax_one` \| `relax_to_quiet` |
| `zone_classes` | zone → place class (user-confirmed); a stored `private` reads as `yard` |
| `zone_names` | zone → display name for notification copy; wins over Frigate's `friendly_name` |
| `zone_overrides` | `{zone: {subject: level}}`, level `log \| silent \| quiet \| urgent` (`notify` accepted → `silent`) — outranks everything but mute/system/safety |
| `live_activities` | per-family booleans, `opening_picks`, `delivery`, `la_only` (unknown keys kept) |
| `escalation_sound`, `mute_sounds` | sound tuning |
| `quiet_hours` | `null` or `{start, end, mode}` (HH:MM, wrap-around ok; `hold_urgent` \| `mute_sounds`; input `cap_quiet` is stored as `hold_urgent`) |
| `camera_neighbors` | camera → adjacent cameras, for cross-camera dedup |
| `camera_headings` | camera → unit `{dx, dy}` "toward home" vector (LA heading chip) |
| `camera_layout` | camera → `{x, y[, azimuth, fov]}` on the layout map |
| `secure_area`, `map_scale_ft` | drawn secure rectangle and map scale (world projection) |
| `camera_optics` | camera → `{hfov, mount_ft, tilt_deg[, vfov, faces, lens, note]}` rig facts — seeded once from `optics.DEPLOYMENT_SEED` at startup, edited via /cameras onboarding; feeds `ground.camera_ground` |
| `floorplan` | `null` or `{ext, w, h, uploaded_at, calibration}` — the uploaded layout-map background (`POST/GET/DELETE /v1/push/floorplan`); `calibration` remembers the drawn scale-reference line, `map_scale_ft` stays the operative scale |

`validate_settings` returns human-readable errors; unknown *top-level*
fields are ignored (forward compat), but an unknown subject/place/family
key inside a known block is a 400 — those vocabularies are closed, so a
typo there is more likely a client bug than a field the sidecar hasn't
learned. `normalize_settings` merges a partial document onto defaults so an
older-shaped file works forever; empty zone-override rows are dropped on
save. `zone_overrides` outer keys are unrestricted (the user may configure
a zone before it exists in Frigate); the inner vocabulary is closed.
`save_settings` is write-then-rename; `load_settings` falls back to plain
defaults on a missing or corrupt file rather than failing every evaluation.

### Settings sync: `GET`/`PUT /v1/push/settings`

`GET` returns the *live, applied* policy (`get_active()`), never an
independent disk read, so it can never show something other than what the
evaluator is using; a fresh install's first `GET` creates the file. The
response wraps `settings` with derived, read-only context so the app needs
no second call: `available_cameras`, `available_zones` (each with cameras,
`guessed_class`, `friendly_name`), `available_openings`, `derived_headings`,
`placement_deployments`, `recognition_available`.

`PUT` validates, normalizes, persists, and applies immediately (a `ladder` that is present must be complete for person/vehicle/animal/thing; package/bin/opening rows are optional, absent = keep stored)
(`apply_settings` → `set_table` / `set_off_cells` / `set_zone_overrides`;
everything else is read via `get_active()` per card event). Config-side
keys the app has no UI for (`camera_neighbors`, `camera_headings`,
`camera_layout`, `zone_names`, `camera_optics`) are sticky unless
explicitly sent, as are `la_only` and `delivery`; `secure_area` /
`map_scale_ft` / `floorplan` distinguish absent (sticky) from explicit
null (clear). `placement_deployments` in the `GET` response is the
settings-backed `camera_optics` table under its historical name.

`GET /v1/capabilities` advertises `push.ladder_version: 3` (additive); the
app uses `ladder` only when it sees it, otherwise it treats the sidecar as
v2.

### Migration to v3

In `startup()`, once, when the stored file's `v` < 3 (or `ladder` is
absent): copy the file to `<settings path>.v2.bak` (never overwriting an
existing backup), then normalize and save with `v = 3`. A v3 file is left
alone. Rules: `ladder` is built from stored `outcomes`; `private` merges
into `yard` (louder cell wins); `zone_classes` `private` → `yard`;
`zone_overrides` `notify` → `silent`; `quiet_hours.mode` `cap_quiet` →
`hold_urgent`; everything else carried over.

## Decision trace and the tuning loop

`GET /v1/push/decisions` serves `push/decision_trace.py`: a durable log in
the sidecar SQLite DB (`push_decisions`, 30-day retention, 200 served max
per page, `before`/`card_key` cursor+filter) of routing decisions, one per
event pre-fanout, newest first — a restart no longer loses the trail. Each
entry: `id`, `ts`, `camera`, `label`, `subject`, `zones`, `place`, `level` (`off` for a suppressed Ignore, else `log`/`silent`/`quiet`/`urgent`),
`reasons`, `event_id`, plus `stage`, `modifiers`, `card_key`, `mutation`,
`zone`, `sound`, `sent` (and, once annotated, `family`/`la_started`/
`la_reason`) and a `silenced` field computed at read time against
`push_silences`. `la_reason` is `open_activity` when no start or update was
sent for the decision because the device's Live Activity was already open
and counts the story; that device's `devices` outcome is `live_activity`.
`title` and `body` are the words of the decision whichever surface showed
them: a Glance decision records the Live Activity's headline and detail
line there, under the same `kind` (`create`, `escalate`, `deescalate`).
Round 4 (2026-12-12) adds, each only when known: `subtitle` (the path, as
sent in `aps.alert.subtitle`); `la_title` and `la_body`, what the device's
Live Activity actually showed, which can be another story's words when that
story is the activity's headline; `picture`, whether the card push carried a
picture; and the reason `identical_skipped` on a decision whose push was not
sent because the row already said the same thing (running time aside) at
that level or louder. Skipped enriches have no decision row of their own;
`/v1/push/status` counts every skip under `push_counters.identical_skipped`.
`stage` names which rule produced the level and
`modifiers` are the nudges/caps applied on top:

| stage/modifier | plain English |
|---|---|
| `muted` | Alerts were paused |
| `system` | Server notice |
| `safety` | Safety exception: always urgent |
| `zone_override` | Your rule for {subject} in {zone} |
| `off_cell` | {subject} in {place} is set to Ignore |
| `stationary_vehicle` | Vehicle has not moved: nothing sent until it does |
| `table` | {subject} in {place} is set to {level} |
| `nudge_up` | raised one step (nobody home / night / approaching …) |
| `nudge_down` | lowered one step (known / leaving …) |
| `child_hazard_floor` | at least Glance: child-hazard zone |
| `street_cap` | capped at Glance: street |
| `unconfirmed_cap` | capped at Glance: detector unconfirmed |
| `quiet_hours_hold` | held at Glance: quiet hours |
| `reclass_dangerous_animal` | treated as a person: dangerous animal |

Append never raises and a write failure is
logged and swallowed rather than dropping the notification it's describing.
This feeds the app's Recent Decisions screen — the tuning loop is: see a
decision you disagree with, see which cell/override/reason produced it,
change that cell (or one-tap **Quiet this** via `POST /v1/push/silence`),
and the next evaluation uses the new policy. Events silenced by an Ignore
cell are traced too (level `"off"`, reason `suppressed`, once per track) —
otherwise the feed goes dark for exactly the cells the user silenced and
there is no evidence trail to dial one back up. A vehicle held for not
moving is traced the same way (level `"off"`, stage `stationary_vehicle`,
reasons ending `suppressed,stationary_vehicle`, once per track). `POST /v1/push/feedback`
logs a per-card verdict (tuning trace only; no routing changes yet).

### Status, silence, and overrides

- `GET /v1/push/status` — one-glance health: `frigate_available` /
  `mqtt_connected` from the live MQTT subscriber, `last_review_at` /
  `last_decision_at` / `last_sent_at` (+ level/card_key) and
  `decisions_since_last_sent` from `push_decisions`, `quiet_hours_active`,
  `devices` registered. Cheap — one or two SQL queries plus in-memory flags,
  no Frigate HTTP round-trip. `paused_until` is always `null`: there is no
  global timed-mute concept, only the per-cell/per-zone silences below.
  Alerts-slice2 §C adds `relay`: `{"last_ok_at", "last_error",
  "last_error_at", "last_status_code"}`, an in-memory, process-lifetime
  record updated by `push/transport.py`'s `RelayTransport` on every relay
  HTTP response (a restart resets it — a "since last restart" snapshot).
  It also carries `last_auth_issue` / `last_auth_issue_at`: "relay rejected
  credentials (HTTP 401)" or "no relay credential for device and no
  relay_key configured" (see "Relay authentication").
- `POST /v1/push/silence` — `{"card_key": ...}` drops the cell that card
  routed through (its zone override, or its ladder cell if it has no
  zone) to `silent` (Quiet), responding `applied: "silent"`, through the same validate → normalize → save → apply
  path as `PUT /settings`, and records a `push_silences` audit row. 404
  `card_not_found` for an unknown key. An optional `level` names the level
  to lower the cell TO, not the card's own level: `ignore` (also `log` or
  `off`) lowers it to Ignore, and anything else, including a card level
  such as `quiet` or `urgent`, means the default, Quiet. It only ever
  lowers, and answers `changed: false` when the cell was already there.
- `PUT /v1/push/overrides` — the fine-grained editor: set or clear one
  `zone_override` cell (`level: null` removes it), or set one `outcome_cell`
  directly (`level` may not be `null` there — a ladder cell always has a
  current value). `level` is `log | silent | quiet | urgent`; legacy
  `notify` is accepted as `silent` and `off` as Ignore. Outcome-cell edits
  write `settings["ladder"][subject][place]`. 422 for a bad `kind`/`level` enum or missing required
  fields for the given `kind`.

## HTTP surface (`routes/push.py`)

All routes share the sidecar's Frigate-session auth (no second credential)
except `GET /v1/push/thumbnail/{handle}`, protected by the handle itself
being opaque, unguessable, and short-lived — the NSE holds no session.

- `PUT` / `DELETE /v1/push/devices/{apns_token}` — idempotent registration
  keyed on the token; the response echoes the client's `schema_version`,
  `situations_accepted` (retired, always 0), and Live Activity readiness.
  The retired `situations` key is accepted and ignored.
  Unknown body fields are accepted, dropped, and logged by name. Omitting
  `snoozes` leaves existing ones alone; explicit `[]` clears them. The
  optional `relay_credential` is stored per device and never returned (see
  "Relay authentication"); like `push_to_start_token`, an empty or absent
  value keeps the stored one.
- `POST /v1/push/devices/{apns_token}/test` — alerts-slice2 §D: sends a
  real **card** payload (`mutation: "test"`, synthetic `card_key`,
  `v:1`/`mutable-content:1`) through the same relay call real cards use
  (`transport.send_situation`), bypassing filters but not environment
  routing. The NSE processes it and can post a receipt exactly like a real
  alert — this is a genuine round trip, not just "APNs accepted the
  request". Recorded in `push_card_sends`; explicitly skips
  `push_decisions` (it isn't a routing decision). Rate-limited to one per
  token per 10s (429 otherwise). 404 means "token not registered"
  (reserved — the released client maps it to a specific message), 503
  `push_disabled`, 502 `test_send_failed`. Response:
  `{"sent": true, "card_key": "test:…", "sent_ts": …}`.
- `POST /v1/push/receipts` — alerts-slice2 §A: batch delivery receipts from
  the NSE (right after handing content to the OS) and the app (flushing
  what the NSE couldn't deliver, or `willPresent` foreground observations).
  Paired against `push_card_sends` by `(apns_token, card_key, mutation)`,
  nearest prior send within 24h (this sidecar's send-side table carries no
  `state_since_ts` to pair on exactly). Duplicates
  (`apns_token`+`card_key`+`mutation`+`state_since_ts`) are ignored via a
  unique index, not errors. Unknown tokens are still stored, never 404.
  Response `{"accepted": n, "matched": m}`. 30-day retention.
- `GET /v1/push/devices/{apns_token}` — alerts-slice2 §B: registration
  facts plus send/receipt stats over a window (`window_days`, default 7,
  max 90): `sent`/`received` counts, `median_latency_s`/`p90_latency_s`
  (nearest-rank percentile over paired receipts), `last_sent_at`/
  `last_received_at`, `last_send_error`/`last_send_error_at`. 404 for an
  unknown token.
- `GET /v1/push/situations/library`, `GET /v1/push/sounds` — starters
  (legacy, see "Situations (retired)") and the sound catalog (keyed on `app_version`; the `.caf` assets ship in the
  app bundle).
- `POST /v1/push/snooze`, `DELETE /v1/push/snooze/{scope}` — **deprecated**,
  superseded by `registration.snoozes` (full-state replace on every device
  PUT); kept one release. Scopes: `global`, `situation:<id>`,
  `camera:<name>` (per-device — snoozing the iPad must not quiet the
  iPhone). Expiry is a timestamp, not a scheduled job.
- `POST /v1/push/test/{situation_id}` — **retired**: always 404
  `situation_not_found` (kept so an old app build's test button gets a clean
  answer rather than the Frigate proxy).
- `POST /v1/push/activity/token`, `DELETE /v1/push/activity/token/{id}` —
  Live Activity token upload / local-end teardown (see above).
- `GET /v1/push/thumbnail/{handle}`, `GET /v1/push/handle/{handle}` —
  pre-warmed snapshot bytes; handle → `{camera, event_id, snapshot_url}`.
- `GET /v1/push/decisions`, `GET`/`PUT /v1/push/settings`,
  `POST /v1/push/feedback` — see above.
- `GET /v1/push/status`, `POST /v1/push/silence`, `PUT /v1/push/overrides`
  — see "Status, silence, and overrides" above.

## Privacy model and the relay

The relay's inputs for v1 pushes are exactly `{device_token, environment,
handle, server_id, severity}` — no camera name, label, or anything
content-bearing reaches the transport layer. Camera/label/thumbnail are
only available after the NSE redeems the handle from the user's own server;
the handle→event mapping never appears in the APNs payload. Snapshots never
transit the relay at all — the sidecar pre-warms a ~320px/q60 thumbnail
under the handle for 24h and the NSE fetches it locally.

The transport is an interface (`push/transport.py`): `LogTransport` (the
default, `push.transport: mock`, what every test runs against) and
`RelayTransport`, which posts to
[elsinore-push-relay](https://github.com/helicopterrun/elsinore-push-relay)
(a Cloudflare Worker holding the one team-bound APNs key). Four relay
routes, because they differ in exactly the fields the relay controls:

- `/v1/relay/push` — v1-shape, relay templates the text by severity.
- `/v1/relay/test` — fixed test text, no `handle`, no `mutable-content`.
- `/v1/relay/situation` — sidecar-built full APNs body forwarded verbatim
  (a situation's title is user-authored; a severity template can't produce
  it). The relay signs the JWT, sets topic/push-type/priority, validates
  `payload.aps`, and 422s anything over 4KB. Card payloads ride this route
  too (`send_situation`). The relay forwards these bytes in flight without
  persisting, logging, or inspecting them — "content-free *at rest*".
- `/v1/relay/liveactivity` — `apns-push-type: liveactivity`, topic
  `<APNS_TOPIC>.push-type.liveactivity`, `event: start|update|end` so the
  relay can validate shape (a start must carry `attributes`). Delivery
  hints ride as `apns_priority`/`apns_expiration` (underscores — the
  relay's key spelling; hyphenated keys are ignored).

**`prod` vs `production`.** This sidecar's API, its DB CHECK constraint,
and the spec all spell it `prod`; the relay's wire API spells it
`production` and 422s anything else. `RelayTransport` translates at that
one boundary so `prod` stays the only spelling everywhere else here.
Registration requires the app to state `environment` explicitly (read from
its own `aps-environment` entitlement) — sandbox and production APNs are
different endpoints and it is never inferred. The test-push route
deliberately keeps environment routing so a black-holed mismatch fails
visibly there.

**`apns-collapse-id` is capped at 64 bytes** (Apple, and the relay
truncates rather than rejects). `build_collapse_id` trims from the head and
keeps the track id whole, so two subjects 30s apart never share a collapse
id.

## Relay authentication (per-install credentials)

The relay accepts either of two credentials, and the sidecar sends whatever
it has:

1. **Per-install credential (preferred).** When `GET /v1/capabilities` shows
   `push.relay_credentials: true`, the Elsinore app obtains an opaque
   credential from the relay for this install and includes it as
   `relay_credential` in its normal `PUT /v1/push/devices/{apns_token}`
   registration. The sidecar stores it on that device's row
   (`push_devices.relay_credential`) and sends
   `Authorization: Bearer <credential>` on every relay call made for that
   device. Live Activity sends (start, update, end) use the credential of
   the device row the activity belongs to (`push_activities.apns_token`).
2. **Shared `push.relay_key` (legacy).** Sent as `x-relay-key` whenever it is
   configured, alongside the Bearer header if both exist. It is now optional:
   needed only for a self-run relay that does not issue credentials, or for
   app versions that predate them.

The credential is opaque to the sidecar. A registration value is accepted
only if it is non-empty, starts with `v1.`, is at most 2048 characters and
is printable ASCII without spaces; anything else is ignored (warning logged,
no value) rather than failing the registration. Empty keeps the stored value,
so a re-registration that races ahead of the app's credential fetch does not
blank a working one.

**Transport `auto` (default).** `push.transport` is `auto`, `relay` or `mock`.
`auto` is decided per send: a send goes to the relay when `relay_key` is set or
the target device has a stored credential, and is logged and dropped (the mock
behaviour) otherwise. A device that registers a credential therefore starts
receiving pushes with no restart. The wrapped relay transport keeps its own
retries, circuit breaker and `RELAY_HEALTH`. `GET /v1/push/status` reports
`transport`, `transport_effective` (`relay` or `mock`) and, when `auto` has
nothing to send through, `transport_note`: "no device has supplied a relay
credential yet ...". Explicit `relay` and `mock` behave exactly as before.

A device with neither a credential nor a configured `relay_key` (under explicit `relay`) is skipped:
nothing is sent unauthenticated, and `relay.last_auth_issue` in
`GET /v1/push/status` records it (the log line is rate-limited to one per
five minutes). A relay `401` is recorded as `relay rejected credentials`
(`last_auth_issue`, `last_error`, `last_status_code: 401`); it does not prune
the device and does not count toward the circuit breaker, since the relay
answered. With `transport: relay` and an empty `relay_key`, startup logs a
WARNING (not an error): pushes are authenticated only for devices whose app
supplied a credential.

**Privacy.** The credential lives only in the sidecar's own database. It is
never returned by any endpoint (device detail, status, decisions feed,
capabilities), never written to logs (registration logs only
`relay_credential=present|absent`), and is excluded from `repr` of the
in-memory `Device`.

## Failure modes

- A `410`/`400` from the transport is a permanent dead token: the device
  row is pruned immediately (`push/engine.py`), never retried. This is the
  primary cleanup path — the app can't promise to DELETE before uninstall.
  The exceptions are Live Activity tokens: a dead `push_to_start_token`
  (start send answered 410/400) is cleared on the device row, which stays
  registered, so it is not retried on every update; a dead per-activity
  update token drops that activity record.
- A retryable relay failure (network error, 5xx, 429) gets bounded in-request
  retries with exponential backoff and jitter (`transport.py:40-68`,
  `compute_retry_delay` — 0.5s/1.5s/4.5s... capped, or the relay's own
  `Retry-After` capped at 5s) up to `relay_retry_attempts` (default 3) before
  giving up on that one send. There is still no *durable* retry queue behind
  it: once those in-request attempts are exhausted the send is abandoned and
  left for the next live event, not persisted for a later replay — the
  system degrades to no notifications, not a crash.
- A missing/corrupt settings file falls back to defaults, never a failed
  evaluation.
- Every thumbnail failure path costs the notification its image, never its
  existence; a thumbnail/handle miss is a 404 and the alert delivers
  without an image.
- MQTT outages reconnect with backoff and back-fill the missed window.

## Tests

- `tests/test_push_ladder.py` + `fixtures/ladder/ladder_cases.json` — the
  evaluator's golden suite (hand-authored precedence rows).
- `fixtures/ladder/delivery_cases.json` + `tests/test_push_delivery.py` —
  golden *sequences*: ordered snapshots against one card key with an
  expected `(mutation, level, sound, push)` per step.
- `tests/test_push_cards.py` / `test_push_card_store.py` /
  `test_push_delivery_payload.py` — classifier, sound budget, persistence,
  payload/orchestration against `LogTransport`.
- `tests/test_push_live_activities_wire.py` — family detection, payload
  shapes, and full lifecycles including token-race and dedup cases.
- `tests/test_push_policy_settings.py` / `test_push_settings_routes.py` /
  `test_push_delivery_wire.py` — settings defaults, validation, the
  zone-guessing heuristic, persistence, that `apply_settings` changes real
  evaluation output, and the HTTP surface end to end.

Note for tests: `ladder_policy.TABLE`'s built-in literal and
`policy_settings.DEFAULT_ROUTING_TABLE` are deliberately separate
baselines; a real deployment always runs `policy_settings.startup` from
`server.py`'s lifespan, so the distinction is invisible in production.
`tests/conftest.py` snapshots and restores `ladder_policy.TABLE` around
every test.
