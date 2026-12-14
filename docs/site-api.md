---
title: "Site API: 3D model and live objects in site feet"
---

The seam between Marcellus and a client that shows the property model and
where detected things are right now, without video. Everything here is
additive; no existing route changes shape. All routes sit under `/v1`, behind
the same session gate as the other `/v1` routes, and are polled (no streaming).

Status words: **Existing** = in Marcellus before this API; **New** = added by it.
Claims about accuracy are tagged **Inferred** until they have been measured.

## Frames and units

- Site frame (Existing, used by `/v1/site/objects`): feet; x east, y north,
  z up; origin and datum are defined by the site pack.
- Model frame (the USD/GLB files): metres, Y up. `X = x_ft * 0.3048`,
  `Y = z_ft * 0.3048`, `Z = -y_ft * 0.3048`.
- Object positions are always **site feet**, matching `/v1/site/objects`.
  Clients convert. Times are unix seconds (float).

## Configuration

```yaml
site_model:
  model_dir: /etc/marcellus/site-model   # default "" = the model routes are off
  # existing keys, needed for /v1/site/objects/live:
  enabled: true
  pack_path: /etc/marcellus/site_pack.json
```

`model_dir` holds `site_app.json` (the modelling tool's metadata: `version`,
`source_commit`, `bbox_m` or `bounds_m`, `cameras[]`) and the model files
`<version>.usdz` (required) and optionally `<version>.glb`. The files are
private: copy them to the host, never to git. Only the small JSON is read
into memory; model files are streamed from disk.

The live route needs the site pack and the push engine (it reads the same
in-process tracker as `/v1/push/map/live`). The model routes need only
`model_dir`.

## 1. Capability block (New)

`GET /v1/capabilities` gains a `site` block, present only when `model_dir` is
set or a site pack is configured. An absent block means the feature is not
present (older Marcellus, or not configured).

```json
"site": { "model": true, "objects_live": true, "model_version": "0123abcdef" }
```

- `model`: `site_app.json` is valid and `<version>.usdz` is readable.
- `objects_live`: the site pack is loaded and the object tracker exists.
- `model_version`: the served model's version, or null when `model` is false.

## 2. Site model (New)

### `GET /v1/site/model`

```json
{
  "version": "0123abcdef",
  "source_commit": "abc1234",
  "generated": 1785952622.704,
  "pack_version": "0123abcdef",
  "frame": { "units": "m", "up": "Y", "north": "-Z", "feet_to_model": "X=x*0.3048, Y=z*0.3048, Z=-y*0.3048" },
  "bounds_m": { "min": [-10.0, 0.0, -10.0], "max": [10.0, 5.0, 10.0] },
  "cameras": [ { "name": "cam-a", "position_m": [1.0, 3.0, 2.0], "direction": [0.0, -0.5, -1.0] } ],
  "files": [ { "format": "usdz", "style": "clean", "url": "/v1/site/model/0123abcdef.usdz", "bytes": 26, "sha256": "..." } ],
  "geo": { "lat": 45.0, "lon": -120.0, "north_offset_deg": 12.5 }
}
```

- `version`, `source_commit`, `bounds_m` and `cameras` come from `site_app.json`
  (`bounds_m` is read from `bounds_m`, or from `bbox_m` as the modelling tool
  writes it). Marcellus does not interpret the geometry. Of each camera only
  `name`, `position_m` and `direction` are passed through; malformed entries
  are skipped. `frame` is the fixed convention above.
- `generated` is the modification time of the `.usdz` file.
- `pack_version` is the version of the site pack Marcellus places objects
  with: the pack file's `model_version` string if it has one, else the first
  10 hex digits of the sha256 of the pack file; null with no pack. When it
  differs from `version` the model and the placements come from different
  builds (a pack without `model_version` therefore never matches).
- `files` lists what is on disk for the current version: `usdz` (required)
  and `glb` (optional), each with its size and sha256. Hashes are computed
  once per file and cached by (mtime, size).
- `geo` (additive, optional) is the property's location and orientation:

  | Field | Meaning |
  | --- | --- |
  | `lat`, `lon` | Degrees, rounded to 4 decimal places (about 10 m). |
  | `north_offset_deg` | Clockwise rotation from true north to the site frame's +y axis, degrees (-180..180, default 0). |

  The key is absent, not null, unless both latitude and longitude are
  configured: `site_model.geo.latitude/longitude`, each falling back to
  `encounters.latitude/longitude`. Privacy: it is served only behind the
  session gate, and it is the same location the install already configured
  for night detection. A client can use it to compute the sun's position or to
  ask a weather service for the right place.
- The `ETag` is a hash of this body (so a change to `files`, `pack_version` or
  `geo` is seen even when `version` is unchanged); `If-None-Match` gets a 304.
  `Cache-Control: private, no-cache`.
- `503 {"detail": {"error": "site_model_unavailable", ...}}` when `model_dir`
  is unset, `site_app.json` is missing or invalid, or there is no
  `<version>.usdz`.

### `GET /v1/site/model/{version}.{ext}`

The file. Only `<current version>.usdz` and `.glb` are served; anything else
(another version, another extension, any path with separators or dots beyond
the extension) is `404 not_found`. `Cache-Control: private, max-age=31536000,
immutable`, `ETag: "<version>"` (`If-None-Match` gets a 304), `Accept-Ranges:
bytes` and single-range `Range` requests (206). `503` as above when no model
is configured.

## 3. Live objects (New)

### `GET /v1/site/objects/live`

What the object tracker holds now, in site feet. Intended poll rate 1 Hz; the
tracker ticks every 0.5 s. One synchronous pass over in-memory state: no
database access, no replay, no file reads.

```json
{
  "t": 1785952622.954,
  "pack_version": "0123abcdef",
  "stale": false,
  "objects": [
    {
      "id": "o1", "label": "person",
      "x_ft": 125.0, "y_ft": 2.6, "z_ft": 0.0,
      "heading_deg": 90.0, "speed_fps": 3.0, "stationary": false,
      "since": 1785952582.704, "last_seen": 1785952622.704, "age_s": 0.25,
      "cameras": ["cam_a", "cam_b"], "radius_ft": 2.0, "placed_by": "pack"
    }
  ],
  "lost": [
    { "id": "o3", "label": "car", "x_ft": -8.0, "y_ft": -6.0, "z_ft": 1.0,
      "since": 1785952582.704, "last_seen": 1785952592.704, "lost_at": 1785952596.704,
      "cameras": ["cam_a"] }
  ]
}
```

- `t`: server time of the answer. Clients compute ages against `t`.
- `stale`: true when the MQTT feed has been silent past
  `push.offline_silence_s` (the rule `/v1/push/map/live` uses). Always
  present (a boolean). Objects older than 5 s since their last sighting are
  not listed, so a stale feed shows an empty or short list rather than an old
  scene.
- `objects[]`: the objects of `fused_objects` in `/v1/push/map/live` (same
  ids), restricted to those with a site-frame position (see below).
  - `id`: stable for the object's life; not stable across a restart, and ids
    are not contiguous (a merged-away object's id is retired).
  - `label`: Frigate label (`person`, `car`, `dog`, ...), or null. Draw
    unknown labels neutrally.
  - `x_ft`, `y_ft`, `z_ft`: the fused position in site feet, taken straight
    from the tracker's pack placements before the site-to-floorplan fit (no
    inversion of that fit). `z_ft` is the ground height at the foot point and
    may be null.
  - `heading_deg`: clockwise from site north, from the last 3 s of the
    object's site-feet history; null when that history spans under 1 s,
    when speed is under 0.7 ft/s, or when every member camera reports the
    object stationary.
  - `speed_fps`: feet per second over the same window (displacement between
    the oldest and newest point in it); null only when the history spans
    under 1 s. A parked object has `speed_fps` near 0 and a null heading.
  - `stationary`: true when every current member track is stationary
    according to Frigate.
  - `since`: first seen. `last_seen`: last time any member was updated.
    `age_s = t - last_seen` (0 to ~5; typically under 1 for a visible object).
  - `cameras`: sorted names of the cameras whose tracks are members now.
  - `radius_ft`: see below.
  - `placed_by`: always `pack`. Objects with any member placed by the flat
    ground model have no site-frame position and are omitted here (the flat
    model produces map coordinates only), so `flat` never appears.
- `lost[]`: objects the tracker dropped in the last 60 s (`lost_window_s`),
  newest first, at their last position, at most 64 kept. Same fields as an
  object minus heading, speed, stationary, age, radius and `placed_by`, plus
  `lost_at` (the tick that dropped it, about 4 s after `last_seen`). Held in
  memory only; empty after a restart.
- `503 {"detail": {"error": "site_pack_unavailable", ...}}` when no pack is
  loaded (as `/v1/site/objects`). With a pack but no running tracker the
  answer is 200 with empty lists.

### `radius_ft` (Inferred)

An honest rough radius on the ground, not a measured confidence interval:

```
base   = 1.0 + 0.05 * (horizontal range in ft from the nearest observing camera)
spread = largest distance between any member camera's own site-feet
         placement and the fused position          (0 with one camera)
radius_ft = max(base, spread), rounded to 0.1 ft
```

The 5% term mirrors the pack merge gate (`5 ft + 5% of range`); the 1 ft
floor is a guess at foot-point and calibration error close to a camera. With
two or more cameras the spread captures their disagreement. It is null only
when the object has no current member with a site-feet placement. Tagged
Inferred until compared with surveyed positions.

## Relation to existing routes

- `/v1/push/map/live` keeps serving the 2D floorplan in map coordinates.
- `/v1/site/objects` is the history replay; its shape is unchanged. A client
  can back-fill trails from it, then follow with `/live`.

## Not in this API

Standing state (parked vehicles, packages, bins, open gates), streaming
transport, identity (no names, handles or person ids), interior spaces.
Parked vehicles are tracked in shadow mode and recorded only; no route serves
them yet (see "Standing state (shadow mode)").

## Fixtures

`fixtures/contract/v1_site_model.json`, `v1_site_objects_live.json` and
`v1_capabilities_site.json` are golden responses built from synthetic data
(see `tests/site_api_support.py`).
