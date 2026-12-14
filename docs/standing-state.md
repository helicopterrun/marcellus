---
title: "Standing state (shadow mode)"
---

Marcellus can remember things that sit still, starting with parked vehicles.
Today it forgets an object a few seconds after the camera stops reporting it,
and everything is lost on a restart. This feature keeps a small table of
**standing items** so a client can later draw them as footprints on the
ground.

**Status: shadow mode.** The tracker records items and writes one log line
per change. **Nothing is served**: there is no route and no capability for it,
and `GET /v1/site/standing` does not exist yet. With the default configuration
nothing is subscribed, polled, created or written.

The rule above all others: never claim something is still there without
saying when it was last confirmed. Every item carries `last_confirmed`, and
an item that cannot be confirmed becomes `unconfirmed`; it is neither kept
silently nor dropped silently.

## Configuration

```yaml
site_model:
  enabled: true
  pack_path: /etc/marcellus/site_pack.json
  standing:
    enabled: false      # track and record (shadow mode when true)
    serve: false        # parsed, unused until the route ships
    poll_s: 60
    confirm_window_s: 150
    vehicle: {park_min_s: 120, merge_ft: 6, unconfirmed_max_h: 12, leave_window_s: 300, leave_move_frac: 0.15}
    package: {merge_ft: 6, merge_window_s: 120, unconfirmed_after_s: 600, max_age_h: 48}   # not used yet
```

Tracking needs `site_model.enabled`, a `pack_path`, `push.enabled` (it reads the
same MQTT `frigate/events` feed) and `standing.enabled`. Without all four it
stays off, and the server logs a warning if `standing.enabled` is set but the
feed is unavailable. `serve` and the whole `package` block are validated but
nothing reads them in this version.

## What it records

One SQLite table, `standing_items`, in the sidecar database:

| Column | Meaning |
| --- | --- |
| `id` | Short id minted here (`s-` and six hex digits), never a Frigate id. |
| `kind`, `label` | `vehicle`; the Frigate label (`car`, `truck`, `bus`, `motorcycle`). |
| `state` | `present`, `unconfirmed` or `gone`. |
| `place_id` | The named place it snapped to, or null. |
| `x_ft`, `y_ft`, `z_ft`, `radius_ft` | Site frame, feet, as in the live feed. |
| `heading_deg`, `length_ft`, `width_ft` | From the place when snapped, else null. |
| `since`, `last_confirmed` | First moment it was standing; last positive evidence. |
| `ended_at`, `end_reason` | Set when `gone`: `left`, `expired` or `replaced`. |
| `unconfirmed_s` | Seconds spent `unconfirmed` while both feeds were healthy; the clock that expires an item. |
| `cameras`, `sources` | JSON: cameras that confirmed it; Frigate event ids feeding it, each `open`, `closed` or `ignored`. |

`gone` rows are kept 30 days for evaluation, then pruned once a day. Each state
change logs one line, with the place id but no coordinates:

```
standing: s-1a2b3c vehicle new->present reason=parked place=bay-1 sources=1
```

## Named places

A site pack may carry a top-level `places` list: parking bays and doors, each
with `id`, `kind` (`parking` or `door`), `x_ft`, `y_ft`, a `radius_ft`, and
optionally `z_ft`, `heading_deg`, `length_ft` and `width_ft`.

A place is a **footprint**: a rectangle centred on (`x_ft`, `y_ft`) whose
`length_ft` runs along `heading_deg` (clockwise from site north; heading 90
lies east-west) and whose `width_ft` runs across it. `radius_ft` is a margin
around the footprint, not a radius around the centre. For example, with a
16 x 7 ft bay heading 90, a point 7 ft east of the centre is inside it, a
point 7 ft north is 3.5 ft outside, and with `radius_ft: 2` only the first
snaps.

A standing vehicle's ground point is the bottom centre of its box, the car's
near edge, which sits several feet from the bay's centre; that is why the
footprint is measured rather than the centre. A point snaps to the place whose
footprint is nearest (0 inside it) provided that distance is within the
place's margin; ties go to the nearer centre. Doors use the same rule, and a
place without a size is a point with a margin. A snapped item takes the
place's position, heading and size. Outside every place it keeps its own placed
point, an uncertainty radius from range (as in the live feed) and no heading.

An item recorded without a place is matched once when Marcellus starts and
again on each confirmation (so a place added to the pack later is picked up),
and logs one line such as `standing: s-1a2b3c vehicle place ->bay-1`. If two
live items turn out to be at the same place they are merged: the one that stood
first is kept (with its `since`), the other ends as `gone` with reason
`replaced`.

A malformed entry is skipped with a single warning per load; an unknown kind is
skipped quietly.

## The rules, in plain words

- **Becoming standing.** A car, truck, bus or motorcycle that Frigate marks
  stationary for `park_min_s` becomes a candidate. Its ground point is the
  bottom centre of its detection box (not the last path point), placed with
  the site pack, then snapped to a place if one is in reach.
- **Merging.** A candidate within `merge_ft` of a live item, or snapping to
  the same place, joins that item instead of making a new one. Two different
  named places never merge, however close they are. This one rule
  covers overlapping events on a camera, one car seen by two cameras, an event
  that breaks and re-opens hours later, and the new events Frigate opens after
  it restarts. `since` never moves.
- **Confirming.** Every update for an open event confirms its item (Frigate
  republishes a still object about once a minute). As a backstop, and at
  start-up, Marcellus lists Frigate's open events every `poll_s`, with a 10
  second deadline. An item is `present` while confirmed within
  `confirm_window_s`, else `unconfirmed`.
- **Leaving.** An event that ends with an end frame after its box moved more
  than `leave_move_frac` of the frame within its last `leave_window_s` means
  the car drove away; with no other open event the item is `gone` (`left`).
  Only motion after the car came to rest counts, so driving in and parking is
  never a departure. Events that all end without that movement (Frigate
  stopped, restarted or lost the detection) hold the item as `unconfirmed`; a
  new candidate at the same spot merges back and makes it `present` again.
  After `unconfirmed_max_h` hours **of healthy feeds** in that state the item is
  `gone` (`expired`). A feed blip pauses that clock; it never restarts it.
- **The poll is a weak witness.** An event that an earlier poll listed and a
  later one no longer does is closed, which at most holds its item; it never
  concludes `left`. A poll that fills its request limit is ignored for this
  purpose, and an event only ever heard over MQTT is not closed by absence. If
  a closed-by-absence event speaks again over MQTT it re-opens. A poll alone can
  attach an unknown event to an item only when the event is old enough to
  have been parked and its box sits in the same spot in two polls in a row; an
  event attached that way can confirm the item but cannot make it `left`
  until MQTT has seen it standing still.
- **Other vehicles change nothing.** Only an event attached to an item (by
  an open event id, or by having stood still there) can end it.
- **Silence is not evidence.** While MQTT is disconnected or Frigate is
  unreachable no item changes state on the clock, and the confirm window
  restarts when the feeds are healthy again.
- **Restarts.** After a Marcellus restart nothing is processed until the stored
  items have loaded (a locked database is retried with backoff and frames are
  dropped meanwhile). Then the open events are listed and re-attached by open
  event id, then by location. Items with no open event become `unconfirmed`,
  never `gone`.
- **Writes and memory.** A transition is written at once; an unchanged
  confirmation at most every two minutes. In memory, an ended event drops its
  position history, closed events and gone items are forgotten after an hour,
  an item keeps at most 40 event ids, each open event at most 256 positions,
  and an open event nobody has heard of or listed for twice
  `unconfirmed_max_h` is closed.

## Not built yet

The route and capability, packages, and an evaluation report. Bins and gates
are out of scope.
