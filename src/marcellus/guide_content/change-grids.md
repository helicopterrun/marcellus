---
title: Change grids
section: daily-review
order: 6
routes: []
config: ["change"]
---

A **change grid** is a small map, one per scrub frame, of where that frame
differs from the frame before it. It is the groundwork for drawing motion over
the reel in the Elsinore app, for scrubbing that skips stretches where nothing
changed, and for suggesting motion masks. The design is in the
[motion visibility spec](https://github.com/helicopterrun/marcellus/blob/main/docs/motion-visibility-spec.md).

## How it works

- A background job (`marcellus scrub change`, every minute from
  `contrib/marcellus-change.service` / `.timer`) reads the sprite sheets the
  [scrub cache](/guide/scrub) has already published. It never decodes video,
  and it runs at a lower priority than the scrub generator and Frigate.
- Each frame is compared with the one before it on a grid of 48 columns. Rows
  follow the camera's shape: 27 for 16:9, 36 for 4:3. Each grid cell gets a
  level from 0 (no change) to 3 (a large change).
- A frame with no frame right before it (the first frame after a recording
  gap) gets **no grid** rather than a guess. So does a frame whose whole
  brightness jumped, such as a cloud or the infrared switch at dusk.
- Grids are stored next to each sheet and deleted with it. An hourly summary
  per camera, split into day and night, is kept longer for tuning.
- Only the 1 s and 5 s tiers get grids; the coarser cadences do not.

Cost measured on a 12-camera install: about 3 ms of CPU per frame, and a few
tens of bytes of disk per frame.

## Configuration

The `change:` config section:

- `enabled` — off by default. Install and enable the timer as well:
  `systemctl enable --now marcellus-change.timer`.
- `levels` — diff thresholds (0–255) for levels 1, 2 and 3 (default
  `[20, 35, 60]`). Lower values pick up video compression noise as change.
- `min_fraction` — the share of a grid cell's pixels that must pass a threshold for the cell to count (default 0.08).
- `grid_w` — grid columns (default 48).
- `global_jump_ratio` — a frame-to-frame brightness ratio above this counts as a whole-frame change with no grid (default 1.4).
- `rollup_retention_days` — how long the hourly summary is kept (default 120).
- `run_budget_s` — wall-clock limit for one run (default 45 s). Each run
  finishes the newest frames first, so a large backlog after enabling is
  worked through over the following runs.
- `noise_max_share` — a grid cell that changed in more than this share of a regime's frames (day or night) over the noise window counts as noisy, and the condensed timeline leaves it out (default 0.25).
- `noise_window_d` — how many days of the hourly summary the noise map is built from (default 7).
- `noise_max_cover` — when noisy cells cover more than this share of the frame, the camera is reported as `noise_dominated` for that regime (default 0.6). That usually means its motion threshold needs raising, not that its noise should be hidden.
- `condensed_max_span_s` — the longest window one condensed-timeline request may cover (default 172800, two days).

## What the app reads

- `/v1/scrub/{camera}/change` lists the grid files for a time range, keyed
  like the sprite sheets they describe. Spans whose grids aren't computed yet
  are listed as `missing`.
- `/v1/scrub/{camera}/activity` gives, for every gridded frame in a range,
  only how much changed (status, strongest level, number of changed cells)
  without the grid itself, about 1% of the bytes. It's for the reel's
  activity strip over long spans. With change grids on, `/v1/scrub/{camera}/sheets`
  also lists each sheet's grid file and how many of its frames are covered.
- `/v1/condensed/{camera}` turns a range into runs: **change** (show every
  frame), **static** (show one frame) and **unknown** (no grid: not computed
  yet, a recording gap, or a whole-frame brightness jump). Unknown is never
  shown as static. Optional `region=x,y,w,h` (0–1 fractions of the frame)
  counts only that area; `ignore_noisy` (on by default) leaves out noisy
  cells.
- `/v1/motion/{camera}/noise` is the per-cell noise map, so the app can show
  what is being left out. Nothing is left out for a regime until it has at
  least 1,000 frames of history.
- `/v1/motion/{camera}/heatmap` is the coarse fallback for footage without
  change grids (older than the scrub cache, or a camera that isn't cached).
  It sums Frigate's own 16×16 per-segment motion heatmaps into buckets of
  `scale` seconds (at least 10, at most 24 hours per request). It needs
  Frigate 0.18 or newer, does not depend on `change.enabled`, and
  `heatmap_since` says when the camera's heatmaps begin.

## If it goes wrong

Run `marcellus scrub change` by hand. It prints how many sheets and frames it
covered, how many are still waiting (`pending_after`), and any errors. A
non-zero `missing_sheet_files` is harmless: a growing sheet was replaced by a
newer version while the run was reading it, and the next run picks up the new
one.
