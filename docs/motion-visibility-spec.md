---
title: "Motion visibility: change grids, condensed scrubbing, overlays, mask proposals"
banner:
  content: "Design note: written alongside the code and may lag behind it. The <a href=\"/marcellus/guide/welcome/\">guide</a> describes current behavior."
---

**Status:** design spec (2026-12-01). Steps 1–5 are built: §3, §4, and §7's proposals and apply (§7.1–7.3, 7.5, 7.6). §5 is client notes; threshold trials (§7.4) are not built. Companion to `scrub-cache-and-proxy-spec.md`;
everything here inherits its §1 non-negotiables (one base URL, optional always,
`/v1`-versioned, honest data) and its §4.0 contract hygiene. Section references
of the form "scrub §x" point at that document.

## 1. What we're building

Three features. They share one new piece of data.

1. **Motion overlay on playback in Elsinore.** Tint the parts of the frame that
   changed, frame by frame, over the scrub strip and over video playback.
2. **Scrubbing that skips identical frames.** A condensed view of a time range:
   only the frames where something changed, with long static runs collapsed to
   one frame plus a "14 min, nothing" marker. Optionally restricted to a region,
   and ignoring spots that always move (trees, flags, IR noise).
3. **Automatic motion-mask and threshold proposals for Frigate.** Marcellus
   finds busy-but-never-useful areas and noise-dominated cameras, previews the
   effect of a fix, and applies it with one tap.

The shared piece: a **change grid** for every scrub frame. It's a 48×27 map of
where that frame differs from the previous one, computed by the scrub generator
from cells it has already decoded.

### Non-goals

- No new video decoding. Change grids come only from scrub cells already on disk.
- No object detection, ReID, or classification. "Changed" means pixels changed.
- No synthesized imagery. The condensed view is a *subset* of real frames at
  their real timestamps; it never builds composites or invents frames.
- Elsinore's implementation. This spec defines the `/v1` contract plus client
  notes (§6); app work happens in the Elsinore repo.

## 2. Evidence this rests on (measured 2026-12-01)

**Frigate 0.18 already stores coarse spatial motion.** `recordings.motion_heatmap`
(`frigate/record/maintainer.py::_compute_motion_heatmap`) holds, for each ~10 s
segment, a sparse JSON map `{cell_index: count}` over a **16×16** grid of the
detect frame. Index = `row*16 + col`. Count = number of Frigate motion boxes
overlapping the cell during the segment, capped at 255. It is NULL when nothing
moved. It exists only since the 0.18 upgrade (2026-11-04), expires with the
recording, and covers only post-mask motion. Each box fills its whole rectangle,
so the map over-reports. Frigate's own Motion Search uses it to skip segments.

**Share of the last 2 days' segments with any motion:**

| camera | motion | camera | motion |
|---|---|---|---|
| package | 0.2% | street | 9.7% |
| shed | 4.9% | alley-wide | 18% |
| stairway-wide | 5.4% | gate-face | 35% |
| doorbell | 6.5% | gate-walkway | 38% |
| stairway-tight | 6.6% | garden-animal | 65% |
| crows-nest | 9.9% | rooftop-garden | 83% |

So skipping on motion alone shrinks most cameras by 80–99%, but barely helps
the noisy ones. **The region filter and noise suppression (§5.3) are needed from
day one.**

**Mask analysis on the 16×16 heatmap plus object footprints** (Frigate `timeline`
boxes plus `event.path_data` points, rasterised generously):

- **crows-nest:** sky and distant city are busy, and 99% of motion segments have
  no object. Masking the candidate cells would remove 45% of motion intensity
  and make 22% of motion segments motion-free. This is a real win.
- **gate-walkway:** the hot area is a pine tree that overhangs the walkway, and
  every hot cell has had a person footprint in it. The analysis correctly
  refused to mask it. At 16×16 the tree and the path share cells.
- **garden-animal:** 250 objects have been nearly everywhere (234 of 256 cells
  guarded). 93 of them are `person`, which isn't in this camera's
  `objects.track`. A guard of "any object ever" is too blunt.
- **rooftop-garden, street:** `detect.enabled: false`, so "no object explains
  this motion" is meaningless there. Object-yield logic must skip
  detect-disabled cameras.
- **crows-nest and garden-animal** have motion across the whole frame. That's a
  threshold problem as much as a mask problem, and the heatmap can't show what a
  different `threshold` would do.

Conclusions that shape this spec: **finer grid (48×27), multiple thresholds per
frame, a label-aware and frequency-aware safety rule, and exclusion of
detect-disabled cameras from yield logic.** The analysis script is a scratch
one-off, not part of the repo.

## 3. Change grids

### 3.1 Computation

For each scrub cell, cropped from the published sheet image (decoded at half
scale with JPEG `draft`), compared with the previous cell of the same camera
and tier:

1. Convert both to grayscale and box-downscale to `4·G_w × 4·G_h` (192×108). This
   is cheap, and averaging suppresses JPEG block noise.
2. **Normalise global brightness.** Scale the previous frame so its mean
   matches the current one, which stops a cloud, sunrise, or IR switch from
   lighting up the whole grid. If the means differ by more than
   `global_jump_ratio` (default 1.4), mark the frame `global_change` and emit an
   empty grid. That's the equivalent of Frigate's `lightning_threshold`.
3. `ImageChops.difference`, then for each threshold `T_k` in
   `change.levels` (default `[20, 35, 60]` on 0–255), a `point()` binarisation.
4. Box-resize each binary image to `G_w×G_h` (48×27). Each output pixel is the
   fraction of that cell's pixels over `T_k`.
5. Cell value = the highest `k` (1..3) whose fraction ≥ `change.min_fraction`
   (default 0.08, i.e. 2 of the 16 work pixels), else 0. Two bits per cell.

All of this is **Pillow only**. No numpy or opencv; those stay optional extras.

**Measured (2026-12-01, step 1):** about 3 ms per frame for crop + compare, and
4.6 ms per frame end to end with blob and rollup writes. That's roughly 6–7% of
one core for 12 cameras at 1 fps, at reduced priority.

**Why these defaults (measured on real sheets, day and night):**

- **Threshold 12 measures JPEG noise.** With it, 87–100% of frames on every
  camera read as changed.
- **20 at `min_fraction` 0.08 is the quiet-camera floor.** Background change
  drops to about 1% of daytime frames on alley-wide. gate-walkway still shows
  26%, which is its pine tree: a noisy-cell case for §5.3, not a threshold
  case.
- **Real activity is still caught.** Across 69 sampled Frigate
  person/car/animal events on four cameras, every event was flagged, along
  with 82–100% of the frames inside them; the rest were moments when the
  object stood still.
- **crows-nest at night is noise from end to end** (city lights and IR grain,
  on its 5 s tier). 92% of frames are changed even at threshold 20. That's the
  `noise_dominated` case (§5.3), so it's reported rather than hidden by a
  global threshold.

**Grid shape follows the cell's aspect.** It is 48×27 for 16:9. For a 4:3
camera (`crows-nest` detect 960×720, `stairway-*` 1280×960) it becomes 48×36,
keeping cells square. The blob header states the shape (§3.3); clients never
assume it.

**Why consecutive-frame diff, not a running background:** the goal is "did this
frame differ from the one before it", which is exactly what makes frames worth
skipping. A slow arrival (a car creeping in) still shows as small diffs across
several frames. A parked car shows nothing after it parks, which is the desired
behaviour for skipping.

### 3.2 Where it runs (as built: a separate pass over published sheets)

**Not inside the generator.** The generator already fills its tick on a box
shared with Frigate, and a sheet's cell store is deleted the moment the sheet
fills (`_flush_sheet`). Instead, `marcellus scrub change` runs every minute
from `contrib/marcellus-change.timer`, at `Nice=10` / `CPUWeight=20`, under its
own lock (`<cache_dir>/.change.lock`), so it never contends with the
generator's lock. It works from what the generator has **published**:

- **What it picks up:** every sheet whose blob covers fewer cells than the
  sheet's latest version, newest first, until `change.run_budget_s` (default
  45 s) is spent. The live edge is therefore always served before any backlog.
- **How it extends a sheet:** it crops the uncovered cells (and the one before
  them) from the latest sheet image and appends their records. Records are
  never rewritten, so the first N records are valid for every version of the
  sheet with count N.
- **Cell 0 of a sheet:** compared against the previous sheet's last cell when
  the two are contiguous on the tier grid (within `interval / 2`) at the same
  geometry. Otherwise it gets `STATUS_NO_BASIS`, permanently: no grid, never
  treated as "changed". A recording gap therefore never fakes a change.
- **A version swept mid-read:** a growing sheet's superseded version can be
  deleted while the pass reads it. That's counted (`missing_sheet_files`) and
  picked up next run.

**Tiers:** the decode tiers (1 s, 5 s) only, both with a **consecutive** diff.
At 5 s, "differs from 5 s ago" can miss a 1–4 s blip. **Pooling** (per cell, the
max over the 1 s grids the 5 s frame replaced) is deferred. The header's
`flags` bit 0 is reserved for it. Derived tiers (60 s and coarser) get no grids;
a diff a minute apart says nothing about "skip this frame".

### 3.3 Storage

**As built:** one blob per **sheet** (not per version), at
`<cache_dir>/<camera>/<interval>/.change/<start>.chg.gz`, **gzipped on disk**,
indexed by a `change_sheets` row holding how many records it has. Because
records are append-only, the immutable URL `{start}-{interval}-{count}.chg`
(§4.2) is served as the blob's first `count` records (`change.truncate`).

```
header (little-endian, 16 bytes):
  magic   "MCHG"         4 bytes
  version u8 = 1
  grid_w  u8   (48)
  grid_h  u8   (27 or 36)
  levels  u8   (3)
  count   u16  (== sheet count)
  flags   u16  (bit0: pooled basis)
  reserved u32
then `count` records:
  status  u8   bits 0-1: 0 = ok, 1 = no basis (first frame / gap),
               2 = global_change; bit 7: night regime
  score   u8   max level present (0..3), for cheap scans
  hot     u16  number of cells at level >= 1
  grid    ceil(grid_w*grid_h*2/8) bytes, 2 bits per cell, row-major
```

At 48×27: 324 bytes of grid plus 4 bytes of record header per frame raw.
**Measured gzipped:** 7 bytes per frame on crows-nest and 33 on gate-walkway (the
busy tree). That's about 40 MB/day for the fleet, next to a scrub cache that is
92 GB today. Retention follows the sheet: each run deletes the blobs whose sheet
rows are gone, then old rollup hours, then stale temp files.

**Rollups for tuning (§7) must outlive the scrub cache.** A new
`change_rollup` table holds one row per camera × hour × light regime. Its
payload is a `uint16` count per cell per level of how many frames had that cell
at ≥ that level, plus total frames, `global_change` frames, and `no basis`
frames. That's about 7.8 KB per row, or about 2.3 MB/day across the fleet.
Default retention 120 days. Light regime = `day | night` from the frame's mean
luminance and saturation (IR frames are near-grey), not from the clock.

## 4. `/v1` additions

All additive. Every one degrades to "absent" on older sidecars and bare Frigate.

### 4.1 Capabilities (as built, step 2)

```
"change":    { "enabled": true, "grid_w": 48, "levels": 3,
               "activity": true, "sheet_fields": true },
"condensed": { "enabled": true, "max_span_s": 172800.0 },
"motion":    { "rate": true, "noise": true, "heatmap": true }
```

All three always appear on a sidecar that knows them; `enabled` / `noise` mirror
`change.enabled`. `motion.heatmap` is whether Frigate's database has the
`motion_heatmap` column (0.18+), checked at most once an hour. Older sidecars
omit the `change` and `condensed` blocks and `motion.noise` / `motion.heatmap`,
which a client reads as "not available". With `change.enabled` off, every
change-grid endpoint below answers `404 not_generated`; the heatmap (§4.4) reads
Frigate's data and does not depend on it.

### 4.2 Change grids for a range — `GET /v1/scrub/{camera}/change?start=&end=&interval=`

```
200 → {
  "camera": "crows-nest",
  "grids": [
    { "url": "/v1/scrub/crows-nest/change/1796140800-1.0-96.chg",
      "start": 1796140800, "interval": 1.0, "count": 96,
      "grid_w": 48, "grid_h": 27, "levels": 3, "basis": "consecutive" }
  ],
  "missing": [ { "start": 1796140896, "end": 1796140992 } ]
}
```

One entry per decode-tier sheet in the window that has any grid, paired with
its sheet by `(start, interval)`. **`count` can trail the sheet's own** while
the pass catches up (it runs once a minute); the uncovered tail of each sheet,
and every sheet with no grid at all, is listed in `missing`. Derived-tier
sheets are left out entirely. The index is ETagged with `Cache-Control:
no-cache`, like `/sheets`.

**The blob** `GET /v1/scrub/{camera}/change/{start}-{interval}-{count}.chg` is
the §3.3 format truncated to `count` records. Records are append-only, so a
`(start, interval, count)` URL always names the same bytes:
`Cache-Control: public, max-age=31536000, immutable`. It is served
`Content-Encoding: gzip` (with `Vary: Accept-Encoding`) to clients that accept
gzip, raw otherwise, as `application/octet-stream`. A `count` beyond what has
been computed is `404 not_generated`.

**Grid info on `/sheets` (added 2026-12-02, at Elsinore's request).** With
change grids enabled, every decode-tier entry in `/v1/scrub/{camera}/sheets`
carries `change_count`: how many of that sheet's frames have a grid, at most
`count`, and trailing it for up to a minute. It also carries `change_url`
(the blob for those frames) when `change_count > 0`. Derived-tier entries
carry neither, and neither does a sidecar without change grids. This saves the
client a `/change` index request and a pairing step per window. Advertised by
`change.sheet_fields`.

### 4.2a Per-frame activity — `GET /v1/scrub/{camera}/activity?start=&end=[&interval=]`

Added 2026-12-02 at Elsinore's request, advertised by `change.activity`. The
reel tape and the Explore lanes need only "how much changed, and when", over
long spans. Full blobs for that cost ~1.2 MB an hour per camera. This
returns each gridded frame's **4-byte record head**, exactly as in the blob
(status u8 with the night bit, score u8, hot u16 LE), and none of the grid.

```
200 → {
  "camera": "doorbell", "interval": 1.0, "grid_w": 48, "grid_h": 27,
  "format": "status:u8,score:u8,hot:u16le",
  "runs": [ { "start": 1785380400.0, "count": 24, "heads": "<base64, 4*count bytes>" } ],
  "missing": [ { "start": 1785380424.0, "end": 1785380430.0 } ]
}
```

- **Runs:** contiguous on the tier grid; frame `k` of a run is at
  `start + k·interval`. A gap (no recording, or a bucket split) starts a new
  run.
- **`missing`:** spans of published sheets in the window with no grid yet
  (backlog, or the live edge's last minute).
- **Tier:** one per response.
  - **Auto:** the finest tier covering at least 90% as much as the
    best-covered tier does, **and** within 250,000 frames, so a 7-day window
    falls back from 1 s to 5 s.
  - **When only a too-fine tier has grids:** `400 bad_range` saying so.
  - **No grids at all:** `404 not_generated`.
- **Measured on prod (2026-12-02):** 48 h at 1 s (134k frames) in ~0.9 s,
  166 KB gzipped on gate-walkway and 95 KB on alley-wide (quiet frames are
  all-zero heads). The same span as full blobs is ~58 MB.
- **Caching:** ETagged, `no-cache`.

**Golden blob fixture.** `fixtures/contract/v1_change_blob.json` carries a
small `.chg` blob (base64) and its expected decoding.

- **The grid:** a 5×3 grid, so the last grid byte is only three-quarters used.
- **The records:** no basis, an ok day frame with every level in every bit
  position, a global change at night, an ok night frame changed only in the
  very last cell, and an all-zero ok frame.
- **What a client can check byte for byte:** each record's `status_byte`,
  `grid_hex` and unpacked `cells`.

### 4.3 Condensed timeline — `GET /v1/condensed/{camera}?start=&end=`

Query parameters (all optional except the range):

- `region=x,y,w,h` (normalised 0–1, repeatable, union). Only cells overlapping
  a region count.
- `level=1..3` (default 2): minimum change level that counts.
- `min_cells=` (default 2): minimum counted cells for a frame to be "changed".
- `ignore_noisy=true|false` (default true): leave out the camera's noisy cells
  (§5.3).
- `pad_s=` (default 3): context kept before and after each change run.
- `merge_gap_s=` (default 10): change runs closer than this merge.
- `interval=`: tier to use. Default: the finest tier whose grids cover at
  least 90% as much of the window as the best-covered tier does. In practice
  that's 1 s inside the 1 s tier's retention and 5 s beyond it. Each response
  uses one tier, so frame arithmetic stays simple; a window straddling the
  boundary gets `unknown` where its tier has no frames.

```
200 → {
  "camera": "gate-walkway",
  "interval": 1.0,
  "runs": [
    { "kind": "static", "start": 1796140800, "end": 1796141640, "frame": 1796140800 },
    { "kind": "change", "start": 1796141640, "end": 1796141671, "peak": 3, "frames": 31 },
    { "kind": "unknown", "start": 1796141671, "end": 1796141700 }
  ],
  "level": 2, "grid_w": 48, "grid_h": 27,
  "kept_frames": 31,
  "total_frames": 900,
  "noisy_cells_ignored": { "day": 112, "night": 0 },
  "noise_dominated": { "day": false, "night": false }
}
```

- `runs` tile `[start, end)` exactly, with no gaps or overlaps.
- `static` = no counted change. `frame` is the one representative frame the
  client shows (its first frame). When the run is clipped to the window,
  `frame` can precede `start` by less than one `interval`.
- `change` = every frame in it is shown.
- `unknown` = no grid or no frames (not generated, recording gap, global
  change). It is **never collapsed into `static`**, because "nothing moved" and
  "we don't know" must not look alike (scrub §4.2 honesty rule).
- All times sit on the tier's grid, so the client still finds frames by
  arithmetic (`idx = round((t − sheet.start) / interval)`). No frame list.
- **How it's computed:** per request from the `.chg` blobs. A frame whose
  `score` is below `level` is static without looking at its grid. Otherwise its
  packed grid is treated as one integer, and "cells at ≥ level under the
  region/noise mask" is a few big-int operations, not a loop over 1,296 cells.
  At most two scans run at once.
- **Limits:** `change.condensed_max_span_s` bounds the window (default 48 h).
  Beyond it, or for a bad `level`, `region`, `min_cells`, `pad_s` or
  `merge_gap_s`, the answer is `400 bad_range`. A window with no grids is `404
  not_generated`.
- **Caching:** ETagged, `Cache-Control: no-cache`.

### 4.4 Frigate-heatmap fallback — `GET /v1/motion/{camera}/heatmap?start=&end=&scale=`

For spans with no change grids (older than scrub retention, or a camera not
generated), this returns Frigate's 16×16 heatmaps summed per `scale` bucket.
It reads `frigate.db` the way `/v1/motion` reads `recordings.motion`: on a
worker thread, behind a 2-slot gate, with a 3 s deadline that covers both the
SQLite read and the bucketing.

```
200 → {
  "camera": "gate-walkway", "start": 1796140800, "end": 1796144400, "scale": 60,
  "grid_w": 16, "grid_h": 16, "source": "frigate",
  "heatmap_since": 1794339961,
  "buckets": [
    { "start": 1796140800, "segments": 6, "recorded": 1.0,
      "cells": { "37": 4, "38": 3, "54": 7 } },
    ...
  ]
}
```

- **How segments are bucketed:** a segment counts in the bucket holding its
  midpoint.
- **`cells`:** sparse, keyed `row*16+col` like Frigate's own. Each value is the
  summed motion-box count.
- **`recorded`:** the fraction of the bucket covered by recordings, with
  overlaps merged. So "nothing moved" (`recorded` 1, no cells) differs from
  "not recorded".
- **`heatmap_since`:** the camera's oldest heatmap (the 0.18 upgrade). Before
  it, empty cells mean "unknown", not "no motion".
- **Limits:** `scale` ≥ 10 s (one segment), at most 2,000 buckets, and at most
  24 h per request. Beyond these the answer is `400 bad_range`; past the
  deadline it's `503 upstream_unavailable`.
- **Frigate 0.17:** with no `motion_heatmap` column, the answer is
  `404 not_generated` and `motion.heatmap: false`.
- **Measured (2026-12-01, busiest camera):** the read is ~75 ms a day; the
  bucketing is ~0.9 s a day in pure Python (~200 cells × ~8,600 segments). A
  day at 5-minute buckets is ~1.5 s end to end (a 536 KB response); a typical
  camera's day is ~0.5 s. SQLite's `json_each` was tried and was no faster.
- **Rendering:** the client draws it as coarse and time-smeared (one value per
  ~10 s segment), and post-mask (a masked area never shows motion).

### 4.5 Noise map — `GET /v1/motion/{camera}/noise`

The per-cell weights that `ignore_noisy` uses (§5.3), so Elsinore can show
what's being ignored. Query: `level` (default 2) and optional `interval`
(default: the camera's finest tier with a rollup).

```
200 → {
  "camera": "gate-walkway", "interval": 1.0, "level": 2,
  "grid_w": 48, "grid_h": 27, "window_d": 7, "max_share": 0.1,
  "regimes": {
    "day":   { "frames": 302400, "cells": [0.0, 0.31, ...], "noisy_cells": 112,
               "noise_dominated": false, "baseline": true },
    "night": { ... }
  }
}
```

`cells` is row-major, the share (0–1) of the regime's frames in which the cell
was at ≥ `level`. `baseline: false` means fewer than 1,000 frames in the window,
in which case nothing is suppressed for that regime.

The response also carries the camera's suggested condensed settings (§5.4),
whatever `level` was asked for:

```
  "suggested": { "level": 3, "min_cells": 4, "kept_share": 0.2962,
                 "event_recall": 1.0, "reason": "fewest_kept", "events": 21,
                 "interval": 1.0, "window_h": 48.0, "computed_at": 1785380460.0 },
  "suggestion": { "status": "ready", "computed_at": ..., "history_d": 9.5,
                  "events": 21, "trials": [ { "level": 2, "min_cells": 2,
                  "kept_share": 0.4322, "event_recall": 1.0 }, ... ] }
```

`suggested` is null unless `suggestion.status` is `ready`. The other statuses:
`needs_history` (under `noise_window_d` days of rollup), `too_few_events`
(under `change.suggest_min_events` arrivals in the replay window; the trials
are still listed), `no_grids`, `error`, and `not_computed` (the change pass
hasn't reached this camera yet).

## 5. Behaviour details

### 5.1 Overlay rendering (Elsinore notes)

- Scrub strip: for the frame on screen, draw the grid's cells with alpha by level
  (1 = faint, 3 = strong). An adjustable "dim the rest" mode (like Frigate's
  Motion Previews) darkens level-0 cells.
- Video playback: snap the playback time to the tier grid and draw that frame's
  grid. At 1 s steps this is acceptable for an overlay. Interpolating between
  grids is not allowed (honesty rule).
- Object trails come from Frigate directly (`event.path_data` via `/api/events`),
  not from marcellus. They are drawn on top so "a thing moved here" and "a known
  object moved here" are distinguishable.
- No grid → no overlay, never an empty overlay. The heatmap fallback (§4.4) is
  drawn visibly as coarse blocks.

### 5.2 Condensed scrubbing (Elsinore notes)

- A mode toggle on the reel. In condensed mode the scrubber's travel maps to the
  concatenation of `change` runs, with each `static` and `unknown` run shown as
  one marker of fixed width that labels its duration. Dragging past a marker
  jumps the gap.
- Region: drawn on the frame, sent as `region=`. Saving regions per camera is a
  client concern.
- Leaving condensed mode keeps the current timestamp, so playback resumes at the
  same moment.

### 5.3 Noise suppression

A cell is **noisy** in a regime if it is at level ≥ `level` in more than
`change.noise_max_share` (default 0.10) of that regime's recorded frames over
the trailing `change.noise_window_d` (default 7) days, from `change_rollup`.

- **Which map applies:** each frame's night bit picks the regime's map.
- **What gets left out:** `ignore_noisy` drops noisy cells from the count.
- **No baseline, no suppression:** a regime with fewer than 1,000 frames in the
  window suppresses nothing.
- **Noise-dominated cameras:** when noisy cells cover more than
  `change.noise_max_cover` (default 0.6) of the frame, `/condensed` reports
  `noise_dominated` for that regime. That points to threshold tuning (§7.4),
  rather than something to hide silently.
- **Cache:** noise maps are cached in memory for 10 minutes per (camera,
  interval, level).

**Why 0.10, and what it doesn't fix yet (measured 2026-12-01, ~2 h of rollup):**

- **What it separates:** at 0.10 the noisy cells are wind-blown foliage on five
  cameras, whose busiest cells change in 13–71% of frames. Street traffic (top
  cell 4%) and alley-wide (5%) stay counted, so steady real activity isn't
  hidden.
- **Where it falls short:** foliage spreads over many cells that each sit
  below the cut-off, so the noisy cameras still condense poorly.
  - **gate-walkway** keeps 65% of frames by default: 34% are raw changed
    frames, and padding and merging bridge the scattered flicker.
  - **Tighter settings help:** `min_cells=4`, or a share of 0.05, brings it to
    37–52%. Every setting tried still caught all sampled Frigate events.
- **Next step:** revisit the defaults once a full `noise_window_d` of rollup
  exists. Until then a client can tighten `min_cells` / `level` per camera.

### 5.4 Suggested settings per camera (as built)

One `level` / `min_cells` pair can't suit every camera (§5.3: gate-walkway
keeps most frames at 2/2, a street a few percent), and a client-side camera
exception goes stale as trees grow or masks go in. So the server measures.

- **When:** the change pass, after its grid work, recomputes the stalest
  camera whose suggestion is older than `change.suggest_every_h` (24). One
  camera per run, ~2–8 s each on prod (`scrub/suggest.py`); stored in
  `noise_suggestions`.
- **Replay:** the last `change.suggest_window_h` (48) hours at the camera's
  finest rolled-up tier, each frame's grid unpacked once, counting cells at
  each level under that level's noise-reduced mask (the same suppression
  `/condensed` applies), then for each ladder rung
  (2/2, 2/4, 3/2, 2/8, 3/4, 3/8, 3/16) the frames `/condensed` would keep
  with its default `pad_s=3`, `merge_gap_s=10`.
- **Recall:** Frigate events for the guarded labels (§7.3: person, car,
  motorcycle, bicycle, the camera's own `objects.track`, and
  `tuning.extra_guard_labels`). An event is seen when a change frame falls in
  `[start − 5 s, min(end, start + 30 s)]`, its arrival, so a parked car's
  hours-long event can't count as seen on unrelated flicker. Events whose
  arrival has no grid are left out.
- **Choice:** the most sensitive rung keeping at most
  `suggest_target_share` (0.2) of frames while its recall is at least
  `suggest_min_recall` (0.98) × the 2/2 rung's recall. Relative, because some
  arrivals show no change even at 2/2 (an object detected already standing
  still); a rung should only answer for arrivals it loses. With no rung under
  the target, the one keeping fewest frames at that recall (`fewest_kept`).
- **Withheld** until `noise_window_d` (7) days of rollup and
  `suggest_min_events` (10) judged arrivals.

Dry run on prod data 2026-12-02 (history gate bypassed): stairway-wide 2/2
(9% kept, target met); alley-wide 2/4 (29%, one of 74 arrivals missed by every
rung); garden-animal 2/2 (39%: every tighter rung lost arrivals);
gate-walkway 31% at best (3/8), too few events in 48 h to judge.

## 6. Elsinore contract summary

| need | endpoint | fallback when absent |
|---|---|---|
| per-frame overlay | `/v1/scrub/{cam}/change` + `.chg` blobs | `/v1/motion/{cam}/heatmap`, else none |
| condensed scrubbing | `/v1/condensed/{cam}` | mode hidden |
| show what's ignored | `/v1/motion/{cam}/noise` | none |
| object trails | Frigate `/api/events` (`path_data`) | none |

Contract fixtures are added under the existing contract-fixture tests (same
pattern as `v1_motion`), and the wire models go in `models/wire.py`.

## 7. Mask and threshold proposals

Lives on the `/tuning` pages as a **Masks** tab (`/tuning/masks`), not under
`/v1`; Elsinore doesn't need it yet. **Step 4 (§7.1–§7.3, §7.5) is built,
read-only:** the page proposes and previews, and each proposal carries the
YAML to add by hand. Compute is `analysis/mask_proposals.py`. Apply (§7.6) and
threshold trials (§7.4) are not built.

### 7.1 Inputs (as built)

- `change_rollup` (§3.3): per cell, per regime, how often it changes, at the
  camera's finest tier, over `change.noise_window_d` days.
- **Object positions** (not whole boxes; see §7.3): for each tracked object in
  the trailing `tuning.window_d` (default 30) days, the cells holding every
  `path_data` point and the centre and bottom-centre of every box Frigate
  stored for it (`timeline` boxes plus the event's own box). Each is kept
  with its label and top score. All of this is read-only `frigate.db` access.
  A Frigate DB without a `timeline` table falls back to event boxes and paths.
- **Zones:** Frigate zone polygons, rasterised by cell centre. **Full-frame
  zones are ignored.** This install has a full-frame `wildlife`/`rooftop`
  zone on six cameras; they scope labels rather than mark a place, and
  counting them would guard every cell.
- **Camera config:** `detect.enabled`, the camera's *own* `objects.track`,
  per-label score thresholds (camera `objects.filters` over global), and
  current motion masks. Masks come in 0.18's named form, with
  `enabled: false` entries skipped, or the older string / list form.

### 7.2 Mask candidates (as built)

A cell is a **candidate** when it is noisy in at least one regime that has a
baseline (§5.3 rule at level 2), it passes the **guard** (§7.3), and it isn't
already under an existing mask. The change grids see raw pixels, so a masked
tree still reads as busy and would be proposed again.

**The spec's "explained" criterion is dropped.** It would have required that
under 5% of a cell's changed frames overlap in time with an object there. The
rollup is hourly, so it can't answer that, and the position guard already
excludes every cell where a guarded object has been.

- **Grouping:** candidates are grouped into 4-connected components, and
  components smaller than `tuning.min_component_cells` (default 4) are dropped.
- **Outlines:** each component's boundary is traced along cell edges into one
  polygon, with collinear points removed, in Frigate's normalised `x,y,...`
  format.
- **Holes and corner-touches:** when a component has a hole, or cells touching
  only at a corner, it becomes one rectangle per merged row run instead, so a
  polygon never sweeps over a guarded hole.
- **Tested:** a randomised test checks that the polygons rasterise back to
  exactly the component, over 200 random grids.
- **Cameras with detection off** get no candidates: there is no object
  evidence to guard with. Their noise is still shown.

### 7.3 The guard (the rule that must never be wrong)

A motion mask stops motion there from starting detection. Masking a path is how a
blind spot like the 2026-11-17 car-door miss gets made. A cell is **guarded**,
never masked, if any of these hold:

- An object of a **guarded label** was positioned in it at least
  `tuning.guard_min_events` (default 2) times in the window, or once with a top
  score ≥ that label's threshold (camera `objects.filters` over global; 0.7
  if unset). One low-score `person` on a fern doesn't freeze the whole frame;
  two real ones do.
  - **Guarded labels:** `person`, `car`, `motorcycle`, `bicycle`, plus the
    camera's **own** `objects.track`, plus `tuning.extra_guard_labels`.
  - **Not the global `objects.track`.** Here it lists 22 labels, including
    bird and squirrel, and would guard every patch of sky a bird crossed:
    crows-nest has 67 bird events. A wildlife camera that lists its own
    track (garden-animal) guards its animals.
- It lies inside a configured zone that isn't full-frame.
- It is within `tuning.guard_dilate_cells` (default 1) of a cell guarded by
  either rule above.

**Positions, not whole boxes (measured 2026-12-01).** Whole boxes made a
month's footprints cover 91–100% of the frame on 9 of 10 detecting cameras, so
nothing was ever proposed.

That's broader than the risk. A mask only stops motion *inside it* from
starting detection, and an object whose box clips a masked bush still moves in
unmasked pixels. What must never be masked is where objects *are*. With
positions plus a one-cell dilation, the guard covers:

| | |
|---|---|
| crows-nest | 1% |
| doorbell | 48% |
| garden-animal | 60% |
| gate-walkway | 60% |
| package | 67% |
| alley-wide | 91% |
| gate-face | 100% (zones) |
| stairway-wide | 100% (zones) |

**Tested:** no proposed cell is ever guarded, and the polygons cover exactly
the proposed cells (§9). The guard runs again at apply time against fresh data
(§7.6, not built).

### 7.4 Threshold proposals

Frigate's `threshold` and the change-grid levels are different scales, so
marcellus does **not** compute absolute values. It runs the existing tuning loop
(live MQTT `motion/threshold` and `contour_area` set topics, which revert on
restart) as a guided experiment:

1. Flag cameras where noisy cells exceed `noise.max_cover`, or where the share
   of Frigate motion segments with no object stays high after any mask proposal.
2. Propose one step (threshold +10, or contour_area +5) and trial it live for
   `tuning.trial_h` (default 24 h).
3. Compare before and after with `/v1/motion` `rate` (already comparable across
   windows) and object counts for the same window and regime. Keep if motion
   drops and objects don't; otherwise revert.
4. A kept trial is persisted through the same apply path as masks (§7.6).

### 7.5 Preview (as built)

**The page shows, per camera:**

- **The newest day and night frames**, picked by the night bit in the change
  grids and served as single scrub cells. Overlaid on them are noise heat per
  regime, hatched guarded cells, dashed existing masks, and numbered proposal
  outlines. Each layer can be switched off.
- **Stat chips:** proposals, noisy %, guarded % (cells from objects vs zones),
  existing masks, and the history behind each regime.
- **"If all were applied"**, replayed from stored data:
  - *changed frames* (level 2, 2+ cells) over the last 24 h of change grids,
    before and after leaving the proposed cells out (`condensed.scan`'s
    `exclude_cells`);
  - Frigate motion segments over the last 7 days whose whole 16×16 heatmap
    lies under the proposals (heatmap cells ≥ 90% covered), as a share of
    segments with motion;
  - tracked objects of **any** label whose positions touch a proposal,
    **per label**. Unguarded labels (a bird in the sky) are expected there.
    A guarded label only appears after a single sighting below its threshold.
- **Each proposal:** cells, share of the frame, share of each regime's change
  activity, and a Frigate `motion: mask:` YAML snippet (one named entry per
  polygon).

**Measured on prod (2026-12-01, ~1 day of history):**

- **gate-walkway:** 3 proposals on the sunlit pine branches cut changed
  frames by 3% (43,830 → 42,522 a day). The tree overhangs the walkway, so
  the guard keeps most of it.
- **garden-animal:** 3 proposals on background foliage and sky cut changed
  frames by 2.5%. 3 of 30,592 Frigate motion segments would have had no
  motion left. One `package` sighting touches a proposal.
- **doorbell:** 1 small proposal.
- **No proposals:** crows-nest (only 4 noisy cells beyond its three existing
  masks so far), the zone-saturated cameras, and the detect-off cameras.
- **Page cost:** 1–5 s per camera (the preview replays 24 h of grids and 7 days
  of heatmaps), cached 5 minutes.

### 7.6 Apply, undo, audit (as built, step 5)

`analysis/mask_apply.py`, behind `tuning.apply_enabled` (default **false**).

- **Routes:**
  - `POST /tuning/masks/apply` `{camera, proposal, coordinates}`
  - `POST /tuning/masks/actions/{id}` `{state: active|disabled|removed}`

  Both are JSON, under the auth-gated `/tuning` pages and never `/v1`. They
  follow the repo's admin-POST convention: auth middleware plus a
  `SameSite=Lax` session, with no CSRF token.
- **The write** is `FrigateClient.set_motion_masks`: `PUT
  {frigate.base_url}/api/config/set` with `requires_restart: 0`,
  `update_topic: config/cameras/<camera>/motion`, and `config_data` carrying
  only the named masks.
- **Checked against Frigate 0.18.2's source:**
  - `config_data` is flattened to leaf keys, so `{enabled: false}` touches
    only that field.
  - A `None` value becomes `""`, which `update_yaml` deletes.
  - The file is written with `open(path, "w")`, in place, which is safe for
    the single-file bind mount `/opt/frigate/config.yml → /config/config.yml`.
  - Validation failure restores the old text.
  - `update_topic` publishes the camera's motion section live, with no
    restart.
  - The only other refusal path guards go2rtc streams.
- **Before every write** (apply, disable, enable, remove):
  - `tuning.apply_enabled` must be on.
  - *(apply only)* `propose()` is re-run on fresh data, and the proposal with
    that id must have exactly the coordinates the page showed. So the guard
    runs again at apply time. Otherwise `409 proposal_changed`.
  - **The camera's live motion settings** (`threshold`, `contour_area`,
    `improve_contrast`, `lightning_threshold` from `GET /api/config`) **must
    equal config.yml's**, or `409 runtime_motion_differs`. Frigate publishes
    the section as parsed from YAML, so a value set live over MQTT and never
    saved (the motion-tuning loop does this) would silently revert. On
    2026-12-01 every camera matched.
  - A copy of config.yml goes to `tuning.backup_dir`, by default
    `<sidecar db dir>/frigate-config-backups/<UTC stamp>-<camera>.yml`.
- **Naming:** masks are named `marcellus_<n>`, the lowest `n` not already
  used by any mask on the camera (enabled or not). Their friendly name is
  `marcellus: always-changing area (<proposal id>)`. User-named masks are
  never touched.
- **After the write:** config.yml is read back.
  - A mask that isn't there with the right coordinates (or, on
    disable/enable/remove, isn't in the expected state) is `502
    not_verified`, naming the backup.
  - Frigate refusing is `502 frigate_refused`.
  - Neither case records an action.
- **No git commit**, unlike `/annotation-offset/apply-config`. `/opt/frigate`
  is a git repo, but on 2026-12-01 its config.yml held ~400 lines of
  uncommitted edits, which a `git add config.yml && git commit` would sweep
  into an unrelated commit. The backup and the audit row are the trail.
- **Audit:** `tuning_actions(id, ts, camera, kind='mask', masks, payload,
  preview, backup_path, state, state_ts, followup, applied_by)`. Rows are
  never deleted, and `state` moves between `active`, `disabled` and
  `removed`. Removed is final.
- **Follow-up:** once `tuning.followup_h` (24) hours have passed, the page
  measures the same span before vs after the apply and stores the result on
  the row the first time.
  - *What it measures:* Frigate's motion per recorded second
    (`SUM(motion)/SUM(duration)` from `recordings`), and tracked objects of
    the guarded labels.
  - *`objects_down`:* objects fell by 30% or more, with at least 5 before.
  - *`motion_not_down`:* motion did not fall at all.

  These show as warnings. **Nothing is ever undone automatically.**
- **Caching:** the page cache (5 min, keyed by URL) is bypassed after a write
  by reloading with a `t=` parameter. A stale cached page can only offer an
  apply that the fresh-data check then refuses.

## 8. Config additions (`config.py`)

```yaml
change:                    # as built in step 1
  enabled: false           # opt-in; also enable contrib/marcellus-change.timer
  grid_w: 48               # grid_h derived from cell aspect
  levels: [20, 35, 60]     # diff thresholds on 0-255, after brightness normalisation
  min_fraction: 0.08       # share of a cell's pixels over T_k for the cell to count
  global_jump_ratio: 1.4
  rollup_retention_days: 120
  run_budget_s: 45         # per `scrub change` run (timer fires every minute)
  # step 2: noise suppression and /condensed bounds live in `change:` too
  noise_max_share: 0.10
  noise_max_cover: 0.6
  noise_window_d: 7
  condensed_max_span_s: 172800
  # §5.4 suggested settings per camera
  suggest_window_h: 48
  suggest_every_h: 24
  suggest_target_share: 0.2
  suggest_min_recall: 0.98
  suggest_min_events: 10
tuning:                    # as built in step 4 (read-only proposals)
  window_d: 30
  min_component_cells: 4
  guard_min_events: 2
  guard_dilate_cells: 1
  extra_guard_labels: []
  apply_enabled: false     # step 5: one-tap apply / disable / enable / remove
  backup_dir: null         # default <sidecar db dir>/frigate-config-backups
  followup_h: 24
  # threshold trials (§7.4) would add trial_h
```

`change.cameras` is not separate: grids follow `scrub.cameras`.

## 9. Testing

- **Grid computation (synthetic frames):** a moving square lights exactly its
  cells; a global brightness step gives an empty grid plus `global_change`; a
  first frame or gap gives `no basis`; JPEG re-encode of an identical frame gives
  all zeros at the default levels.
- **Pooled vs consecutive:** a 1 s blip pools into its 5 s cell; a
  consecutive diff at 5 s may miss it, and the header says which basis was used.
- **Blob format:** round-trip, header shape, 4:3 grid.
- **Condensed:** runs tile the range exactly; `unknown` never merges into
  `static`; padding and merging; region masks; `max_span_s`.
- **Guard property test:** random footprints, zones and noise; no polygon ever
  intersects a guarded cell, and detect-disabled cameras yield none.
- **Apply:** against a recorded `config/set` exchange (fixture), including the
  400/validation path, backup written before the call, and undo payload.
- **Contract fixtures** for every new `/v1` endpoint.

## 10. Build order

1. **Grid computation + `.chg` blobs + rollup**, behind `change.enabled`.
   Measured and defaults chosen: §3.1, §3.3.
2. **`/v1/scrub/{cam}/change`, `/v1/condensed`, `/v1/motion/{cam}/noise`**,
   capabilities, fixtures. Hand the §6 contract to the Elsinore repo.
3. **`/v1/motion/{cam}/heatmap`** fallback.
4. **Masks tab: candidates, guard, preview**, read-only. Review crows-nest
   proposals by eye before any apply exists.
5. **Apply/undo/audit + 24 h follow-up**, then threshold trials.

## 11. Open questions

- **Regime detection:** is luminance plus saturation reliable for IR switch-over
  on every camera, or do some need Frigate's own day/night signal?
- **Pooled grids when the 1 s tier is retired:** after `aged_after_h`, are the
  1 s grids gone before the aged tier is decimated? The decimation pass runs
  first (scrub §5.8), so pooling should have its inputs, but this needs checking.
- **`/condensed` cost over 48 h at 1 s:** about 1,800 blobs. Is a header-only
  scan fast enough, or does it need a per-sheet summary row in SQLite?
- **Threshold scale:** is there a usable mapping between Frigate `threshold` and
  our levels, so proposals can start nearer the right value than "+1 step"?
- **Elsinore UX:** marker width, the mode toggle, and per-camera saved regions are
  for the app repo to decide.
