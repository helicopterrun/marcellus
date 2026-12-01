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

## If it goes wrong

Run `marcellus scrub change` by hand. It prints how many sheets and frames it
covered, how many are still waiting (`pending_after`), and any errors. A
non-zero `missing_sheet_files` is harmless: a growing sheet was replaced by a
newer version while the run was reading it, and the next run picks up the new
one.
