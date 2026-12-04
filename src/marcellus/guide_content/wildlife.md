---
title: Wildlife finder
section: tuning
order: 6
routes: ["/wildlife"]
config: ["wildlife"]
---

Frigate's model decides what becomes an event. When it scores an animal too
low, nothing is recorded: no event, no review item, and no example to train
the next model on. The wildlife finder looks again at exactly the footage
where that can happen. These are recording segments that had **motion but no
tracked object**. It runs two models that are built for animals over them.

## How it works

1. **Pick segments.** Every 10 minutes a background job takes the configured
   cameras' segments with motion and zero tracked objects that it hasn't
   scanned yet. Only segments inside each camera's `hours` window are taken.
2. **Decode a few frames.** It decodes up to three keyframes per segment,
   spread across the 10 seconds. This is a keyframe-only decode, which is cheap.
3. **Detect.** [MegaDetector](https://github.com/agentmorris/MegaDetector) v6
   looks for anything animal-shaped. Its threshold is set low on purpose, so it
   misses little and its false positives are expected.
4. **Skip known scenery.** Some spots keep fooling the detector, such as a
   pumpkin, a tree trunk or a garden ornament. Once the classifier has called a
   spot "blank" a couple of times, the job skips boxes in that same place. A cat
   that sleeps on the same mat every night is never skipped, because the
   classifier never calls it blank.
5. **Classify.** [SpeciesNet](https://github.com/google/cameratrapai) labels
   each remaining box. A box it is confident is *blank*, *human* or *vehicle* is
   dropped. Anything else is kept, so recall comes first. The species
   probabilities are rolled up into the labels Frigate uses (squirrel, rodent,
   raccoon, possum, cat, ...) to give a suggestion. Treat the suggestion as a
   hint on infrared footage: SpeciesNet's exact species is often wrong at
   night, even when the family is right.
6. **Group into visits.** Hits on one camera close together in time become one
   visit.

## Species for wildlife-camera sightings

An external wildlife camera such as Bernardo runs its own detector, which says
"animal" and nothing more. Each run of the finder first looks for that
camera's finished animal sightings, fetches the still each animal box was
drawn on, and runs SpeciesNet on the box. The result (for example raccoon,
cat, rodent or bird, with SpeciesNet's own top species name) is attached to
the sighting, and its title names the animal once the score reaches 50%. It
appears within one run (10 minutes) of the sighting finishing, and costs a
second or two per sighting.

Stills are read the way a viewer shows them. Bernardo stores its upside-down
IR camera's stills unrotated with an orientation tag, and its boxes match the
rotated picture.

`GET /v1/sightings?species=raccoon,cat` keeps the sightings SpeciesNet named
as one of those animals.

## A second opinion on Frigate's animal events

Frigate's own model names animals too (raccoon, rodent, rabbit, dog), and it
mixes them up at night. After the sightings, each run classifies Frigate's
finished animal events the same way: SpeciesNet on the box in the event's
snapshot. Frigate's label is never changed; the result is stored beside the
event as a second opinion, with two flags:

- **agrees**: SpeciesNet's animal is Frigate's.
- **named**: the event should go by SpeciesNet's animal. It is sure (50% or
  more) and either agrees, or Frigate's label is not one it may overrule.

On two weeks of events (304) it caught what Frigate's model gets wrong at
night: "raccoons" that were rats, and a pumpkin tracked as a rabbit. It was
wrong about dogs walked past on the street, calling some of them cats with
high confidence. So dogs are on the list it may not overrule.

The reel's events, `/v1/events/search` results and `GET /v1/events/species?ids=`
(up to 200 Frigate event ids, for lists the app gets straight from Frigate)
carry the `species` object. `/v1/events/search?species=rodent` matches the
animal an event goes by: SpeciesNet's where it named the event, else
Frigate's. A night "raccoon" SpeciesNet named a rat turns up as a rodent, not
a raccoon.

## Reviewing — [Wildlife](/wildlife)

- **Scoreboard.** For each camera, the table at the top compares *Frigate
  caught* (wild-animal events Frigate tracked itself) with what the finder
  found. *Missed share* is kept visits ÷ (kept + Frigate caught). Every finder
  visit comes from a segment where Frigate tracked nothing, so each kept visit
  is an animal Frigate missed. As Frigate+ models improve, this share should
  fall.
- **Keep / discard** applies to a whole visit. Click a crop to open the full
  frame with the box drawn.
- **Frigate+** uploads that one frame through Frigate, at full resolution and
  unlabeled. Label it at plus.frigate.video, then request a new model build.
  Sending a frame also marks its visit kept. Frigate pulls the frame from
  recordings, so this only works while the recording still exists (7 days of
  continuous recording here).

Apps read the same visits from `GET /v1/missed` (newest first, 7 days and
pending by default) and `GET /v1/missed/{id}`. They keep or discard a visit
with `POST /v1/missed/{id}/review`, and load images from
`/v1/missed/frames/{id}/frame.jpg` and `crop.jpg`. `GET /v1/missed/summary`
gives the scoreboard. Boxes there are `[x, y, w, h]` from 0 to 1, measured
from the top-left of the saved frame. `species` has the same shape as on
sightings, and is empty when the classifier only got as far as "animal".

## Setup

The models are exported to ONNX once, offline, with
`tools/wildlife_export_models.py`. Its docstring has the exact commands. Install
the `[wildlife]` extra and the systemd timer
(`contrib/marcellus-wildlife.service` / `.timer`), then enable the section.
`marcellus wildlife scan --start 2026-10-17T00:00-07:00 --end 2026-10-18T00:00-07:00 -c gate-walkway`
backfills a past window, which is useful for checking a known sighting.
`marcellus wildlife stats` prints the scoreboard.

Cost scales with each camera's count of motion-only segments, which varies a
lot between cameras. Start with the cameras where animals actually go. Set
`hours` on cameras with no useful night view.

## Configuration

`wildlife:`

| Setting | Default | What it does |
|---|---|---|
| `enabled` | false | Turn the finder on. The timer job does nothing while this is false. |
| `cameras` | {} | Map of camera name to options. Only these cameras are scanned. Each entry may set `hours: [start, end]` in local time for a daytime-only camera, e.g. `package: {hours: [7, 19]}`. |
| `timezone` | "" | IANA zone the `hours` windows are read in, e.g. America/Los_Angeles. Empty means the host clock, which is often UTC. |
| `detector_path` | /opt/marcellus/data/models/wildlife/MDV6-yolov10-c.onnx | MegaDetector v6 ONNX file written by the export script. |
| `classifier_path` | /opt/marcellus/data/models/wildlife/speciesnet-v4.0.3a-crop.onnx | SpeciesNet crop-classifier ONNX file written by the export script. |
| `classifier_labels_path` | …/speciesnet-v4.0.3a-crop.labels.txt | SpeciesNet's class list, one taxonomy string per line, in model output order. |
| `frame_width` | 1280 | Width frames are scaled to before detection. Small animals far from the camera need 1280; 640 lost an overhead squirrel. |
| `frames_per_segment` | 3 | Keyframes sampled per 10s segment. More catches quicker dashes and costs proportionally more CPU. |
| `vaapi_device` | "" | Render node for hardware keyframe decode, e.g. `/dev/dri/renderD128`. Empty decodes in software. Frames are identical either way; a failed hardware decode retries in software. |
| `min_detector_score` | 0.2 | MegaDetector score floor for a candidate box. Low on purpose, because the classifier does the rejecting. |
| `reject_score` | 0.8 | A box whose blank, human or vehicle probability reaches this is dropped. Lower it to drop more doubtful boxes. |
| `exclude_suggestions` | ["bird"] | Suggestions recorded but never queued for review. Frigate already tracks birds. |
| `scenery_iou` | 0.6 | How closely a new box must overlap a past blank box to count as the same spot. |
| `scenery_min_blanks` | 2 | Blank calls at a spot before it is skipped as scenery. 0 turns learned scenery off, which classifies every box. |
| `scenery_memory_h` | 48 | Hours a blank call is remembered. After that the spot is classified again, so a moved object is not skipped forever. |
| `visit_gap_s` | 60 | Animal hits on one camera within this many seconds join the same visit. |
| `max_visit_s` | 900 | Longest single visit. A longer stay is split into several reviewable visits. |
| `process_delay_s` | 120 | Wait this long after a segment ends before scanning it, so the recording is committed. |
| `lookback_s` | 86400 | How far back each run looks for unscanned segments. This lets a run that fell behind catch up. |
| `max_runtime_s` | 540 | Time budget for one run. The rest waits for the next run. Keep it under the 10-minute timer interval. |
| `sightings` | true | Also name the species of external sources' animal sightings (Bernardo), from the stills their boxes were drawn on. |
| `sightings_lookback_d` | 14 | How many days back an unclassified animal sighting is still picked up. |
| `sightings_per_run` | 50 | Most sightings classified in one run, newest first. |
| `events` | true | Also give Frigate's own animal events a second opinion, from their snapshots. |
| `events_lookback_d` | 14 | How many days back an unclassified animal event is still picked up. |
| `events_per_run` | 100 | Most events classified in one run, newest first. |
| `event_labels` | bear, bird, cat, coyote, deer, dog, fox, opossum, possum, rabbit, raccoon, rodent, skunk, squirrel | Frigate labels that count as animal events. |
| `event_keep_labels` | dog | Frigate labels SpeciesNet may agree with but never overrule. |
| `threads` | 2 | onnxruntime threads. The unit also runs at the lowest CPU and I/O priority. |
| `output_dir` | /opt/marcellus/data/wildlife | Where crops and frame previews of animal hits are saved. Must be writable by the service. |
| `retention_days` | 30 | Finder rows and images older than this are deleted. |
| `max_attempts` | 3 | How many runs retry a segment that failed to decode before it is given up. |
| `http_timeout_s` | 60 | Timeout for a Frigate+ upload, during which Frigate extracts the frame and posts it upstream. |
