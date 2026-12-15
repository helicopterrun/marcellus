# Changelog

All notable changes to Marcellus (formerly frigate-sidecar). Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/) loosely (pre-1.0: minor releases
may change behaviour). Numbers are pull requests.

## [Unreleased]

### Added

- **Standing things, shadow mode.** The site pack may carry named `places`
  (parking bays, doors; `Pack.places`, `nearest_place`), and
  `site_model.standing` (off by default) tracks parked vehicles across
  Frigate's short events into a new `standing_items` table: merge by place or
  distance, confirm from the `frigate/events` heartbeat and a once-a-minute
  poll of open events, hold as `unconfirmed` rather than guess, and never
  treat a silent feed as a departure. It only records and logs; no route or
  capability serves it yet. See the "Standing state (shadow mode)" reference.
- **Scrub live tap (#219).** `scrub.live_tap` (off by default) feeds the
  recent tier's live edge from one long-running ffmpeg per camera on the
  go2rtc restream (`<camera>-sub` when it exists and has the camera's
  shape, else the main stream), keyframes only, instead of decoding every
  new recording segment of the main stream: ~0.01-0.02 core per camera
  against ~0.04. The restream is the one Frigate's detect role reads, so
  frames are placed with the same detect->record clock shift as events
  (annotation offset plus segment-clock correction); the new
  `fsc scrub tap-calibrate` reports any residual. Recordings stay the backstop: while a reader
  is down the recording pass resumes on its own, and any span the tap
  missed is backfilled. Status page gains a **Live tap** card; the cycle
  log gains `tap_frames`, `tap_cells`, `tap_cpu_s` and `tap_covered`.
  While a camera's tap keeps its tier within a tick of now, the recording
  pass is skipped for it (letting recordings go first decoded them every
  tick anyway and discarded most tapped frames).
- **Reel events carry Frigate's box.** `/v1/reel` events (and so
  `/v1/timeline` lanes) gain `box`: Frigate's `data.box`, `[x, y, w, h]`
  normalised 0..1, as stored; `null` when Frigate recorded none. Feeds the
  app's Yard heat map without one request per event.
- **Shadow counters survive a restart.** `/v1/push/status` gains `counters`
  (`encounter_merge.shadow`, `geometric_dedup.shadow`, and the applied and
  re-entry counts), kept in the database.
- **Replay:** five scenarios for the changed paths, template steps that name
  their own `camera` and `track`, a scenario `policy` block, and
  `tools/replay_card.py --dry-run --policy FILE` to run under a real ladder
  and zone classes.
- **Decisions feed shows what was sent.** Each `/v1/push/decisions` row can
  now carry `title`, `body`, `collapse_id`, `thread_id`, `encounter_id`,
  `kind`, `ephemeral` and `devices` (per device: `row`, `live_activity`,
  `live_activity_and_row`, `live_activity_then_row`, `row_deferred` or
  `nothing`). Resolve and urgent re-sound deliveries are recorded as rows of
  their own (`mutation` `resolve` and `resound`).
- **`/v1/push/status` lists `device_states`**: per device, whether Glance
  arrives as a Live Activity or as Notification Center rows (a device that
  has lost its push-to-start token gets rows).
- **Resolve rows say what happened.** The resolve push now keeps the row's
  zone title, label, encounter and Notification Center group, carries a
  picture of the event's final snapshot, and states a real duration
  (`left after 40 s`, or `brief visit` under 5 s) where it used to read "left
  after just now". New optional payload fields on resolve: `duration_s`,
  `started_ts`, `ended_ts`, and `media`.
- **Visit class, record-only.** With `encounters.visit_class` turned on,
  each visit that includes a person is labelled resident, car arrival,
  pass-by, crossing, appeared inside or unseen, from how close the person came
  to a line drawn on one camera. The label is stored on the encounter and
  logged; it changes no notification. Off by default.
- **`/v1` for the review inbox, event labels and missed detections**, so a
  native app can triage without the web pages. Same logic and tables as
  `/inbox`, `/label` and `/wildlife`, which are unchanged.
  - **Inbox:** `GET /v1/inbox`, `POST /v1/inbox/verdict`, `POST /v1/inbox/undo`.
    Times are epoch seconds. Frigate+ outcomes are one flat `plus` object, and
    `undo_until` says when the upload leaves.
  - **Labels:** `PUT`/`DELETE /v1/events/{id}/label` and
    `GET /v1/labels?event_ids=` (1–200).
  - **Missed detections:** `GET /v1/missed` (paged by `before`),
    `/v1/missed/{id}`, `POST /v1/missed/{id}/review`, `/v1/missed/summary`, and
    the frame and crop images (cached as immutable).
  - **Shapes:** boxes are `[x, y, w, h]`, converted from the finder's stored
    corners. `species` has the sightings' shape.
  - **Stricter than the web routes:** a bad value is a 422 `invalid` (for
    example `review=bogus`, which `/wildlife.json` quietly treats as pending),
    and undoing an unanswered key is a 404.
  - **Capabilities** gain `inbox`, `labels` and `missed`. Seven new contract
    fixtures.
- **A second opinion on Frigate's animal events.** The wildlife job now also
  runs SpeciesNet on the snapshot box of each finished Frigate animal event and
  stores the result beside it as `species` on reel events, on
  `/v1/events/search` results and on the new `GET /v1/events/species?ids=`.
  Frigate's label is never changed. `species.agrees` says whether the two
  models match, and `species.named` says the event should go by SpeciesNet's
  animal. Measured on 304 events, it catches night "raccoons" that were rats
  and a pumpkin tracked as a rabbit, but calls some street dogs cats, so it
  never overrules `dog` (`wildlife.event_keep_labels`). New `species=` filters
  on `/v1/events/search` (the animal an event goes by) and `/v1/sightings`
  (comma lists, case-insensitive).

### Changed

- **Routing follows where the subject is now.** A card is routed by the
  zones its tracks currently occupy (from the object stream), not by the
  review's zone list, which keeps every zone already left. A visit that
  brushed an off-limits zone is Urgent while inside and lowered silently
  after. Decision rows gain `zones_current` beside the accumulated `zones`.
- **A card shared by two cameras does not flip levels.** It holds the highest
  level any live contributing track supports (`held_by_other_camera`).
- **One Urgent banner per visit** now also counts across cards that share an
  encounter, so a second camera seeing the same person does not alert again.
- **Live copy states real elapsed time** (`45 s`, `3 min`; nothing under 5 s)
  where it read "just now".
- **"Not this" never raises a cell** and accepts `level` (`silent` or
  `ignore`); the response gains `changed`.
- **Stale device registrations age out** after `push.device_max_age_days`
  (default 30) with neither a re-registration nor a delivery receipt.
- **With `push.encounter_merge` on** (still off by default), a card stays
  open until its last contributing track ends, and a resolved card reopens
  when its encounter continues on another camera.

- **Ignore means no delivery.** A worry nudge (approaching, running, night)
  no longer lifts a person Ignore cell to a Quiet push. The decision row
  records `nudge_up_ignored` so it still shows in Recent Decisions.
- **A resolve never creates a Notification Center row.** It goes only to
  devices that already hold a row for that card, including when a zone
  override fired. An override to Ignore no longer marks the story as kept.
- **A returning subject reopens its row.** A new Frigate track on the same
  camera, for the same kind of subject, within
  `push.delivery_reentry_window_s` (default 120 s) of a delivered story ending
  reopens that story's card and updates its row passively, where it used to
  add a second row. It sounds only if the level rises.
- **One Urgent banner per story.** A story that rises to Urgent again within
  `push.delivery_urgent_banner_cooldown_s` (default 120 s) updates its row and
  Live Activity without a second banner. The urgent re-sound cap
  `push.delivery_urgent_resound_max` now defaults to 1 (was 5).
- **Brief Quiet visits do not stay.** A Quiet row whose visit ends within
  `push.delivery_quiet_brief_resolve_s` (default 20 s) is removed when it
  ends. Urgent rows are unaffected.

- **Frigate 0.18.2 is verified in production.** It has run on one server
  (build 0.18.2-cfa08c5) for several weeks as of 2026-12-03, with Marcellus in
  daily use. The compatibility tables in the README and
  `docs/frigate-compatibility.md` say so (#203).

## [0.6.0] - 2026-12-03

### Upgrade notes

- **Event times now include a per-segment correction, on by default.**
  `scrub.segment_clock_correction` (default `true`) adds `0.5 s − f` to the
  per-camera event clock offset, where `f` is the recording segment's own
  sub-second start error (Frigate names segments after whole seconds). Your
  existing offsets — Frigate's `detect.annotation_offset` and the values
  applied from Settings › Event alignment — are left exactly as they are and
  keep their meaning: the shift that is right on average. Over the events any
  offset was fitted on, `f` averages about 0.5 on a drifting camera, so the
  average alignment does not move; only the spread around it shrinks. Where
  the sidecar cannot pin `f` (no recordings rows, a gap, a camera whose clock
  never drifts) the term is zero and the old offset applies alone. For the
  best result, re-run **Measure cameras** (or the calibrator) once after
  upgrading: both now measure with the correction in place, which removes the
  small bias (up to a few hundred milliseconds) an older value can carry. Set
  `scrub.segment_clock_correction: false` to get the previous behaviour
  byte-for-byte.
- **Proxy credentials:** proxied Frigate paths now need the caller's own
  credential; see Security below.
- **Memory:** an existing systemd install keeps its old unit file. Add
  `Environment=MALLOC_ARENA_MAX=2` to it (or a drop-in) and restart; see Fixed.

### Security

- **The proxy no longer lends one caller's Frigate session to another.** The
  sidecar's pooled Frigate clients kept httpx's default cookie jar, so the
  `frigate_token` from any login made through the proxy was stored and sent on
  every later proxied request that carried no cookie of its own. Any client
  that could reach the sidecar could then use Frigate's API (`/api/*`, live
  streams, snapshots, exports, admin writes) as the last user who had signed
  in, with no credentials. Introduced when the proxy moved to a shared client
  (2026-07-30) and present in every release since. The Frigate clients now
  keep no cookies at all, and the catch-all proxy is gated like the sidecar's
  own routes: a request is forwarded only with the caller's own valid
  credential (only `POST /api/login` goes through without one), except when
  Frigate itself has sign-in turned off. If `frigate.proxy_base_url` answers
  requests without a session while Frigate has sign-in on (typically the
  unauthenticated port 5000), every request is now refused with a 502
  `proxy_origin_unprotected` instead of being served.
  **Upgrade:** nothing to change for a `proxy_base_url` on Frigate's
  authenticated port (the default). A client that called proxied Frigate
  paths without a credential and relied on the leak now gets a 401 and has to
  sign in. Consider signing out every Frigate user (or restarting Frigate to
  rotate sessions) after upgrading, and review Frigate's logs for unexpected
  activity.

### Added

- **Species on wildlife-camera sightings.** Bernardo's own detector says only
  "animal"; each `marcellus wildlife scan` run now fetches the still each
  animal box was drawn on and runs SpeciesNet on it (EXIF orientation applied:
  Bernardo's IR stills are stored upside down with an orientation tag, and its
  boxes match the displayed picture). The result is a new `species` object on
  `/v1/sightings` (summary and detail), and titles name the animal
  ("Raccoon · Stairway Low") from a rolled-up score of 0.5. It carries the
  label's confidence plus the top 3 rolled-up candidates and SpeciesNet's own
  top 3 classes. New
  `wildlife.sightings*` options, `external_species` table; sighting fixtures
  updated. On two weeks of prod sightings: 33 of 34 named (12 raccoon, 8 cat,
  8 rodent, ...), ~1.3 s each.
- **Suggested condensed settings per camera** on `/v1/motion/{camera}/noise`
  (`suggested`, `suggestion`). Once a day the change pass replays each
  camera's last 48 h of change grids under a ladder of `level`/`min_cells`
  settings, measuring frames kept against Frigate object arrivals still seen,
  and suggests the most sensitive setting keeping at most 20% of frames
  without losing arrivals. Withheld until a week of history. New
  `change.suggest_*` options; `v1_motion_noise.json` fixture updated.
- **For Elsinore's reel (motion visibility):**
  - **`GET /v1/scrub/{camera}/activity`:** each gridded frame's 4-byte record
    head (status/night, score, hot) for long spans. 48 h at 1 s is ~166 KB
    gzipped, against ~58 MB of full grid files.
  - **`/sheets` entries** carry `change_count` / `change_url` when change grids
    are on.
  - **Capabilities:** `change.activity`, `change.sheet_fields`.
  - **New contract fixtures:**
    - `v1_change_blob.json`: a golden `.chg` blob with its byte-level
      decoding.
    - `v1_scrub_activity.json`.
    - `v1_scrub_sheets_with_change.json`.
- **Apply, disable, enable and remove motion masks from `/tuning/masks`.** Step
  5 of docs/motion-visibility-spec.md, behind `tuning.apply_enabled`, which is
  off by default.
  - **How it writes:** through Frigate's own `PUT /api/config/set`, the
    mask editor's path. It writes config.yml in place, validates, and applies
    live with no restart.
  - **Before each write:**
    - the proposal is recomputed from fresh data and must be unchanged;
    - the camera's live motion settings must match config.yml, or a
      live-only tweak would be reverted;
    - a copy of config.yml is saved to `tuning.backup_dir`.
  - **After it:** the file is read back to confirm, and the change is recorded
    in a new `tuning_actions` table.
  - **Follow-up:** after `tuning.followup_h` (24 h), motion and tracked
    objects are compared before and after. A warning appears if objects fell
    or motion didn't; nothing is undone automatically.
  - **No git commit** of Frigate's config.
- **Masks tab (`/tuning/masks`): motion-mask proposals, read-only.** Step 4 of
  docs/motion-visibility-spec.md.
  - **What it proposes:** areas the change grids show changing all the time,
    excluding anywhere a mask could blind Frigate. The guard covers where
    people, vehicles or the camera's own tracked labels have been, every
    zone except full-frame ones, and a one-cell margin.
  - **Shown over the newest day and night frames,** with layers for noise,
    guarded cells, existing masks and proposals.
  - **A replayed preview:** changed frames before and after, Frigate motion
    segments left with no motion, and tracked objects touching a proposal,
    per label.
  - **Each proposal includes** the Frigate `motion: mask:` YAML to add by
    hand. Nothing is written to Frigate.
  - **New `tuning:` config:** `window_d`, `min_component_cells`,
    `guard_min_events`, `guard_dilate_cells`, `extra_guard_labels`.
- **`GET /v1/motion/{camera}/heatmap`**, Frigate's own 16×16 per-segment
  motion heatmaps (Frigate 0.18+) bucketed by `scale`. Step 3 of
  docs/motion-visibility-spec.md: the coarse fallback where there are no change
  grids.
  - **`recorded`** tells "nothing moved" from "not recorded".
  - **`heatmap_since`** says where the heatmaps begin.
  - **Limits:** at most 24 h per request, with a 3 s deadline.
  - **Capabilities:** gain `motion.heatmap`, false on Frigate 0.17.
- **Change grids, a condensed timeline and a noise map under `/v1`** (step 2
  of docs/motion-visibility-spec.md):
  - **`GET /v1/scrub/{camera}/change`** indexes the grid blobs for a window,
    keyed like the sheets they describe, and lists not-yet-gridded spans as
    `missing`.
  - **`GET /v1/scrub/{camera}/change/{start}-{interval}-{count}.chg`** serves
    one blob. It is immutable and gzipped to clients that accept it.
  - **`GET /v1/condensed/{camera}`** returns `change` / `static` / `unknown`
    runs that tile the window. `unknown` is never shown as `static`. Options:
    `region`, `level`, `min_cells`, `ignore_noisy`, `pad_s` and `merge_gap_s`.
    Windows are capped at `change.condensed_max_span_s`.
  - **`GET /v1/motion/{camera}/noise`** is the per-cell, per-regime change
    share that `ignore_noisy` uses. A cell is noisy above
    `change.noise_max_share`, default 0.10.
  - **Capabilities** gain `change`, `condensed` and `motion.noise`.
  - **Contract fixtures:** new fixtures for the three JSON endpoints, and
    `capabilities.json` is regenerated. Additive.
- **Per-frame change grids over the scrub cache** (step 1 of
  docs/motion-visibility-spec.md). A new `marcellus scrub change` command, run
  every minute by `contrib/marcellus-change.service` / `.timer` at low
  priority, reads the sheets the generator has already published (no video
  decoding) and records, for every frame of the 1 s and 5 s tiers, a 48-wide
  grid of where it differs from the frame before it, at three levels. Blobs
  are stored gzipped beside each sheet and pruned with it; an hourly
  per-cell `change_rollup` is kept 120 days for tuning. A frame after a gap or
  a whole-frame brightness jump gets no grid rather than a guess. Measured on
  12 cameras: about 4.6 ms of CPU and 7-33 bytes of disk per frame. Off by
  default (`change.enabled`); nothing serves the grids yet.
- **An absolute motion level on `/v1/motion`.** `values` stays Frigate's 0-100
  normalised to the window's own peak, which can't be compared between
  windows. The response gains `rate` (Frigate's per-segment motion counter per
  recorded second, apportioned onto the same grid), `recorded` (fraction of
  each bucket with recordings), `rate_reference` (the camera's 95th-percentile
  5-minute rate over the last 7 days) and `rate_unit`, read from `frigate.db`
  off the event loop behind its own gate and a 1.5 s deadline; on a failure or
  a miss the response is the old shape. Comparable within one camera only.
  `/v1/capabilities` gains `motion.rate`. Additive; `/v1/reel` is unchanged.

- **Event ids on encounter stops and card pushes.** Each `/v1/encounters` stop
  (and `/v1/encounters/{id}`, `/v1/timeline`) gains `event_id`, the Frigate
  event id of the stop's lead event (first alert member's first detection,
  else the first member's: the `primary_event_id` rule within the stop), and
  `label`, that event's Frigate label; both null when unknown. Card pushes
  gain `event_id` and `label` for the tracked object the mutation is about,
  omitted when not known (for example after a cross-camera merge). The app can
  then draw the event from the first frame when a Review card or notification
  opens. Additive, `v` stays 1. No names, handles or face ids are added to
  pushes. The label is recorded at link time from the Frigate event rows the
  encounter linker already reads (new nullable `encounter_members.lead_label`
  column, added on startup); older rows fall back to a single-label review's
  label, else null.
- **Bearer tokens on the sidecar's routes.** The session gate accepts
  `Authorization: Bearer <token>` wherever it accepts the `frigate_token`
  cookie, as Frigate does.
- **`fsc init` finds Frigate instead of asking.** It reads Frigate's `/api/config`
  and its `config.yml` (a file counts only if its cameras match the running
  Frigate's; nothing is ever written to Frigate), summarises what it found
  (cameras, sign-in, TLS, database path, MQTT broker and user) and asks you to
  confirm or edit it once. Only the host-side media folder is normally typed;
  a `recordings` folder given by mistake is corrected to the folder above it.
  Passwords are never read from Frigate's config.
- **Push from `init`:** an optional "Set up push alerts now?" step writes the
  broker into `sidecar.yml` and the MQTT password only into an env file
  (`/etc/marcellus-push.env`, mode 0600, for systemd; the install directory's
  `.env` for Docker, or `--env-file`), then tests the connection with the
  doctor's MQTT check. Not root, or inside the container: it prints the exact
  commands instead. New flags `--enable-push`, `--mqtt-host/-port/-user`,
  `--mqtt-password-file`, `--env-file`; `--force` now re-runs over an existing
  config keeping its values and unrelated settings.
- **The installer ends with `fsc doctor`:** both install paths print the
  checklist, then either "everything is working" or "N checks need attention:
  fix them and run `<command>` again". It never fails the install and is
  skipped with one line for a release without `doctor`.
- `marcellus doctor` (also `fsc doctor`): a read-only checklist of the config,
  both Frigate addresses (including the untrusted-certificate and
  http-to-an-https-port diagnoses), Frigate's database and recordings paths,
  the scrub cache, ffmpeg, MQTT (it waits for a real message from Frigate),
  the push relay and the running service. One line per check, a one-line fix
  for anything wrong, exit code 1 on a failure; `--json` gives a stable list
  for scripts. A new guide page, "Check your install", explains it.
- **Event-loop lag in `/healthz`.** `checks.loop_lag_max_ms` is the longest the
  sidecar's event loop was held over the last minute (informational: it never
  changes the status or the 503), and a hold longer than 250 ms is logged, at
  most once every 30 s. The proxy's "slow upstream acquire" warning now splits
  the wait into `pool_wait`, `connect`, `write` and `headers`.
- **`GET /analysis/segment-clock?camera=&ts=`** — read-only diagnostics: the
  recording segments around `ts` with their estimated start error and how
  tightly it is pinned, and the shift an event at `ts` gets.

### Changed

- **Installer pinned to its release:** one `MARCELLUS_VERSION` in `install.sh`
  (default: the release it ships with) now decides the image train, the
  `docker-compose.yml`/`.env.example` downloaded (from that tag, not `main`) and
  the bare-metal install, which installs the release's wheel from the GitHub
  release instead of `pip install git+https` from `main` (no git needed on the
  host; a failed download stops with an error and does not fall back to `main`).
  `MARCELLUS_VERSION=main` installs the development branch on purpose. The
  README and guide one-liners now name the release tag. Upgrading Docker installs
  replaces `docker-compose.yml` (the old one is kept as `.bak-*`). A test fails
  if the script's version disagrees with `__version__`.
- **Event, review and path times on the reel, highlights, `continues` links
  and encounter linking are corrected for each recording segment's
  sub-second start error** (`analysis/segment_clock.py`). A constant
  per-camera offset left event bars up to about half a second ahead of or
  behind the picture, in a sawtooth that drifts over hours; measured on the
  reference deployment the per-event spread fell from 0.24–0.35 s to
  0.03–0.09 s (standard deviation). Estimated read-only from Frigate's
  `recordings` table, cached per camera in bounded memory, no schema change.
  Times for recent windows can differ from what a client cached before the
  upgrade by up to ±0.6 s; nothing on the wire changes shape.
- **The annotation-offset measurement** (`fsc analysis annotation-offset`,
  Settings › Measure cameras, the calibrator's frames) **measures with the
  correction applied**, so its suggested value is the constant the corrected
  shift expects; results carry `segment_clock_corrected`.

### Fixed

- **The service no longer grows to 4+ GB and pushes the host into swap.**
  With ~30 threads (scrub decoding, face enrichment, onnxruntime, the web
  server), glibc's per-thread malloc arenas kept freed memory instead of
  returning it. On a 14-camera host the service reached about 4.4 GB (RAM plus
  swap) within an hour and filled swap until Frigate itself slowed. The
  systemd unit, `install.sh` and the Docker image now set `MALLOC_ARENA_MAX=2`;
  the same host then levels off at about 2.7 GB.
- **`/v1/highlights` no longer stalls every other request, recorded video
  included.** It ran its Frigate-database read on the event loop, and that read
  sorted every event the camera ever had (`data` blobs included) to return one
  page: about a quarter of a second per call on a camera with ~29k events. A
  client walking a camera's index (hundreds of pages a minute) held the loop
  for nearly half of each minute, and proxied recorded-video requests queued
  behind it for seconds. The page is now read newest-first off Frigate's
  start-time index (stopping once the page is full; a camera with few events
  uses its own index), only the page's rows are read in full, and the read
  runs on a worker thread, at most two at a time. A request that has queued
  for a slot for 5 s is answered 503 (`upstream_busy`, `Retry-After: 2`); one
  whose caller has gone by then is dropped without reading. On SQLite 3.38+ the
  event scores are cut out of `data` in SQL instead of parsing the whole blob
  in Python (rows whose `data` isn't plain JSON, such as Python's `NaN`, are
  still parsed in Python); older SQLite keeps the Python parse. The startup log
  says which (`highlights: SQLite <version> -- event scores read …`). Old,
  settled pages (`before` an hour or more in the past, no event still running)
  are also kept in memory for five minutes. The response is unchanged: same
  events, same scores, same order (ties on start time break the way the stock
  query broke them) and no new caching headers.
- **Proxied video, images and playlists are no longer gzipped.** Which media
  types Starlette's gzip middleware skips depends on its version; the sidecar
  now decides itself: `/vod/` and `/live/` paths, `video/*`, `audio/*`, images
  other than SVG, HLS playlists, `application/octet-stream`, archives, 206 and
  `pathsend` responses and anything already encoded pass through untouched.
  HTML and JSON still compress, at level 6 instead of 9.
- **Docker install order:** `install.sh` used to start the container and only
  then tell you to edit the host paths in `.env`; a wrong or missing path was
  mounted by Docker as an empty root-owned directory, so nothing errored and
  nothing worked. It now settles `FRIGATE_CONFIG`, `FRIGATE_DB_DIR` and
  `FRIGATE_RECORDINGS` first (detected from a running Frigate container or common
  locations, confirmed or typed in a terminal, or passed as environment
  variables), writes `.env`, checks each (exists, right kind, readable; an empty
  recordings folder only warns) and only then runs `init` and starts the
  container, waiting for it to report healthy. Without a terminal
  (`curl | bash`) it proceeds only when every path was detected and checks out,
  otherwise it stops with nothing started and says what to pass. Existing `.env`
  values are kept and re-checked on re-runs. `init` is now given the matching
  in-container paths instead of asking for them.

## [0.5.0] - 2026-11-18

### Upgrade notes

Written for operators upgrading from 0.4.0. Everything in the 0.4.0 notes
below still applies unchanged, including the push transport and relay
credential behaviour (the new default `push.transport: auto` only changes what
happens when no transport was set; an explicit `relay` or `mock` is untouched).

- **Database durability trade.** Every sidecar database connection now sets
  `synchronous = NORMAL` (WAL mode stays). Commits no longer fsync while holding
  the write lock, which removes the `database is locked` stalls seen on a disk
  shared with Frigate's recordings. The database stays consistent across a crash
  or power cut, but the last few transactions before one may be rolled back.
  Nothing to configure; no schema change.
- **`frigate.verify_tls`** is a new setting, default `true`: certificate checks
  stay strict and existing installs behave exactly as before. A stock Frigate
  serves its sign-in port (8971) with a self-signed certificate; if the sidecar
  cannot reach it, `/healthz` now says `tls_untrusted` and you can set
  `verify_tls: false` (affects Frigate's two origins only).
- **Frigate with sign-in turned off is now admitted automatically.** When
  Frigate reports `auth.enabled: false` and serves a request with no
  credential, the sidecar's own routes also accept requests without a session
  (no more `sidecar.require_frigate_auth: false` for that case). That means
  anything that can reach the sidecar's `bind_host`/`bind_port` can use it,
  exactly as it could use Frigate; keep it on a trusted network or behind a
  proxy. Frigate with sign-in on, `proxy.auth_secret` set, or a login-requiring
  reverse proxy keeps the session requirement.
- **Installer:** re-running `install.sh` on a bare-metal host with a pre-rename
  `frigate-sidecar` install now stops with migration steps instead of creating a
  second user and unit beside it (see "Upgrading from frigate-sidecar" in
  `docs/deployment.md`). `ALLOW_LEGACY_COEXIST=1` keeps the old behaviour.
- **Docker:** `install.sh` and `docker-compose.yml` now pin `:0.5`. The new
  `-full` image (`:0.5-full`, amd64 only, face recognition) is available;
  the default image is unchanged.

### Added

- **`frigate.verify_tls`** (default `true`). Set it to `false` to accept
  Frigate's self-signed certificate: certificate checks are then off for
  connections to Frigate's two origins only (HTTP and WebSocket), never for the
  push relay, APNs, UniFi Protect or external sources. `fsc init` probes the
  sign-in port when it has a Frigate address, picks the scheme that answers,
  and asks whether to trust a self-signed certificate (default yes on a
  private address); `--non-interactive` keeps the strict default and prints a
  warning naming the setting. When `--frigate-url` is given, the sign-in URL now
  defaults to `https://` on the same host, port 8971. The example config uses
  `https://` for that port.
- **Frigate with sign-in turned off.** The sidecar's own routes (`/v1`, pages,
  `/faces`, ...) now admit requests that carry no Frigate cookie when Frigate
  itself serves such callers: its running config reports `auth.enabled: false`
  and its authenticated origin answers a request with no credential. The
  Elsinore app's "no sign-in" servers get the scrub reel, push, Encounters and
  People instead of falling back to Frigate alone. Checked against Frigate and
  cached for `sidecar.auth_cache_ttl_s`, never assumed; a Frigate with sign-in
  on, `proxy.auth_secret` set, or a reverse proxy asking for its own login keeps
  the session requirement. `sidecar.require_frigate_auth: false` is no longer
  needed for such a Frigate. Note that the sidecar is then open to anything
  that can reach its `bind_host`/`bind_port` (guide: "Frigate with sign-in
  turned off").

### Changed

- Guide: new getting-started page "Docker or systemd?" and a "Set up push" page covering the MQTT broker settings and Frigate sign-in.
- Installer: re-running `install.sh` on a bare-metal host that still has a pre-rename `frigate-sidecar` install now stops with migration steps instead of creating a second user and unit beside it; nothing is moved or deleted (`ALLOW_LEGACY_COEXIST=1` overrides).
- **Frigate 0.18 behaviour decisions.** A motion bucket Frigate leaves out is now
  counted as zero motion, so coarse `/v1/motion` and `/v1/reel` traces read the
  same on 0.17 and 0.18 (0.17 output can shift slightly at window edges).
  Zones with `enabled: false` are ignored everywhere: zone hits, push routing,
  the zone map, encounter adjacency and the zone lists the app and settings page
  show; stored per-zone settings are kept for when a zone is re-enabled. A
  fractional `/v1/motion` `scale` is rounded to a whole number (minimum 1)
  before calling Frigate instead of surfacing as motion unavailable.
- Docs: Elsinore works with Frigate alone and Marcellus is optional; Marcellus is
  not published to PyPI (`install.sh` now installs from the repository only);
  the old `frigate-sidecar` image is frozen at 0.3; LAN addresses in tracked
  files replaced with documentation placeholders.
- Push: new default `push.transport: auto` uses the relay once a `relay_key` is set or a device supplies a relay credential (checked per send, no restart), and sends nothing until then; explicit `relay` / `mock` are unchanged. The example config no longer ships a placeholder relay URL.
- Docker: releases also publish `X.Y-full` / `vX.Y.Z-full` / `latest-full` images (amd64) with the `annotation` and `enrich` extras for face recognition.
- Guide: relay credentials, optional `relay_key`, and the `auto` transport.
- Push: the situations wire is retired on the server (#172). Registration no longer reads or stores a `situations` list (older app builds may still send one; it is ignored), and `/v1/push/test/{id}` answers 404. The `push_devices.situations` column stays, unused.

### Fixed

- **A default Frigate could not be reached at all.** Frigate serves its
  signed-in port (8971) over HTTPS with a self-signed certificate by default.
  The sidecar checks certificates and had no way to trust that one, so with a
  stock Frigate every login check failed (everything answered 401), proxied
  calls answered 502 with `CERTIFICATE_VERIFY_FAILED`, and nothing said why;
  only turning TLS off in Frigate worked. The new `frigate.verify_tls` setting
  (below) fixes it, and the cause is now named: one WARNING log line (repeated
  at most hourly while it lasts), `checks.frigate_diagnosis` on `/healthz`
  (`tls_untrusted`), and the login page. The mirror-image mistake, `http://`
  pointed at that HTTPS port (Frigate answers 400), is diagnosed as
  `https_required`. The watchdog no longer counts a certificate failure as a
  hung Frigate.
- **WebSocket proxy no longer logs a traceback when a client closes a live stream.** A client leaving while upstream frames were still arriving left an unretrieved task exception (`Unexpected ASGI message 'websocket.send'` or `ConnectionClosedOK`). Either side closing now ends the relay quietly, cancels the other pump and closes the upstream socket; a genuine error logs one warning line.
- **`database is locked` in scrub generation and the push sweep.** One lock
  failure in a generation cycle no longer fails every later camera: Python left
  the failed write's transaction open, so each later write on the cycle's
  connection failed at once on a stale snapshot. The connection is now rolled
  back after a failure. Sidecar connections use `synchronous = NORMAL` (WAL
  stays), so a commit no longer holds the write lock through an fsync; the
  generation cycle waits up to 10 s for a lock instead of 3 s; the hourly
  superseded-sheet sweep deletes its rows in one short transaction and removes
  files afterwards. A busy lock in scrub generation, the push activity sweep,
  the MQTT consumer or external-source state now logs one warning line instead
  of a traceback.
- **One camera with thousands of aged-tier holes no longer stops scrub
  decimation for every camera after it.** Pass 3 built that camera's span list
  by comparing every hole with every finer-tier bucket (millions of pairs, longer
  than the whole pass), logged `tried=0`, did not count the turn and so started
  the next cycle with the same camera; no later camera got its 5 s tier
  decimated or its stale 1 s buckets retired. The span list is now built in one
  sweep, each camera's turn gets a share of the pass instead of all of it, every
  turn counts and always decimates at least one source sheet, and time the
  other cameras leave goes to the ones that ran out. Backfill's subtraction of
  finer-tier coverage got the same sweep. The cycle log line now ends with
  `pass3 cursor a->b turns=n/N second_round=k out_of_time=<camera>(turns tried
  spans)`, and each aged-tier line reports `setup_s` and `turn_s`. What gets
  generated or retired is unchanged.

## [0.4.0] - 2026-11-15

About 330 commits since 0.3.0. Written for operators upgrading from 0.3.0.

### Upgrade notes

- **Renamed.** The project, package, CLI and defaults are now
  `marcellus`. The Docker image is `ghcr.io/helicopterrun/marcellus` (0.3.x was
  published as `ghcr.io/helicopterrun/frigate-sidecar`), and the compose service
  and container are `marcellus`. `fsc` still works. See "Upgrading from
  frigate-sidecar" in `docs/deployment.md`.
- **Env vars** are now prefixed `MARCELLUS_`; old `FRIGATE_SIDECAR_*` still
  load with a one-time deprecation warning. The config file is looked up at
  `/etc/marcellus/sidecar.yml` first, then the old path.
- **Bare-metal installs:** re-running `install.sh` creates the new
  `marcellus` user, paths and unit beside the old ones; it does not migrate
  them. Move data by hand or keep the old unit running.
- **Database file** is now `marcellus.db`; `fsc restore` accepts either
  name. Schema changes are additive and applied automatically at start-up
  (new tables for encounters, people, decisions, external sources, review inbox);
  take an `fsc backup` first anyway.
- **systemd unit** now runs as a non-root hardened service. Check that the
  service user can read Frigate's config and DB and write the data directory.
- **Docker:** `install.sh` and `docker-compose.yml` now pin `:0.4`. Dependencies
  have major-version caps. Python 3.10+ still required.
- **Elsinore app:** the app is paired with this release. Attention ladder v3
  (four levels, four places) replaces the older outcome tables; older
  sidecars are still served by legacy payloads, but 0.4 is expected by current
  app builds. Run the app's contract-fixture sync after wire changes.
- **Frigate:** developed against Frigate 0.17 and tested against 0.17.2 and 0.18.2 (see
  `docs/frigate-compatibility.md`). Optional features
  need extra config sections (see Added): `unifi_protect`, `external_sources`,
  `wildlife`, `recording_watch`, `encounters`. All are off or inert unless
  configured; unknown old YAML keys are ignored.
- **Relay credentials:** devices now authenticate to the push relay with a
  per-install credential (`push_devices.relay_credential`, additive column;
  `capabilities.push.relay_credentials`). `relay_key` is now optional. A device
  with neither a credential nor a key is skipped with a diagnostic instead of
  being sent unauthenticated, so check the decisions feed after upgrading.
- **Push privacy change:** person names are no longer sent in anything pushed
  to devices (#140). Re-check any custom copy.
- Optional hardware decode: `scrub` and `wildlife` have VAAPI options
  (off by default).

### Added

- Encounters: cross-camera grouping of review segments, feed API with paging
  and severity filter, human split/move/merge/undo, learned camera transition
  times and `/v1/topology`, observations with direction, suggested
  continuations, a repair command, a wildlife gallery with hover playback
  (#59-#101).
- Encounter-aware push: one notification per encounter (#80).
- `GET /v1/timeline` composing per-camera reels into a synchronized window (#76).
- Attention ladder v3: Ignore, Quiet, Glance, Urgent across four places (#105).
- Alerts: durable decisions feed, push status, delivery receipts, device
  detail, one-tap silence, per-device Connection Doctor health (#54, #55, #58).
- Settings: full policy editor, runtime tuning overrides, effective config (#66).
- People ("Who's There"): permanent face IDs, generated handles, `/v1/people`,
  follows, merge suggestions and dismissals, encounters by person, people on
  encounters, `GET /v1/people/by-events`, encounter titles naming people
  (#137-#160). Blind pair accuracy labelling page at `/enrich/accuracy`.
- Faces: high-res cross-camera capture, best-face crops and stacks, detection
  score floor, backfill button, numpy similarity hints.
- Wildlife finder: MegaDetector and SpeciesNet over segments Frigate tracked
  nothing in; optional VAAPI keyframe decode (#116, #156).
- External event sources (Bernardo first) with vendored contract fixtures
  (#98, #99).
- UniFi Protect: doorbell-ring push, device health poll, `/healthz` check,
  `/v1/protect/status`, LCD reply presets and ring snapshot proxy (#88-#92).
- Review inbox: daily Frigate+-ranked queue with an auto-send outbox (#119).
- Recording watch: warn when a camera stops recording (#147).
- Scrub cache: single-cell sheet endpoint, aged tier by decimation,
  newest-first live edge, optional VAAPI decode, per-pass timing log (#87,
  #113-#123).
- Camera map and calibration tooling (/map), manual event-offset calibrator,
  GET `/v1/events/search`, `/v1/events/{id}/related`, `/v1/push/map/track`.
- Backup/restore CLI, login rate limiter, settings sync CLI.
- `live_activities.summary_row` to opt out of the post-LA summary row (#97).
- Frigate compatibility tests against 0.17.2 and 0.18.2, with a "Tested Frigate
  versions" table (#168).
- "What leaves your network" privacy page in the guide and docs (#166).
- Per-install relay credentials for push (#169).
- Login landing page, new Marcellus look and icon, docs site (Starlight) with
  app screenshots (#161-#165).

### Changed

- Push pipeline rebuilt as a single card pipeline; situations retired.
  Live Activities are device-scoped with pacing, tombstones and escalations.
- Quiet hours use the device time zone, not the host clock (#148).
- Camera list comes from Frigate's config, not its zones (#157).
- Encounter reconcile and wildlife/face writes hold the DB lock briefly
  (#135, #136, #155).
- Frigate proxy hardened against pool exhaustion and leaks; `/vod` has its
  own pool (#51, #53, #106, #108).
- `/healthz` reflects background-task liveness and probes Frigate.
- Wire timestamps are ISO8601 Z (#56); unified error envelope and typed wire
  models with golden fixtures (#48).
- Web UI consolidated into one theme with mobile tab bar and shared assets.

### Fixed

- Live Activity identity, payload casing and duplication bugs; silent card
  pushes; resolve rows left for devices that never got the card (#145).
- Concurrent-INSERT race in encounter upsert (#84).
- Proxy no longer logs client disconnects mid-handshake as errors (#142).
- Scrub backfill starvation, redundant re-decodes, corrupt-sheet repair,
  ghost cameras for renamed ones.
- External-source one-shot notices no longer read as standing alerts (#149).
- Retry of the WAL switch on first open; deploy health URL (#100).

- Frigate 0.18: `frigate/available` "stopped" state, and list-form and
  disabled zones, are now handled (#168).
- Dead push-to-start tokens are cleared (#169).

### Removed

- The old faces B1 curation stage, v1 push residue, retired situations
  pipeline, family booleans and `alert_all_changes`, legacy redirects.

## [0.3.0] - 2026-08-07

Situations model and Live Activities (phases 1 and 2), snooze RPC deprecation.

## [0.2.0] - 2026-08-05

Distribution tooling: GHCR release workflow, `fsc init`, install script.
