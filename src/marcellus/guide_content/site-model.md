---
title: Site model (optional)
section: operations
order: 10
config: ["site_model"]
---

By default Marcellus places a detection on the map with a flat-ground model:
it assumes the object's feet are on level ground and uses each camera's
`camera_optics` (field of view, mount height, tilt) to work out where they
are. That is good enough to separate walking from running, but it cannot
know about steps, slopes, raised decks, walls or other objects in the way.

A **site pack** is an optional file that replaces that guess with a model of
your actual site. It carries each camera's calibrated position and
orientation, plus a compact 3D model of the terrain, raised surfaces and
solid objects. With a pack, Marcellus follows the ray from the camera
through the detection's feet until it meets the ground, so positions are
real feet on the real site, with a height, and it can tell when the feet are
hidden behind something.

A site pack is **produced by a separate, private modelling tool**, not by
Marcellus. It describes your property, so keep it out of version control and
off any public share. Marcellus only reads it.

## Setup

1. Copy the pack file to the machine running Marcellus, somewhere the
   service can read, for example next to your sidecar config.
2. Add a `site_model` section to the config and restart:

   ```yaml
   site_model:
     enabled: true
     pack_path: /etc/marcellus/site_pack.json
   ```

3. Make sure the cameras are placed on the [Map](/map) and the map scale is
   set. Marcellus fits the pack's camera positions to your floorplan
   positions (rotation, scale and offset) and needs at least two cameras
   that appear in both.

| Key | What it does |
| --- | --- |
| `enabled` | Turns the site pack on or off; default `false`, which behaves exactly as if the section were absent. |
| `pack_path` | Path of the site pack file to load; empty by default, which means no pack. Marcellus reloads it when the file changes. |
| `model_dir` | Directory with `site_app.json` and the 3D model files (`<version>.usdz`, optionally `.glb`) that a client can download from `/v1/site/model`; empty by default, which turns those routes off. Independent of `enabled`. |
| `standing` | A nested block that remembers parked vehicles between Frigate's short events; off by default (`standing.enabled: false`), and in this release it only records, with nothing served. See the reference page "Standing state (shadow mode)". |

| `geo` | A nested block with optional `latitude`, `longitude` (degrees) and `north_offset_deg` (clockwise from true north to the site's +y axis, default 0) that `/v1/site/model` serves so a client can compute the sun or look up weather; latitude and longitude fall back to `encounters.latitude` and `encounters.longitude`, and with either missing no location is served. |

## How it behaves

- **Packed cameras override `camera_optics`** for map positions. A camera
  that is in the pack is placed only by the pack: if a detection cannot be
  placed (feet below the frame, too far or off the model, standing against a
  wall or object, or hidden behind something) it simply has no map position,
  and Marcellus does not fall back to the flat guess for that camera.
- **Cameras not in the pack** keep the flat-ground model unchanged.
- **Missing, unreadable or unsupported pack:** Marcellus logs one warning
  and behaves as if there were no pack.
- **Fewer than two shared cameras** between the pack and the map layout means
  there is no way to line the pack up with the floorplan, so the pack is not
  used for map positions until there are.
- Tracks placed by the pack carry a height and a `placed_by` marker in the
  map APIs, and merge across cameras with a tighter gate when both cameras
  are marked calibrated in the pack.

## Objects that keep their identity

With a pack loaded, Marcellus also follows each person or vehicle as one
**object** with a short stable id (`o1`, `o2`, and so on), however many
cameras see it and however often a camera loses and re-finds the track.

- Sightings from different cameras join one object once they have stayed
  close together (within the same distance gate used for merging) for about
  a second. The object's position is the average of its cameras' positions,
  weighted towards the nearer camera.
- An object keeps its id through a gap of a few seconds; with no sighting
  for 4 seconds it ends. If one camera's track suddenly jumps several feet
  away from where the others agree the object is, it is split off as a
  separate object.
- Two tracks from the same camera that are visible at the same time never
  share an object, and objects with different (or unknown) labels never
  merge.
- On the [Map](/map) page, objects are drawn with their id, a thin line from
  each camera that currently sees them, and a height tag such as "+8 ft"
  when they are well above the ground (on a deck or a roof, say). Installs
  without a pack show nothing extra.
- The live map data (`/v1/push/map/live`) carries these as an additive
  `fused_objects` list while the tracker is running.

To look back, `GET /v1/site/objects?after=<unix time>&before=<unix time>`
replays the recorded camera tracks through the same rules and returns the
objects and their paths in the pack's own coordinates (feet), plus each
recorded track and the object it ended up in. The window can be at most one
hour; the call needs a loaded pack and the push capture recorder to have
data for that time. Only positions placed by the pack are used.

## Checking it

The map track endpoint reports `placed_by` (`site_pack` or `flat`) and, for
pack placements, the site coordinates of each point. The live map lists
`placed_by` on objects placed by the pack. Internally Marcellus also keeps a
status summary (loaded or not, pack version and generation time, cameras in
the pack, and the fit between the pack and your floorplan as an RMS error in
feet); a large RMS usually means a camera marker on the map is out of place.
A page that shows this summary is planned. Until then, check the Marcellus
log: a pack that is missing, unreadable or unsupported produces a single
warning line.

## For other apps

Two read-only routes serve a client that draws the property model:
`GET /v1/site/model` (metadata and download links for the model in
`model_dir`) and `GET /v1/site/objects/live` (what the tracker holds right
now, in site feet, with heading, speed and an estimated radius). Both sit
behind the normal sign-in. The reference page "Site API" has the details.

## Places

A site pack may also carry a `places` list: named parking spots and doors
with a position, heading, size and a snapping margin around its footprint. A pack without it loads
exactly as before, and a malformed entry is skipped with one warning rather
than failing the pack. Places are used by the standing-state tracker (see the
reference page "Standing state (shadow mode)").
