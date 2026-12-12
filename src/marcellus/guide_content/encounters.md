---
title: Encounters
section: encounters
order: 1
routes: ["/encounters", "/encounters/{encounter_id}"]
config: ["encounters"]
---

[Encounters](/encounters) groups Frigate review segments into the thing a
person would actually describe: "a raccoon worked its way from the alley to
the shed", "two people and a dog walked past the gate" -- one row instead of
three. It's an overlay: Frigate's `event` and `reviewsegment` tables stay the
source of truth and are only ever read.

Design spec: the repo's `docs/encounters.md`.

An **atom** is one Frigate review segment (one camera's already-bundled
concurrent objects). An **encounter** is an ordered chain of atoms across
cameras and time gaps. Every membership records why it joined ("shared zone
front_garden, 40s gap") and a confidence, so the detail page can explain
itself rather than just asserting a grouping.

Off by default (`enabled`). Turning it on starts two things: a live hook off
the same MQTT review stream push already subscribes to, and a periodic
reconciler that reads `reviewsegment` directly every `reconcile_interval_s`
seconds -- the reconciler is the belt: anything the live hook missed, saw
only partially, or (on a fresh install) everything from the last
`backfill_lookback_s` seconds gets picked up there.

## How linking works

A new atom joins the most confident matching open encounter, or starts a new
one:

- **Same identity** (a shared `sub_label`) joins regardless of camera --
  confidence 0.95.
- **Same camera**, **shared zone name**, or a configured **adjacent**
  camera join with decreasing confidence (0.9 / 0.8 / 0.6), as long as the
  gap since the encounter's last activity is within `gap_s` for the label
  family the new atom and the encounter actually **share** (person/vehicle/
  animal/default, or, for a label with no named family, the label itself --
  a waste bin and a garage door are separate families, not lumped into one
  shared "default") -- three times that allowance on an identity match.
- **Companionship** (0.7): no shared label family needed if the atom's time
  span overlaps the encounter's by at least `min_copresence_s` and the
  camera is the same as or adjacent to one of the encounter's
  `recent_cameras` most-recently-visited cameras -- this is how "person and
  dog together, then the dog alone next door" stays one encounter.
- An encounter's total span is capped at `max_duration_s`; past that (or
  quiet long enough) it's sealed and no longer a linking candidate.
- A **lone founder** -- an atom that started its own encounter because
  nothing matched yet -- can be re-homed into a better-matching encounter
  once a later message shows a real link (e.g. companionship once two
  atoms' spans actually overlap). This only ever moves an atom that's still
  alone in its own encounter; once it shares an encounter with another
  atom, it stays put.

Camera adjacency (`/v1/encounters/adjacency`, and the Adjacency section on
the [Encounters](/encounters) page) comes from Frigate's own zone names: two
cameras sharing a zone name are adjacent. `adjacency` adds edges that
naming misses; `not_adjacent` removes a same-named pair that isn't really
the same ground. Config always wins over the zone-derived graph. Both are
live [Settings](/settings) knobs -- editing either takes effect on the next
reconcile, no restart.

## Reading the pages

The list is the last 48 hours, newest first: camera path (`alley-wide →
shed`), label/identity chips, atom count, and an open/sealed badge. Expand a
row for its atoms -- each with camera, span, labels, zones, and the
`link_reason`/confidence that put it there. The detail page adds links to
each atom's underlying Frigate events.

## Correcting encounters

Each member row on the detail page has three actions, and the page itself
has a fourth:

- **Split out** -- pulls one atom into a brand new encounter of its own. Use
  this when the linker grouped something in that doesn't belong.
- **Move to** -- pins one atom into a specific encounter (by id, typed into
  the field next to the button). Works even if the target is already
  sealed.
- **Undo decisions** -- appears once an atom has any recorded decisions;
  clears them so future automatic linking is no longer biased toward or
  away from a particular encounter (it doesn't move the atom itself).
- **Merge another encounter into this one** -- a page-level form; folds
  every atom from another encounter (by id) into the one you're viewing.

A split or a pinned move is sticky: once you've made it, the linker never
automatically moves that atom again, even across reconcile cycles or a
sealed donor/target. The same actions are available as `/v1/encounters/...`
JSON routes for scripting.

## Feed API

`GET /v1/encounters` is the app's feed: newest first by start time (ties
broken by id, so pages are stable).

| Parameter | Meaning |
| --- | --- |
| `limit` | Rows per page, 1-500 (default 200). Applied after every filter. |
| `since` | Only encounters starting at or after this epoch. |
| `before` | Only encounters starting strictly before this epoch. Page by passing the last row's `start`. |
| `camera` | Only encounters that include this camera. Comma-separated values match any of them. |
| `severity` | `alert` or `detection`: exact match on the encounter's peak severity. Anything else is a 422. |
| `tag` | `notable` or `background` (see below). `notable` also returns encounters that were never stamped. Anything else is a 422. |
| `label` | Comma-separated; matches encounters whose labels or recognised identities include any of them (case-insensitive). |
| `place` | Comma-separated place keys (`street` Public, `yard` Grounds, `doors` Entrances, `off_limits` Restricted; `private` is still accepted and means `yard`): encounters whose most private place is any of them. An unknown key is a 422. |
| `person` | A person id from [Identities](/enrich/clusters) (merged-away ids follow to their survivor; unknown is a 404). Only encounters with a live, not-excluded face sighting of that person on any member event. A 400 while `face_enrich` is off. |

All filters combine with AND.

The default 48 hour window applies only when neither `since` nor `before` is
given; `before` alone has no lower bound.

Every encounter (list and detail) carries a `title`, computed on read and
never stored: "who + route". Who is the recognised identities followed by
the subjects from the labels (people, animals, vehicles, packages), or
"Activity" when nothing is recognisable. A personal name replaces only the
"person" subject ("Chris and dog"); a delivery brand (Amazon, UPS, FedEx,
USPS, DHL) replaces the person and any car, truck, bus or motorcycle
("Amazon and package"). The route is each member's first zone display name
(the camera name when it had no zone) in time order, e.g. "Person and dog ·
Sidewalk → Front Garden → Front Door", "Chris near Front Door" or "Person ·
Gate Face camera". Over four places it keeps the first two and the last:
"A → B → … → Z".

Every encounter also carries `stops`: its members in time order with
consecutive members on the same camera merged into one visit, each
`{camera, zone, start, end, event_id, label}`. `camera` is the raw camera key,
`zone` the first member's zone display name (null when it had none), `start`
the earliest member start and `end` the latest member end (null while any
member is still open). A return to an earlier camera is its own stop; there is
no cap.

`event_id` is the Frigate event id of the stop's lead event on that camera,
picked the way the encounter's `primary_event_id` is: the stop's first
alert-severity member, else its first member with any event, and that member's
first detection. So `primary_event_id` is always one of the stops' `event_id`s
(the camera and label of the encounter's main event are that stop's).
`label` is that event's Frigate label (`person`, `car`, `dog`...), read from
Frigate when the review was linked into the encounter; for older rows it is filled in only when
the member's review had a single label, since a review with several labels
does not say which one its first detection carried. Either is null when not
known (a member with no event ids, or a multi-label review linked before the
label was recorded). A stop's `start`/`end` are its review segments' times,
which can differ by a second or two from the Frigate event's own start/end.

`GET /v1/capabilities` reports `encounters: {enabled, loops, tags,
filters}`; `enabled` mirrors `encounters.enabled`, `loops` is always `false`
for now, `tags` says encounters carry the background/notable tag, and
`filters` lists the feed filters this build understands (`tag`, `label`,
`place`, `camera`).

## Background or notable

Marcellus tags every encounter as **background** (a passer-by you rarely
need to look at) or **notable**, and records the most private place it
reached (Public, Grounds, Entrances or Restricted) and the
loudest answer the alert settings would give it (off, log, glance, notify or
alarm). The `outcome` field still uses these older words: `notify` now means
Quiet and `alarm` means Urgent. The feed carries these as `tag`, `place` and
`outcome`.

The first rule that matches decides, in this order:

1. **Multi camera**: more than one camera saw it.
2. **Left public**: it reached anywhere beyond Public.
3. **Alerted**: your alert settings would do more than just log it.
4. **Recognised**: anyone or anything was recognised by name.
5. **Animal**: an animal was seen. A person together with a dog counts as a
   dog walker, so the dog is ignored.
6. **Lingered**: it lasted at least `linger_s` seconds.
7. **Night**: it began after dark.
8. Otherwise it is background, a passer-by.

The tag is fixed when the visit is recorded and refreshed only when its
members change. Later changes to your alert settings or zones do not rewrite
older encounters; `fsc encounters restamp` re-applies the current rules to
past ones on request. Night means the sun is below the horizon at the spot
set by `latitude` and `longitude`; without them it falls back to 22:00 to
06:00 server time.

## Visit class

Visit class is a second, optional label for visits that include a person. It
says how close the person came to one boundary, such as the edge between an
alley and a parking pad. The class is stored on the encounter (`visit_class`,
with `visit_edge_ft` and `visit_reason`) and written to the log, and it
changes no notification. Use it to check a rule against real visits before
letting anything alert on it. It can also be announced on MQTT, so a home
automation hub can act on it; see below.

You draw the boundary as a line on one camera, the edge camera. Pick the
camera that looks most steeply down on the boundary, and give it its lens,
mount height and tilt on the Cameras page, because distances come from that
camera's view of the ground. Each point of a person's track on that camera is
measured against the line in feet. Other cameras only help decide where the
visit started.

The classes, first match wins:

1. **Resident**: the visit starts at a door. Its first person sighting is on
   a door camera, starts in a door zone, or first appears inside a door
   rectangle on the edge camera.
2. **Car arrival**: first seen well inside the line, shortly after a car
   drove in and stopped inside it.
3. **Unseen**: the edge camera has no track of the person to judge by.
4. **Pass-by**: never came within `near_ft` of the line.
5. **Appeared inside**: first seen well inside the line, with no door or car
   to explain it.
6. **Crossing**: came within `near_ft` of the line, or over it.

The class is worked out again each time the visit gains or updates a member,
so it can change while the visit is still going on. A track that Frigate
picks up late can only be judged from where it was picked up.

### Announcing the class on MQTT

Set `mqtt_topic` and Marcellus publishes a message each time a visit changes
class, on the same broker it reads Frigate's reviews from (so this needs
`push.enabled`). The class is the last part of the topic: with
`mqtt_topic: marcellus/visits`, a crossing goes to `marcellus/visits/crossing`.
A hub can then switch a light on when someone steps over the line, usually
within a few seconds of it happening.

The message is JSON:

| Key | Meaning |
|---|---|
| `encounter_id` | The visit. |
| `class` | The new class, the same word as in the topic: `resident`, `car_arrival`, `unseen`, `pass_by`, `appeared_inside` or `crossing`. |
| `previous` | The class the visit had before, or `null`. |
| `reason` | Why it got this class, e.g. `reached_edge`. |
| `edge_ft` | Deepest point reached, in feet past the line; negative means the person stayed short of it. |
| `camera` | The edge camera. |
| `night` | Whether the sun is down, by the same rule as the notability stamp. |
| `ts` | When the message was sent, in epoch seconds. |

Messages are not retained and go out once per change. A visit can be
announced more than once as its class changes, for example `pass_by` and then
`crossing`. Only visits in progress are announced: one that Marcellus picks
up later, after a restart or an outage, is classified but stays silent. If
the broker is down at that moment the message is lost, and the log says so.

A Home Assistant automation that turns a light on for three minutes at a
night crossing:

```yaml
triggers:
  - trigger: mqtt
    topic: marcellus/visits/crossing
conditions:
  - condition: state
    entity_id: sun.sun
    state: below_horizon
actions:
  - action: light.turn_on
    target:
      entity_id: light.driveway
  - delay:
      minutes: 3
  - action: light.turn_off
    target:
      entity_id: light.driveway
```

### Settings

The knobs live under `encounters.visit_class:` in `sidecar.yml` and need a
restart:

| Field | Default | Effect |
|---|---|---|
| `enabled` | `false` | Master switch for visit class: default off, and with it off no encounter is classified. |
| `edge_camera` | unset | Frigate id of the camera the line is drawn on. Without optics facts for it, nothing is classified. |
| `edge` | `[[0, 0.5], [1, 0.5]]` | The line: two `[x, y]` points in the edge camera's image, each a fraction of the frame from 0 to 1. |
| `inside` | `[0.5, 0.9]` | Any image point clearly on the private side of the line; it tells the two sides apart. |
| `near_ft` | `3.0` | A person who never comes closer to the line than this many feet is a pass-by. |
| `inside_ft` | `5.0` | A person first seen at least this many feet inside the line counts as appearing inside. |
| `car_window_s` | `240.0` | How many seconds after a car drives in a person first seen inside still counts as arriving in it. |
| `cameras` | `[]` | Cameras that see the area. A visit with no person on any of them, or on the edge or door cameras, gets no class. |
| `door_cameras` | `[]` | A visit whose first person sighting is on one of these cameras starts at a door. |
| `door_zones` | `[]` | A visit whose first person sighting starts in one of these Frigate zones starts at a door. |
| `door_rects` | `[]` | Rectangles `[x0, y0, x1, y1]` of the edge camera's image; a track that first appears inside one starts at a door. |
| `mqtt_topic` | unset | Topic prefix to announce class changes under, e.g. `marcellus/visits`. Empty publishes nothing. |

## Retention

Sealed encounters (and their members and decisions) older than
`retention_days` (default 30) are dropped by an hourly prune folded into the
reconciler; unsealed encounters are never pruned regardless of age. Run it
by hand with `marcellus encounters prune`.

## Observations and topology

Each member also carries a best-effort direction guess -- see
[Observations](/guide/observations) for the `first_zone`/`last_zone`/
`direction`/`heading_deg`/`dir_source` fields and the `/v1/observations`
read API that surfaces atoms directly instead of grouped by encounter.

[Camera topology](/guide/topology) covers the learned per-camera-pair
transition times, the `/v1/topology` and `/v1/cameras/{camera}/neighbours`
read APIs, the multi-lane `GET /v1/timeline`, and suggested continuations.

## Geometry (shadow mode)

With a [site model](/guide/site-model) loaded, `geometry: shadow` asks, after
the fact, whether the 3D model agrees with each link. Once a sighting has
ended (30 seconds or more ago), Marcellus replays the tracked positions
around it and compares them with the earlier sightings of the same
encounter. It is record-only: nothing about linking, notifications or the
pages' grouping changes, and without a site model nothing is recorded.

The verdict shows under the member's reason on the encounter pages, and in
the `geometry` field of each member in `GET /v1/encounters/{id}`:

- **agrees**: the two were tracked as one fused object.
- **two places at once**: both were placed at the same moment, clear of
  each other, for at least a second.
- **too far to walk**: the hand-off would need more than a person's or an
  animal's top speed.
- **plausible**: nothing rules the link out.
- **no placements to judge**: one side had no usable positions.
- **probably the same as encounter ...**: a sighting that started its own
  encounter shared a fused object with another encounter that was open then,
  a likely false split.

`GET /v1/encounters/geometry/summary?days=N` (default 14, at most 30) returns
counts by link reason and verdict, plus the latest contradictions and missed
links. The same table appears at the top of [Encounters](/encounters) while
`geometry` is on.

## Configuration

Every knob lives under `encounters:` in `sidecar.yml`. "Live" knobs can be
edited from [Settings](/settings) and take effect on the next reconcile
cycle, with no restart; the others need a restart.

| Field | Default | Live | Effect |
|---|---|---|---|
| `enabled` | `false` | no | Master switch: default off, and with it off nothing links and no reconciler runs. |
| `reconcile_interval_s` | `30.0` | yes | Seconds between reconciler cycles, the belt that catches whatever the live MQTT hook missed. |
| `backfill_lookback_s` | `86400.0` | yes | How far back over `reviewsegment` the very first cycle reaches when no watermark exists yet. |
| `gap_s` | `{animal: 180, person: 90, vehicle: 45, default: 60}` | yes | Max seconds between an encounter's last activity and a new atom, per label family (identity matches get 3x). |
| `max_duration_s` | `1800.0` | yes | Hard cap on one encounter's total span; past it the encounter seals and stops accepting atoms. |
| `recent_cameras` | `2` | yes | How many recently-visited distinct cameras count as "nearby" for the adjacency and companionship checks. |
| `min_copresence_s` | `3.0` | yes | Minimum span overlap for two atoms to count as companions with no shared label family. |
| `adjacency` | `[]` | yes | Extra camera-pair edges (`[[a, b], ...]`) beyond what shared zone names already imply. |
| `not_adjacent` | `[]` | yes | Camera-pair edges to remove despite a shared zone name; config always beats the zone-derived graph. |
| `overlap` | `[]` | no | Camera pairs (`[[a, b], ...]`) that share a view; config wins over the learned verdict. Their "seen together" samples are kept out of walking times. |
| `not_overlap` | `[]` | no | Pairs that never share a view; beats `overlap` and the learner. |
| `overlap_concurrent_max_s` | `1.0` | no | A topology sample with gap at or under this (negative gaps included) counts as seen together. |
| `overlap_min_fraction` | `0.65` | no | Share of a pair's samples seen together at which the learner calls it overlapping (needs `transition_min_samples`). |
| `linger_s` | `60.0` | no | Seconds an encounter must last to be tagged notable ("lingered") rather than a passer-by. |
| `latitude` | unset | no | Property latitude (-90 to 90), used with `longitude` to decide when it is night. Unset: night is 22:00-06:00 server time. |
| `longitude` | unset | no | Property longitude (-180 to 180); see `latitude`. |
| `visit_class` | `{}` | no | Labelling of person visits by distance to a boundary line; see the Visit class section above. |
| `geometry` | `off` | no | `off` or `shadow`. In shadow mode, memberships that ended at least 30 s ago are judged against the site model and the verdict is recorded; links, push and everything else stay unchanged. Needs a loaded site pack. See Geometry below. |
| `retention_days` | `30` | no | Age at which the hourly prune drops sealed encounters; unsealed ones are never pruned. |
| `transitions_enabled` | `false` | no | Whether the learner writes per-camera-pair transition times into `camera_transitions`. |
| `transition_min_samples` | `8` | yes | Samples an edge needs before its own percentiles are trusted (`learned`) rather than defaulted. |
| `transition_max_sample_s` | `180.0` | yes | Discard a transition sample with a bigger gap than this, so one slow crossing can't skew percentiles. |
| `transition_learn_interval_s` | `3600.0` | yes | Minimum seconds between learning scans, which are a full read over `encounter_members`. |
| `transition_learn_window_days` | `14.0` | yes | How many days back the learning scan looks for transition samples. |
| `transition_default_s` | `{p10: 2, p50: 15, p90: 60}` | yes | Fallback percentiles written for an edge with too few samples to learn from. |
| `transition_overrides` | `{}` | yes | Manual per-transition percentiles keyed `"camA>camB"` or `"camA>camB:family"`, written as `source='config'`. |
| `use_learned_gaps` | `false` | yes | Whether the linker's "adjacent" reason actually reads learned stats instead of the flat `gap_s`. |
| `transition_slack` | `1.5` | yes | Multiplier on a learned p90 when `use_learned_gaps` is on, allowing slack beyond the observed 90th percentile. |
| `timeline_max_window_s` | `21600.0` | no | Hard cap (default 6h) on the window one `GET /v1/timeline` request may ask for. |
| `continuation_w_topo` | `0.30` | yes | Continuation scoring weight for whether a real or learned edge connects the two cameras. |
| `continuation_w_time` | `0.30` | yes | Continuation scoring weight for how well the elapsed gap fits learned transition stats. |
| `continuation_w_direction` | `0.20` | yes | Continuation scoring weight for the source's exit-zone direction matching the candidate camera. |
| `continuation_w_class` | `0.20` | yes | Continuation scoring weight for same label vs. merely the same label family. |
| `continuation_min_score` | `0.25` | yes | Below this score a continuation candidate is dropped instead of suggested. |
| `continuation_likely_score` | `0.5` | yes | At or above this score a suggestion is bucketed `likely` rather than `possible`. |

The continuation weights and thresholds are explained in context under
[Camera topology](/guide/topology) "Suggested continuations".

## If it goes wrong

- Nothing appears: check `enabled`, and that `/healthz` reports an
  `encounters` state other than `disabled` (see
  [Troubleshooting](/guide/troubleshooting)).
- Rows linked before a write guard landed can carry a bad `start_time` or a
  missing `end_time`. `fsc encounters repair --dry-run` reports how many;
  drop the flag to fix them (see the [CLI reference](/guide/cli)).
- Old encounters piling up: run the prune by hand with
  `fsc encounters prune`.
