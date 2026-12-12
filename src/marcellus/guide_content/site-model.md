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
