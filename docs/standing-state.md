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
| `ended_at`, `end_reason` | Set when `gone`: `left` or `expired`. |
| `cameras`, `sources` | JSON: cameras that confirmed it; Frigate event ids feeding it, each `open`, `closed` or `ignored`. |

`gone` rows are kept 30 days for evaluation, then pruned once a day. Each state
change logs one line, with the place id but no coordinates:

```
standing: s-1a2b3c vehicle new->present reason=parked place=bay-1 sources=1
```

## Named places

A site pack may carry a top-level `places` list: parking bays and doors, each
with `id`, `kind` (`parking` or `door`), `x_ft`, `y_ft`, a snapping `radius_ft`,
and optionally `z_ft`, `heading_deg`, `length_ft` and `width_ft`. A standing
item within a place's own radius snaps to it and takes its position, heading
and size. Outside every place it keeps its own placed point, an uncertainty
radius from range (as in the live feed) and no heading. A malformed entry is
skipped with a single warning per load; an unknown kind is skipped quietly.

## The rules, in plain words

- **Becoming standing.** A car, truck, bus or motorcycle that Frigate marks
  stationary for `park_min_s` becomes a candidate. Its ground point is the
  bottom centre of its detection box (not the last path point), placed with
  the site pack, then snapped to a place if one is in reach.
- **Merging.** A candidate within `merge_ft` of a live item, or snapping to
  the same place, joins that item instead of making a new one. This one rule
  covers overlapping events on a camera, one car seen by two cameras, an event
  that breaks and re-opens hours later, and the new events Frigate opens after
  it restarts. `since` never moves.
- **Confirming.** Every update for an open event confirms its item (Frigate
  republishes a still object about once a minute). As a backstop, and at
  start-up, Marcellus lists Frigate's open events every `poll_s`, with a 10
  second deadline. An item is `present` while confirmed within
  `confirm_window_s`, else `unconfirmed`.
- **Leaving.** An event that ends after its box moved more than
  `leave_move_frac` of the frame within its last `leave_window_s` means the
  car drove away; with no other open event the item is `gone` (`left`).
  Events that all end without that movement (Frigate stopped, restarted or
  lost the detection) hold the item as `unconfirmed`; a new candidate at the
  same spot merges back and makes it `present` again. Unconfirmed for longer
  than `unconfirmed_max_h` is `gone` (`expired`).
- **Other vehicles change nothing.** Only an event attached to an item (by
  event id, or by having stood still there) can end it.
- **Silence is not evidence.** While MQTT is disconnected or Frigate is
  unreachable no item changes state on the clock, and the confirm and expiry
  clocks restart when the feeds are healthy again.
- **Restarts.** After a Marcellus restart the stored items are loaded and the
  open events listed; events are re-attached by id, then by location. Items
  with no open event become `unconfirmed`, never `gone`.

## Not built yet

The route and capability, packages, and an evaluation report. Bins and gates
are out of scope.
