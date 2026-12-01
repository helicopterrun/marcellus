---
title: Motion mask proposals
section: tuning
order: 4
routes: ["/tuning/masks"]
config: ["tuning"]
---

The **Masks** tab suggests motion masks: areas a camera sees changing all the
time where Frigate never tracks anything. Foliage in the wind, sky, flickering
lights and moving shadows all wake up Frigate's detector without ever giving it
something to find. A motion mask tells Frigate to ignore motion there.

The page only suggests. It never changes Frigate's config; each proposal shows
the lines to add yourself.

## How a proposal is made

It is built from the [change grids](/guide/change-grids), so it needs those
turned on and a few days of history.

1. **Noisy areas.** Each camera is divided into a grid of 48 columns. A grid
   cell is *noisy* when it changed in more than `change.noise_max_share` of
   the camera's daytime or night-time frames over the last
   `change.noise_window_d` days.
2. **The guard.** Some cells are never proposed, however noisy they are:
   - anywhere a person, car, motorcycle or bicycle has been, or anything in
     this camera's own `objects.track` list. That means its tracked positions
     (the path Frigate draws and the centre and feet of each box), seen twice
     in the window, or once with a confident score.
   - inside any zone you've drawn, except zones covering the whole frame
     (those exist to filter labels, not to mark a place).
   - next to either of those, by `tuning.guard_dilate_cells`.
3. **Already masked.** Cells under one of the camera's existing motion masks
   are skipped.
4. **Proposals.** The noisy cells left over are grouped into connected areas.
   Areas of at least `tuning.min_component_cells` cells become proposals.

A camera with detection turned off gets no proposals, because without tracked
objects there is nothing to guard with. Its noise is still shown.

### Why only the camera's own tracked labels

Frigate's global `objects.track` list usually includes birds, squirrels and
other animals. Guarding every label in it would rule out every patch of sky a
bird ever crossed, which is exactly where a mask is most useful. A camera that
lists its own `objects.track` (a wildlife camera, say) has all of those
guarded.

## Reading the page

- **The frame:** the camera's most recent day or night frame, with layers you
  can switch off. Orange shows how often each area changes (brighter means
  more often), green hatching shows guarded cells, dashed outlines are
  existing masks, and blue outlines are proposals.
- **If all were applied:** what masking every proposal would have changed,
  replayed from stored data.
  - *changed frames*: how many frames would still have counted as changed over
    the last 24 hours.
  - *Frigate motion segments with no motion left*: segments from the last
    7 days whose entire motion fell inside the proposals, judged from
    Frigate's own coarser 16×16 heatmaps.
  - *objects inside proposals*: tracked objects of any label whose positions
    touch a proposal. A bird in the sky is expected here. A person would only
    show up after a single low-confidence sighting, below what the guard
    counts.
- **Each proposal** lists its size, how much of the camera's day and night
  change it accounts for, and the config lines to add.

## Configuration

The `tuning:` config section:

- `window_d` — days of tracked objects the guard looks at (default 30).
- `min_component_cells` — the smallest area, in grid cells, that is proposed (default 4).
- `guard_min_events` — sightings of a guarded label that guard a cell (default 2). One sighting at or above that label's score threshold in Frigate's `objects.filters` is enough on its own.
- `guard_dilate_cells` — how far guarded cells are grown in every direction (default 1).
- `extra_guard_labels` — labels to guard on every camera on top of person, car, motorcycle, bicycle and the camera's own tracked list (default none).

## Limits

- The grid is coarse: on a 1280-wide camera a cell is about 27 pixels across.
  A busy tree that overhangs a path shares cells with the path, so the guard
  keeps most of it.
- The noise history fills in over the first week after enabling change grids;
  early proposals are based on less of it.
