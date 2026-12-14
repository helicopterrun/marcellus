"""SQLite helpers for marcellus.

Two databases are involved:
    1. Frigate's own DB (`frigate.db`) — opened read-only, always.
    2. The sidecar DB (e.g. `marcellus.db`) — read/write, we own its
       schema.

The pattern is to open Frigate's DB read-only and ATTACH the sidecar so we
can JOIN across them in a single query.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

SIDECAR_SCHEMA = """
CREATE TABLE IF NOT EXISTS triage_labels (
    event_id   TEXT PRIMARY KEY,
    label      TEXT NOT NULL CHECK(label IN ('fp','tp','skip')),
    note       TEXT,
    labeled_at TEXT NOT NULL,
    session    TEXT,
    -- Set when the verdict was "wrong label": label stays 'fp' (it IS a
    -- false positive for the detected label, and Frigate+ takes it as one),
    -- and this names what it really was, if the reviewer said.
    correct_label TEXT,
    -- Where the verdict came from: 'inbox' for /inbox, NULL for /triage.
    source     TEXT
);
CREATE INDEX IF NOT EXISTS idx_triage_label ON triage_labels(label);

-- Frigate+ uploads waiting out their undo window, in flight, or done
-- (config `triage`). kind: tp (POST /api/events/{id}/plus with the box) |
-- fp (PUT /api/events/{id}/false_positive) | frame (POST
-- /api/{camera}/plus/{frame_ts}, a wildlife hit, `box_id` its row).
-- status: queued -> sent | error, or cancelled by an undo. `not_before` is
-- both the undo deadline and the retry backoff.
CREATE TABLE IF NOT EXISTS plus_outbox (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    event_id    TEXT,
    box_id      INTEGER,
    camera      TEXT NOT NULL,
    label       TEXT NOT NULL DEFAULT '',
    item_ts     REAL,
    status      TEXT NOT NULL DEFAULT 'queued',
    not_before  REAL NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    plus_id     TEXT,
    detail      TEXT,
    created_at  REAL NOT NULL,
    sent_at     REAL
);
CREATE INDEX IF NOT EXISTS idx_plus_outbox_due   ON plus_outbox(status, not_before);
CREATE INDEX IF NOT EXISTS idx_plus_outbox_event ON plus_outbox(event_id);
CREATE INDEX IF NOT EXISTS idx_plus_outbox_box   ON plus_outbox(box_id);

-- POST /v1/push/feedback verdicts (the app's "Not this"). Used to be
-- log-only; kept now so /inbox can ask whether the detection was wrong.
CREATE TABLE IF NOT EXISTS push_feedback (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    card_key    TEXT NOT NULL,
    event_id    TEXT NOT NULL DEFAULT '',
    verdict     TEXT NOT NULL,
    received_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_push_feedback_ts ON push_feedback(received_at);

-- Toybox: arcade-style high scores for the in-house games (50-states quiz, etc).
-- Not Frigate-related; it's a for-fun page. `game` namespaces the leaderboard so
-- a future game can share the table.
CREATE TABLE IF NOT EXISTS toybox_scores (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    game      TEXT NOT NULL,
    name      TEXT NOT NULL,
    score     INTEGER NOT NULL,
    played_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_toybox_board ON toybox_scores(game, score DESC);

-- Seed one example high score so a fresh board isn't empty (classic arcade vibe).
-- Guarded so it only appears while the board has no real entries yet.
INSERT INTO toybox_scores (game, name, score, played_at)
SELECT 'states50', 'BOB1', 30, '2026-06-05T00:00:00'
WHERE NOT EXISTS (SELECT 1 FROM toybox_scores WHERE game = 'states50');

-- Per-camera event-clock overrides: milliseconds to add to detect-stream
-- event times to land them on the record clock. Frigate's own knob for this
-- is cameras.<cam>.detect.annotation_offset in config.yml, which WINS over
-- these rows when set -- this table exists so the Settings page can apply a
-- measured offset without editing Frigate's config.
CREATE TABLE IF NOT EXISTS event_clock_offsets (
    camera     TEXT PRIMARY KEY,
    offset_ms  INTEGER NOT NULL,
    updated_at REAL NOT NULL
);

-- Scrub-cache: uniform-cadence sprite sheets (docs/scrub-cache-and-proxy-spec.md).
-- `interval_s` is a hard contract -- every frame in [start_ts, end_ts) exists
-- within interval_s/2 of start_ts + n*interval_s, or the bucket is split.
CREATE TABLE IF NOT EXISTS scrub_buckets (
    camera            TEXT NOT NULL,
    start_ts          REAL NOT NULL,        -- inclusive
    end_ts            REAL NOT NULL,        -- exclusive; grows as the live bucket fills
    interval_s        REAL NOT NULL,        -- the hard-contract cadence
    width             INTEGER NOT NULL,
    height            INTEGER NOT NULL,
    generated_through REAL NOT NULL,        -- newest moment with a frame behind it
    complete          INTEGER NOT NULL DEFAULT 0,  -- 1 once end_ts is final & immutable
    PRIMARY KEY (camera, start_ts, interval_s)
);
CREATE INDEX IF NOT EXISTS idx_scrub_bucket_cam ON scrub_buckets(camera, start_ts);

-- One row per sprite-sheet image. `count` is filled cells (< cols*rows while
-- still filling); it's part of the sheet's URL/filename so the object is
-- immutable at every version (docs spec §4.3 -- a growing count must never
-- reuse a URL).
CREATE TABLE IF NOT EXISTS scrub_sheets (
    camera     TEXT NOT NULL,
    start_ts   REAL NOT NULL,               -- sheet's first cell wall-clock time
    interval_s REAL NOT NULL,
    cols       INTEGER NOT NULL,
    rows       INTEGER NOT NULL,
    cell_w     INTEGER NOT NULL,
    cell_h     INTEGER NOT NULL,
    count      INTEGER NOT NULL,            -- filled cells
    path       TEXT NOT NULL,               -- on-disk relative path under scrub.cache_dir
    complete   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (camera, start_ts, interval_s, count)
);
CREATE INDEX IF NOT EXISTS idx_scrub_sheet_cam ON scrub_sheets(camera, start_ts);

-- Change grids (docs/motion-visibility-spec.md §3.3). One row per sheet (not
-- per version): `count` is how many of the sheet's cells have a record in the
-- `.chg` blob at `path`. Records are append-only and never rewritten, so the
-- first N records are what every version of the sheet with count N serves.
CREATE TABLE IF NOT EXISTS change_sheets (
    camera     TEXT NOT NULL,
    start_ts   REAL NOT NULL,
    interval_s REAL NOT NULL,
    count      INTEGER NOT NULL,
    grid_w     INTEGER NOT NULL,
    grid_h     INTEGER NOT NULL,
    path       TEXT NOT NULL,               -- relative to scrub.cache_dir
    updated_at REAL NOT NULL,
    PRIMARY KEY (camera, start_ts, interval_s)
);

-- Motion masks marcellus wrote to Frigate from /tuning/masks (motion spec §7.6).
-- One row per apply; `masks` is the JSON list of mask names it created;
-- `state` is 'active' | 'disabled' | 'removed'. Never deleted: the audit trail.
CREATE TABLE IF NOT EXISTS tuning_actions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts             REAL NOT NULL,
    camera         TEXT NOT NULL,
    kind           TEXT NOT NULL,             -- 'mask'
    masks          TEXT NOT NULL,             -- JSON list of mask names
    payload        TEXT NOT NULL,             -- JSON: name -> coordinates
    preview        TEXT,                      -- JSON: the preview at apply time
    backup_path    TEXT,
    state          TEXT NOT NULL DEFAULT 'active',
    state_ts       REAL,
    followup       TEXT,                      -- JSON, once measured
    applied_by     TEXT
);
CREATE INDEX IF NOT EXISTS idx_tuning_actions_cam ON tuning_actions(camera, ts);

-- Suggested condensed settings per camera (scrub/suggest.py), one row each;
-- payload is JSON (status, chosen level/min_cells, every trial).
CREATE TABLE IF NOT EXISTS noise_suggestions (
    camera         TEXT PRIMARY KEY,
    computed_at    REAL NOT NULL,
    payload        TEXT NOT NULL
);

-- Hourly per-cell change counts, kept past scrub retention for tuning (§7).
-- `counts` is little-endian uint16[levels][grid_h*grid_w]: frames whose cell
-- was at >= that level. `frames` counts STATUS_OK frames only; the other two
-- are frames with no grid. regime: 'day' | 'night'.
CREATE TABLE IF NOT EXISTS change_rollup (
    camera         TEXT NOT NULL,
    hour_ts        REAL NOT NULL,
    interval_s     REAL NOT NULL,
    regime         TEXT NOT NULL,
    grid_w         INTEGER NOT NULL,
    grid_h         INTEGER NOT NULL,
    levels         INTEGER NOT NULL,
    frames         INTEGER NOT NULL,
    global_frames  INTEGER NOT NULL,
    nobasis_frames INTEGER NOT NULL,
    counts         BLOB NOT NULL,
    PRIMARY KEY (camera, hour_ts, interval_s, regime)
);

-- Push notifications (docs/push-notifications.md). One row per physical
-- device, keyed on the APNs token itself so a re-registering device (app
-- relaunch, entitlement refresh) overwrites its own filter state via an
-- idempotent PUT rather than accumulating duplicate rows that would double
-- -fire alerts. `device_id` is a stable, derived-from-token local handle
-- returned to the client for logging/unregistration -- there is no Elsinore
-- account for it to attach to.
CREATE TABLE IF NOT EXISTS push_devices (
    apns_token   TEXT PRIMARY KEY,
    device_id    TEXT NOT NULL,
    bundle_id    TEXT NOT NULL,
    environment  TEXT NOT NULL CHECK(environment IN ('sandbox','prod')),
    app_version  TEXT NOT NULL DEFAULT '',
    cameras      TEXT NOT NULL DEFAULT '[]',   -- JSON list; [] = all cameras
    labels       TEXT NOT NULL DEFAULT '[]',   -- JSON list; [] = all labels
    min_severity TEXT NOT NULL DEFAULT 'alert' CHECK(min_severity IN ('alert','detection')),
    registered_at TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    -- v2 registration shape (notification-experience plan §8).
    schema_version INTEGER NOT NULL DEFAULT 1,
    timezone     TEXT NOT NULL DEFAULT '',
    location     TEXT,                        -- JSON {"lat":…,"lon":…}; NULL = not shared
    situations   TEXT NOT NULL DEFAULT '[]',  -- DEAD: retired, unread; no DROP COLUMN
    -- Accepted and persisted, deliberately unread this phase (Phase 2/4).
    live_activity_token TEXT NOT NULL DEFAULT '',
    morning_digest TEXT,                      -- JSON
    llm          TEXT,                        -- JSON
    -- Phase 2: one per app install, rotates on reinstall. Creates Live
    -- Activities. Absent means "this device isn't ready for Live Activities"
    -- and its Present-tier situations fall back to alert pushes.
    push_to_start_token TEXT NOT NULL DEFAULT '',
    la_capable INTEGER NOT NULL DEFAULT 1,
    -- Phase A: opts this device into the fast (3s) Live Activity update
    -- cadence instead of the default slow (15s) one.
    frequent_pushes_enabled INTEGER NOT NULL DEFAULT 0,
    -- UniFi Protect doorbell ring -> push (push/doorbell.py). On by
    -- default: a ring is a person at the door, and a device that never
    -- opted in still expects to hear about that unless it explicitly
    -- turns it off.
    doorbell_rings INTEGER NOT NULL DEFAULT 1,
    -- M-2: this device's 3 doorbell-LCD quick-reply slot ids (JSON list of
    -- exactly 3 strings), or NULL to use `unifi_protect.lcd_presets`'
    -- default order. Ids are resolved lazily at send/read time, not
    -- validated against current presets/images here -- a slot can reference
    -- a preset that's since been removed and just gets dropped then.
    doorbell_slots TEXT,
    relay_credential TEXT NOT NULL DEFAULT ''
);

-- Opaque, sidecar-minted, short-lived handles standing in for
-- {camera, event_id} in the APNs payload -- the NSE and app redeem the
-- handle, never see a raw Frigate event id (which embeds a wall-clock
-- timestamp) over the wire. Expired rows are pruned lazily on redeem.
--
-- `thumbnail` is the pre-warmed JPEG the NSE fetches by handle (plan §4
-- lever 1): filled at match time so the extension's fetch hits a warm cache
-- instead of racing Frigate inside its ~30s budget. NULL means "the fetch
-- failed or hasn't landed yet" -- never a reason to withhold the push.
CREATE TABLE IF NOT EXISTS push_handles (
    handle       TEXT PRIMARY KEY,
    camera       TEXT NOT NULL,
    event_id     TEXT NOT NULL,
    review_id    TEXT NOT NULL,
    created_at   REAL NOT NULL,
    expires_at   REAL NOT NULL,
    situation_id TEXT NOT NULL DEFAULT '',
    track_id     TEXT NOT NULL DEFAULT '',
    thumbnail    BLOB
);
CREATE INDEX IF NOT EXISTS idx_push_handle_expiry ON push_handles(expires_at);

-- Snooze / mute state (plan §6). Sidecar-side on purpose: it must survive an
-- app kill, and the interactive widget's "Snooze all 15m" has to reach the
-- source of truth without the app running. Per-device, never shared across a
-- user's phone+iPad -- snoozing on one must not quiet the other.
-- `scope` is 'situation:<id>' | 'camera:<name>' | 'global'.
CREATE TABLE IF NOT EXISTS push_snoozes (
    apns_token  TEXT NOT NULL,
    scope       TEXT NOT NULL,
    until_epoch REAL NOT NULL,
    created_at  REAL NOT NULL,
    PRIMARY KEY (apns_token, scope)
);

-- One row per situation push actually sent, for the rolling rate-limit window
-- (plan §6: max N per situation per device per hour). In the DB rather than
-- in memory so a sidecar restart can't reset a runaway camera's ceiling --
-- the whole point of the limit is the case where something is misbehaving,
-- which is also the case where the process is most likely to be bounced.
CREATE TABLE IF NOT EXISTS push_sends (
    apns_token   TEXT NOT NULL,
    situation_id TEXT NOT NULL,
    sent_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_push_sends_window
    ON push_sends(apns_token, situation_id, sent_at);

-- Matches dropped while over the ceiling, counted so the next push that gets
-- through can carry the " · +X more" suffix (plan §6) rather than silently
-- pretending nothing happened during the quiet window.
CREATE TABLE IF NOT EXISTS push_suppressed (
    apns_token   TEXT NOT NULL,
    situation_id TEXT NOT NULL,
    count        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (apns_token, situation_id)
);

-- One row per Live Activity the sidecar has asked iOS to create (Phase 2).
-- `token` is the *per-activity* push token, which the app uploads via
-- POST /v1/push/activity/token once iOS has created the activity and handed
-- it over -- so a row exists in two states: started-but-tokenless (updates
-- can't be sent yet) and tokened (updates and the end push can).
--
-- Keyed on activity_id because that is what the app knows; looked up by
-- (apns_token, situation_id, track_id) because that is what the MQTT stream
-- knows. `ended_at` is set when the end push goes out and the row is reaped
-- a margin after the dismissal window.
CREATE TABLE IF NOT EXISTS push_activities (
    activity_id  TEXT PRIMARY KEY,
    apns_token   TEXT NOT NULL,
    situation_id TEXT NOT NULL,
    track_id     TEXT NOT NULL,
    camera       TEXT NOT NULL DEFAULT '',
    token        TEXT NOT NULL DEFAULT '',   -- per-activity push token; '' until uploaded
    collapse_id  TEXT NOT NULL DEFAULT '',
    handle       TEXT NOT NULL DEFAULT '',
    stage        TEXT NOT NULL DEFAULT 'arriving',
    thumbnail_revision INTEGER NOT NULL DEFAULT 1,
    -- Last dwell we told the device about. Held on the row so the resolution
    -- sweeper can compose an end push without the MQTT event that is, by
    -- definition, no longer arriving.
    dwell_seconds INTEGER NOT NULL DEFAULT 0,
    -- Early-fire bookkeeping (plan §4 lever 5): an activity started off a
    -- `detection`-severity review that never promotes to `alert` is ended
    -- early, with a shorter tail, rather than lingering as a false positive.
    from_detection INTEGER NOT NULL DEFAULT 0,
    promoted     INTEGER NOT NULL DEFAULT 0,
    created_at   REAL NOT NULL,
    last_push_at REAL NOT NULL DEFAULT 0,     -- for the 3s update coalescing
    last_seen_at REAL NOT NULL DEFAULT 0,     -- last frigate/events observation
    ended_at     REAL
);
CREATE INDEX IF NOT EXISTS idx_push_activity_lookup
    ON push_activities(apns_token, situation_id, track_id);
CREATE INDEX IF NOT EXISTS idx_push_activity_live
    ON push_activities(ended_at, last_seen_at);

-- Live Activity pushes sent, for the separate (higher) LA budget: iOS meters
-- LA updates per hour, so these must not share the alert tier's 10/hour
-- ceiling in either direction.
CREATE TABLE IF NOT EXISTS push_activity_sends (
    activity_id TEXT NOT NULL,
    sent_at     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_push_activity_sends
    ON push_activity_sends(activity_id, sent_at);

-- One row per card (Elsinore Phase 2: delivery pipeline,
-- docs/push-notifications.md "Attention ladder: delivery pipeline"). A card
-- is the unit of user-facing state for one ongoing subject -- five
-- detections of the same tracked object mutate one row, they do not create
-- five. `card_key` is also the APNs collapse id, so a device's Notification
-- Center is keyed the same way this table is.
--
-- `sound_count` and `resound_count` are the entire anti-spam policy's state:
-- the former caps ordinary sound at two per card (create + first escalate,
-- `cards.SOUND_BUDGET`), the latter caps the urgent-only re-sound at one.
-- `handled`/`handled_at` are a hook for multi-device dismissal sync, which
-- does not exist yet -- today only the sidecar's own re-sound timer sets
-- them.
CREATE TABLE IF NOT EXISTS push_cards (
    card_key      TEXT PRIMARY KEY,
    level         TEXT NOT NULL,
    subject_kind  TEXT NOT NULL DEFAULT '',
    place_class   TEXT NOT NULL DEFAULT '',
    camera        TEXT NOT NULL DEFAULT '',
    zone_name     TEXT NOT NULL DEFAULT '',
    -- Every zone the triggering review listed (comma-separated), not just
    -- the first: cross-camera dedup matches on set intersection, because
    -- overlapping cameras list the same walk under different first-zones.
    zones_csv     TEXT NOT NULL DEFAULT '',
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    -- When the *current* level became true (resets on create/escalate/
    -- deescalate, held across enrich/resolve). Feeds the payload's
    -- `state_since_ts` -- elapsed time is how long the state has been true,
    -- not since the first detector event.
    state_since_at REAL NOT NULL,
    sound_count   INTEGER NOT NULL DEFAULT 0,
    handled       INTEGER NOT NULL DEFAULT 0,
    handled_at    REAL,
    last_sound_at REAL,
    resound_count INTEGER NOT NULL DEFAULT 0,
    resolved      INTEGER NOT NULL DEFAULT 0,
    closed        INTEGER NOT NULL DEFAULT 0,
    peak_level    TEXT NOT NULL DEFAULT 'log',
    -- True once a zone override has fired for this story at any point
    -- (delivery_wire.py's `_zone_override_hit`), sticky for the card's
    -- lifetime. Read back at resolve time (delivery.py's
    -- `send_card_mutation`) to decide whether the final resolve push is
    -- worth keeping around (`ephemeral: false`) vs. safe to mark ephemeral.
    zone_override_hit INTEGER NOT NULL DEFAULT 0,
    -- Raw Frigate label (e.g. "person"/"car") and the LA family this card's
    -- last mutation classified into (empty = none). Device-scoped Live
    -- Activities (Elsinore Phase 4 aggregation) need both to re-derive
    -- eligibility/curated-family membership for *other* open cards it isn't
    -- currently mutating, without re-running the full ladder/opening-picks
    -- logic against stale context.
    label         TEXT NOT NULL DEFAULT '',
    family        TEXT NOT NULL DEFAULT '',
    -- Sticky media handle (delivery_wire.py's `_media_for`) for this card's
    -- most recently minted thumbnail. Only CREATE/ENRICH mutations mint a
    -- fresh handle; ESCALATE/RESOLVE mint none, so the content-state builder
    -- falls back to this persisted value instead of losing the thumbnail
    -- mid-story. '' means "no media ever minted" -- treated as absent.
    media_handle  TEXT NOT NULL DEFAULT '',
    -- Encounter-aware push (docs/encounters.md "Encounter-aware push"): the
    -- encounter this card's story belongs to, stamped on every mutation once
    -- the synchronous link (`EncounterService.link_now`) has resolved one.
    -- Drives the APNs `thread-id` (notification-center grouping) and, with
    -- `push.encounter_merge` on, cross-camera routing onto one card.
    encounter_id  TEXT NOT NULL DEFAULT '',
    -- Ordered, distinct cameras this card's story has been seen on, in
    -- first-seen order, as a JSON list. Two or more entries turn the push
    -- body into the crossing path ("Alley Wide -> Stairway Wide").
    cameras_path_json TEXT NOT NULL DEFAULT '[]',
    -- Ladder v3 §5.2, sticky for the story's lifetime: a Quiet (`silent`) or
    -- Urgent card push was delivered for it (`kept_row`), or a Glance card
    -- reached a device without Live Activities as its silent fallback
    -- (`fallback_row`). Either left a Notification Center row the owner
    -- keeps until opened/cleared, so the resolve must not be ephemeral
    -- (for `fallback_row`: on those devices only).
    kept_row      INTEGER NOT NULL DEFAULT 0,
    fallback_row  INTEGER NOT NULL DEFAULT 0,
    -- Visit rows: zones crossed in order (JSON list), the camera/zone/place
    -- of the evaluation that last set or raised the level, and the zone that
    -- first made the story Urgent.
    zones_path_json TEXT NOT NULL DEFAULT '[]',
    level_camera  TEXT NOT NULL DEFAULT '',
    level_zone    TEXT NOT NULL DEFAULT '',
    level_place   TEXT NOT NULL DEFAULT '',
    urgent_zone   TEXT NOT NULL DEFAULT '',
    -- Notification wording: the subject as the live title last named it
    -- ("Amazon", "Person and dog"), so the resolve can say the same.
    copy_who      TEXT NOT NULL DEFAULT '',
    -- Vehicle labels ("car") seen moving during this visit: they stay in the
    -- subject ("Person and car") after the vehicle has gone. A vehicle parked
    -- for the whole visit is never added (`delivery_wire._visit_labels`).
    copy_vehicles TEXT NOT NULL DEFAULT '',
    -- Text already delivered on this row: {steady text key: highest level
    -- index it was delivered at}. A mutation that would say the same thing
    -- again, no louder, is not sent (`delivery_wire._already_said`).
    delivered_text_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_push_cards_open
    ON push_cards(closed, level, last_sound_at);

-- Cross-camera dedup (docs/push-notifications.md "Cross-camera
-- deduplication"). When a fresh (camera, track_id) is matched onto an
-- *existing* card owned by a different camera/track (same subject_kind,
-- same zone_name, within the dedup window), this row remembers that mapping
-- so every subsequent event for this track routes straight to the merged
-- card instead of re-running the dedup query -- and so a still-tracking
-- second camera keeps enriching the same card even after the window that
-- created the alias has long since closed. One row per contributing track;
-- deleted once that track resolves or its target card closes.
CREATE TABLE IF NOT EXISTS push_card_track_aliases (
    camera     TEXT NOT NULL,
    track_id   TEXT NOT NULL,
    card_key   TEXT NOT NULL,
    created_at REAL NOT NULL,
    -- 1 = this track reopened the card after its founding track ended, so
    -- this track's end resolves the card (a plain contributor's does not).
    -- Also in _ADDED_COLUMNS.
    drives     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (camera, track_id)
);

-- High-res cross-camera face capture (config `face_capture`). One row per
-- (trigger event, sample offset): a person event on a *trigger* camera makes
-- us pull the *capture* camera's full main-stream frame out of Frigate's
-- recordings at that moment and park it for human review.
--
-- Keyed on its own autoincrement id, NOT on a filename: every file this feature
-- serves is addressed by row id, so no client-supplied string ever reaches the
-- filesystem -- the traversal class is removed rather than guarded.
--
-- UNIQUE(trigger_event_id, offset_ms) is what makes the capture job idempotent:
-- a re-run over an overlapping lookback window is a no-op, not a duplicate grab.
--
-- `status` distinguishes a transport failure (`error`, retried up to
-- face_capture.max_attempts) from a clean 404 (`no_recording`, terminal -- no
-- amount of waiting makes a recording appear where the camera was down). That
-- distinction is load-bearing: the snapshot endpoint 404s until the segment
-- covering the timestamp is COMMITTED, and segments commit at their end, so a
-- capture attempted too early 404s for a reason that WILL resolve. The job only
-- asks once face_capture.capture_delay_s has elapsed, which is what makes a 404
-- at that point genuinely terminal.
--
-- `no_face` is terminal too: the face gate (face_capture.face_gate) found no
-- face in the frame, so no file was kept and the row only stops a refetch.
--
-- NOTE for future edits: these columns arrive via CREATE TABLE IF NOT EXISTS,
-- which is enough for a brand-new table. Any column ADDED later must go in BOTH
-- this literal and `_ADDED_COLUMNS` below, or it is a production bug on every
-- existing deployment -- that has already happened twice here.
CREATE TABLE IF NOT EXISTS face_captures (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_event_id  TEXT NOT NULL,
    trigger_camera    TEXT NOT NULL,
    trigger_label     TEXT NOT NULL,
    trigger_start_ts  REAL NOT NULL,
    trigger_score     REAL,
    visit_key         TEXT NOT NULL,
    capture_camera    TEXT NOT NULL,
    offset_ms         INTEGER NOT NULL,
    frame_ts          REAL NOT NULL,
    status            TEXT NOT NULL,
    attempts          INTEGER NOT NULL DEFAULT 0,
    http_status       INTEGER,
    detail            TEXT,
    full_path         TEXT,
    thumb_path        TEXT,
    width             INTEGER,
    height            INTEGER,
    bytes             INTEGER,
    crop_event_id     TEXT,
    crop_box          TEXT,
    face_box          TEXT,
    face_score        REAL,
    review            TEXT NOT NULL DEFAULT 'pending',
    reviewed_at       TEXT,
    created_at        TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_face_capture_sample
    ON face_captures(trigger_event_id, offset_ms);
CREATE INDEX IF NOT EXISTS idx_face_capture_review
    ON face_captures(review, trigger_start_ts);
CREATE INDEX IF NOT EXISTS idx_face_capture_visit ON face_captures(visit_key);
CREATE INDEX IF NOT EXISTS idx_face_capture_age   ON face_captures(trigger_start_ts);

-- Face enrichment (config `face_enrich`). One identity cluster per row:
-- `centroid` is the running mean of member embeddings (512 little-endian f32,
-- L2-normalized — faces/enrich.py pack_embedding). `name IS NOT NULL` makes it
-- a KNOWN person: matches write the event's sub_label back to Frigate. Unnamed
-- clusters accumulate recurring strangers and are reaped after
-- face_enrich.cluster_ttl_days without a sighting; named clusters never expire.
CREATE TABLE IF NOT EXISTS face_clusters (
    cluster_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT,
    centroid          BLOB NOT NULL,
    observation_count INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL,
    last_seen_at      REAL NOT NULL,
    -- People API (/v1/people): when a person chose to follow this identity
    -- (NULL = not followed; followed ones skip the cluster_ttl_days reap) and
    -- their free-text note. Also in _ADDED_COLUMNS.
    followed_at       REAL,
    note              TEXT,
    -- "Not a person" (faces/not_face.py): when someone marked this cluster as
    -- junk the detector took for a face (wheels, gravel). NULL = a person.
    -- Marked clusters are hidden everywhere, never matched or reaped, and
    -- their sightings' embeddings are the reject examples. Also in _ADDED_COLUMNS.
    not_face_at       REAL
);
CREATE INDEX IF NOT EXISTS idx_face_cluster_seen ON face_clusters(last_seen_at);

-- Merge redirects: a cluster merged away keeps resolving to its survivor, so a
-- client holding the old id lands on the right person. Chains stay one hop
-- long (a merge repoints existing redirects at the new survivor). IDs are
-- AUTOINCREMENT and never reused, so an old_id can never alias a new cluster.
CREATE TABLE IF NOT EXISTS face_cluster_redirects (
    old_id    INTEGER PRIMARY KEY,
    new_id    INTEGER NOT NULL,
    merged_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_face_redirect_new ON face_cluster_redirects(new_id);
-- A deleted cluster takes the redirects pointing at it with it, whichever code
-- path deleted it (web delete, remove, reap, regate, ...), so a deleted
-- person's old ids 404 instead of dangling. A merge repoints redirects BEFORE
-- deleting its source row, so this never eats the redirect it just wrote.
CREATE TRIGGER IF NOT EXISTS trg_face_cluster_redirect_cleanup
AFTER DELETE ON face_clusters
BEGIN
    DELETE FROM face_cluster_redirects WHERE new_id = OLD.cluster_id;
END;

-- Merge dismissals: a person said these two identities are NOT the same, so
-- merge suggestions never offer the pair again. Stored low id first. A merge
-- repoints rows naming its source at the survivor BEFORE deleting the source
-- (the identity stays ruled out against whoever it was ruled out from); the
-- trigger drops rows naming a deleted cluster, whichever code path deleted it.
CREATE TABLE IF NOT EXISTS face_merge_dismissals (
    id_low       INTEGER NOT NULL,
    id_high      INTEGER NOT NULL,
    dismissed_at REAL NOT NULL,
    PRIMARY KEY (id_low, id_high)
);
CREATE INDEX IF NOT EXISTS idx_face_dismissal_high ON face_merge_dismissals(id_high);
CREATE TRIGGER IF NOT EXISTS trg_face_merge_dismissal_cleanup
AFTER DELETE ON face_clusters
BEGIN
    DELETE FROM face_merge_dismissals
     WHERE id_low = OLD.cluster_id OR id_high = OLD.cluster_id;
END;

-- Blind face-pair labelling (faces/accuracy.py): pairs of EVENTS a person marks
-- same / different without seeing what the model thinks. kind: split ("is this
-- ID a duplicate of another?") | join ("is this sighting really this ID?").
-- cluster_a/b and distance are as drawn; rows are about event pairs and are
-- never rewritten by merges (results resolve clusters via the redirects).
-- label: NULL (pending) | same | different | unsure | gone (a crop vanished).
CREATE TABLE IF NOT EXISTS face_pair_labels (
    pair_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,
    event_a    TEXT NOT NULL,
    event_b    TEXT NOT NULL,
    cluster_a  INTEGER NOT NULL,
    cluster_b  INTEGER NOT NULL,
    distance   REAL NOT NULL,
    same_visit INTEGER NOT NULL,
    drawn_at   REAL NOT NULL,
    label      TEXT,
    labeled_at REAL,
    -- Epoch seconds of the "only sightings since" cutoff the draw used; NULL =
    -- all history. Also in _ADDED_COLUMNS.
    drawn_since REAL
);

-- One row per Frigate person event the enrichment worker has settled or is
-- retrying — this table IS the queue state: enrich.find_candidates LEFT JOINs
-- it against Frigate's event table over a lookback window (crosscam's
-- find_candidates pattern), so an absent row means "pending", `status='error'`
-- retries up to face_enrich.max_attempts, and anything else is terminal.
-- `embedding` keeps the event's aggregated embedding so naming or merging a
-- cluster can rebuild an exact centroid instead of trusting the running mean.
-- Statuses: enriched | no_faces | no_frames | error.
CREATE TABLE IF NOT EXISTS face_enrichments (
    event_id          TEXT PRIMARY KEY,
    camera            TEXT NOT NULL,
    event_start_ts    REAL NOT NULL,
    cluster_id        INTEGER,
    distance          REAL,
    faces_found       INTEGER NOT NULL DEFAULT 0,
    faces_used        INTEGER NOT NULL DEFAULT 0,
    best_quality      REAL,
    embedding         BLOB,
    sub_label_written TEXT,
    status            TEXT NOT NULL,
    attempts          INTEGER NOT NULL DEFAULT 0,
    detail            TEXT,
    processed_at      TEXT NOT NULL,
    -- Soft-exclude (Wave 6B-2): a sighting a person marked "not this identity"
    -- without hard-detaching it (POST .../remove still does that). NULL =
    -- included. Excluded rows must not feed centroids, sub_label decisions,
    -- or cluster/stats aggregates unless explicitly asked for.
    excluded_at       TEXT,
    -- Best face (status 'enriched' only): the recording instant and
    -- normalized [x1, y1, x2, y2] box of the highest-quality face, and its
    -- saved crop relative to face_enrich.crops_dir. NULL path = no crop
    -- (render failed, or reaped with its cluster).
    best_frame_ts     REAL,
    best_bbox         TEXT,
    best_crop_path    TEXT,
    -- Face-stack backfill queue (faces/enrich.py): NULL | queued | done |
    -- no_frames | no_faces | error. Only events enriched before face_crops
    -- existed ever get a value.
    stack_status      TEXT,
    -- Data only (no behaviour reads it): for a no_faces event whose faces
    -- passed the detection/area gates but all fell under min_quality, the best
    -- quality seen. NULL otherwise. Also in _ADDED_COLUMNS.
    rejected_best_quality REAL
);
CREATE INDEX IF NOT EXISTS idx_face_enrich_cluster ON face_enrichments(cluster_id);

-- Per-event face stack (faces/enrich.py): the top face_enrich.crop_keep faces,
-- rank 0 = best, including faces under min_quality so the scorer's choices
-- can be judged. `used` = the face fed the event's embedding. crop_path is
-- relative to face_enrich.crops_dir; NULL = that crop failed to render.
CREATE TABLE IF NOT EXISTS face_crops (
    event_id   TEXT NOT NULL,
    rank       INTEGER NOT NULL,
    quality    REAL NOT NULL,
    frame_ts   REAL NOT NULL,
    bbox       TEXT NOT NULL,
    used       INTEGER NOT NULL,
    crop_path  TEXT,
    -- SCRFD detection confidence. NULL for crops saved before it was kept.
    det_score  REAL,
    PRIMARY KEY (event_id, rank)
);
CREATE INDEX IF NOT EXISTS idx_face_enrich_age     ON face_enrichments(event_start_ts);

-- Wildlife finder (config `wildlife`). One row per Frigate recording segment
-- the finder has settled or is retrying -- this table IS the queue state, as
-- face_enrichments is for enrichment: wildlife.find_segments LEFT JOINs it
-- against Frigate's `recordings` over a lookback window, so an absent row means
-- "pending", `status='error'` retries up to wildlife.max_attempts, and
-- anything else is terminal. Statuses: scanned | no_file | error.
CREATE TABLE IF NOT EXISTS wildlife_segments (
    camera      TEXT NOT NULL,
    start_ts    REAL NOT NULL,
    status      TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    frames      INTEGER NOT NULL DEFAULT 0,
    boxes       INTEGER NOT NULL DEFAULT 0,
    classified  INTEGER NOT NULL DEFAULT 0,
    animals     INTEGER NOT NULL DEFAULT 0,
    elapsed_ms  INTEGER,
    detail      TEXT,
    scanned_at  TEXT NOT NULL,
    PRIMARY KEY (camera, start_ts)
);
CREATE INDEX IF NOT EXISTS idx_wildlife_seg_age ON wildlife_segments(start_ts);

-- Every detector box at or above wildlife.min_detector_score, with its verdict:
-- animal | blank | human | vehicle | scenery. Rejected boxes are kept (without
-- images) because they ARE the learned-scenery memory: a new box overlapping
-- enough recent `blank` boxes is skipped unclassified. Box coordinates are
-- normalized [0,1] x1,y1,x2,y2 on the frame. `frame_ts` is wall-clock, exactly
-- what Frigate's POST /api/{camera}/plus/{frame_time} expects.
CREATE TABLE IF NOT EXISTS wildlife_boxes (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    camera           TEXT NOT NULL,
    segment_ts       REAL NOT NULL,
    frame_ts         REAL NOT NULL,
    x1               REAL NOT NULL,
    y1               REAL NOT NULL,
    x2               REAL NOT NULL,
    y2               REAL NOT NULL,
    det_score        REAL NOT NULL,
    verdict          TEXT NOT NULL,
    reject_score     REAL,
    suggestion       TEXT,
    suggestion_score REAL,
    top_class        TEXT,
    top_score        REAL,
    visit_id         INTEGER,
    crop_path        TEXT,
    frame_path       TEXT,
    plus_status      TEXT,
    plus_detail      TEXT,
    plus_at          TEXT,
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wildlife_box_scenery
    ON wildlife_boxes(camera, verdict, frame_ts);
CREATE INDEX IF NOT EXISTS idx_wildlife_box_visit ON wildlife_boxes(visit_id);
CREATE INDEX IF NOT EXISTS idx_wildlife_box_age   ON wildlife_boxes(frame_ts);

-- Animal hits on one camera grouped by time gap (wildlife.visit_gap_s) --
-- the unit of review at /wildlife. review: pending | kept | discarded.
CREATE TABLE IF NOT EXISTS wildlife_visits (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    camera       TEXT NOT NULL,
    start_ts     REAL NOT NULL,
    end_ts       REAL NOT NULL,
    hits         INTEGER NOT NULL DEFAULT 0,
    review       TEXT NOT NULL DEFAULT 'pending',
    reviewed_at  TEXT,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wildlife_visit_cam ON wildlife_visits(camera, end_ts);
CREATE INDEX IF NOT EXISTS idx_wildlife_visit_review ON wildlife_visits(review, start_ts);

-- Durable routing decision log (alerts-slice1 §A). Replaces the old
-- in-memory ring buffer -- one row per event decision (pre-fanout), plus
-- the Live Activity annotation columns patched in after the fact by
-- `decision_trace.annotate`. `id` is derived from the SQLite rowid so it
-- survives a restart (dec-%08d). 30-day retention, pruned opportunistically
-- from `append` (at most once/hour).
CREATE TABLE IF NOT EXISTS push_decisions (
    ts            TEXT NOT NULL,
    camera        TEXT NOT NULL,
    label         TEXT NOT NULL,
    subject       TEXT NOT NULL,
    zones_csv     TEXT NOT NULL DEFAULT '',
    place         TEXT NOT NULL,
    level         TEXT NOT NULL,
    reasons_csv   TEXT NOT NULL DEFAULT '',
    event_id      TEXT NOT NULL,
    stage         TEXT NOT NULL DEFAULT '',
    modifiers_csv TEXT NOT NULL DEFAULT '',
    card_key      TEXT NOT NULL DEFAULT '',
    mutation      TEXT NOT NULL DEFAULT '',
    zone          TEXT NOT NULL DEFAULT '',
    sound         INTEGER NOT NULL DEFAULT 0,
    sent          INTEGER NOT NULL DEFAULT 0,
    family        TEXT,
    la_started    INTEGER,
    la_reason     TEXT,
    -- What was actually sent (2026-12). All NULL on older rows and on a
    -- decision that built no payload. Also in _ADDED_COLUMNS.
    title         TEXT,                 -- aps.alert.title as sent
    body          TEXT,                 -- aps.alert.body as sent
    collapse_id   TEXT,                 -- apns-collapse-id
    thread_id     TEXT,                 -- aps thread-id
    encounter_id  TEXT,
    kind          TEXT,                 -- create|escalate|deescalate|resolve|resound|...
    ephemeral     INTEGER,              -- resolve only: the payload's flag
    devices_json  TEXT,                 -- {device_id: row|live_activity|...}
    zones_current_csv TEXT,             -- zones occupied when decided (routed on)
    subtitle      TEXT,                 -- aps.alert.subtitle as sent (the path)
    picture       INTEGER,              -- 1 = the card push carried a picture
    la_title      TEXT,                 -- the Live Activity's title as sent
    la_body       TEXT                  -- the Live Activity's body as sent
);
-- Counters that must survive a restart (push/store.bump_counter): the
-- shadow counts that decide whether `encounter_merge` and `geometric_dedup`
-- are safe to switch on. In-memory STATS reset on every deploy.
CREATE TABLE IF NOT EXISTS push_counters (
    name       TEXT PRIMARY KEY,
    count      INTEGER NOT NULL DEFAULT 0,
    first_at   REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_push_decisions_ts       ON push_decisions(ts);
CREATE INDEX IF NOT EXISTS idx_push_decisions_card_key ON push_decisions(card_key);

-- Card-mutation sends (alerts-slice2 §A/§B). One row per (device, card
-- mutation) actually handed to `PushTransport.send_situation` -- including
-- the round-trip test push (`mutation='test'`). This is deliberately a new
-- table rather than reusing `push_sends` above: that table is the
-- *situation*-pipeline's rolling rate-limit window (keyed on situation_id,
-- no card_key/mutation), and card mutations were never recorded in it at
-- all before this slice. `push_receipts` pairs against this table.
CREATE TABLE IF NOT EXISTS push_card_sends (
    apns_token TEXT NOT NULL,
    card_key   TEXT NOT NULL,
    mutation   TEXT NOT NULL,
    sent_at    REAL NOT NULL,
    ok         INTEGER NOT NULL DEFAULT 1,
    error      TEXT
);
CREATE INDEX IF NOT EXISTS idx_push_card_sends_token ON push_card_sends(apns_token, sent_at);
CREATE INDEX IF NOT EXISTS idx_push_card_sends_pair
    ON push_card_sends(apns_token, card_key, mutation, sent_at);

-- Delivery receipts posted by the NSE / app (alerts-slice2 §A). Paired with
-- `push_card_sends` at insert time: `sent_at`/`latency_s` are filled in from
-- the most recent matching send within 24h of `received_at` (this repo has
-- no `state_since_ts` column on the send side to pair on exactly, so
-- pairing is token+card_key+mutation, nearest prior send -- see
-- `push/receipts.py`). 30-day retention like `push_decisions`.
CREATE TABLE IF NOT EXISTS push_receipts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    apns_token     TEXT NOT NULL,
    card_key       TEXT NOT NULL,
    mutation       TEXT NOT NULL,
    state_since_ts REAL NOT NULL,
    sent_at        REAL,
    received_at    REAL NOT NULL,
    latency_s      REAL,
    media_attached INTEGER NOT NULL DEFAULT 0,
    source         TEXT NOT NULL,
    created_at     REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_push_receipts_dedupe
    ON push_receipts(apns_token, card_key, mutation, state_since_ts);
CREATE INDEX IF NOT EXISTS idx_push_receipts_created ON push_receipts(created_at);

-- Silences applied via POST /v1/push/silence and PUT /v1/push/overrides
-- (alerts-slice1 §C). Audit trail only -- the live effect is the
-- push_settings.json write through the same path PUT /v1/push/settings uses.
CREATE TABLE IF NOT EXISTS push_silences (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    card_key  TEXT NOT NULL DEFAULT '',
    kind      TEXT NOT NULL,
    zone      TEXT NOT NULL DEFAULT '',
    subject   TEXT NOT NULL DEFAULT '',
    place     TEXT NOT NULL DEFAULT '',
    previous  TEXT,
    applied   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_push_silences_ts ON push_silences(ts);

-- Encounters (docs/encounters.md): an overlay grouping Frigate review
-- segments ("atoms") that a person would describe as one continuous thing
-- happening, across cameras and time gaps. `event`/`reviewsegment` in
-- Frigate's own DB stay the sole source of truth -- these tables are
-- read-mostly derived state, rebuildable from them at any time.
CREATE TABLE IF NOT EXISTS encounters (
    id               TEXT PRIMARY KEY,           -- uuid4 hex
    start_time       REAL NOT NULL,
    end_time         REAL,                       -- max member end, NULL while any member open
    sealed_at        REAL,                       -- NULL = open, candidate for linking
    cameras_json     TEXT NOT NULL DEFAULT '[]', -- ordered distinct
    labels_json      TEXT NOT NULL DEFAULT '[]',
    identities_json  TEXT NOT NULL DEFAULT '[]', -- sub_labels seen
    zones_json       TEXT NOT NULL DEFAULT '[]',
    primary_event_id TEXT,                       -- first alert-severity member's event id
                                                   -- (else the first member's)
    peak_severity    TEXT NOT NULL DEFAULT 'detection',
    atom_count       INTEGER NOT NULL DEFAULT 0,
    updated_at       REAL NOT NULL,
    -- Notability stamp (encounters/notability.py), written by recompute when
    -- the members change; NULL = never stamped. Also in _ADDED_COLUMNS.
    tag              TEXT,                       -- 'background' | 'notable'
    place            TEXT,                       -- most private place class reached
    outcome          TEXT,                       -- loudest alert-ladder outcome
    tag_reason       TEXT,                       -- which rule decided the tag
    -- Visit class (encounters/visit_class.py), record-only; NULL = not
    -- classified. Also in _ADDED_COLUMNS.
    visit_class      TEXT,                       -- resident | pass_by | crossing | ...
    visit_edge_ft    REAL,                       -- deepest point past the line, feet
    visit_reason     TEXT                        -- which rule decided the class
);
CREATE INDEX IF NOT EXISTS idx_encounters_start ON encounters(start_time);
CREATE INDEX IF NOT EXISTS idx_encounters_open ON encounters(sealed_at) WHERE sealed_at IS NULL;
CREATE TABLE IF NOT EXISTS encounter_members (
    atom_id         TEXT PRIMARY KEY,            -- Frigate review id
    encounter_id    TEXT NOT NULL,
    camera          TEXT NOT NULL,
    start_time      REAL NOT NULL,
    end_time        REAL,
    severity        TEXT NOT NULL,
    labels_json     TEXT NOT NULL DEFAULT '[]',
    zones_json      TEXT NOT NULL DEFAULT '[]',
    event_ids_json  TEXT NOT NULL DEFAULT '[]',
    sub_labels_json TEXT NOT NULL DEFAULT '[]',
    link_reason     TEXT NOT NULL,
    confidence      REAL NOT NULL,
    joined_at       REAL NOT NULL,
    -- Observations (M1): direction derived once at link time from the
    -- atom's Frigate event rows (encounters/observations.py). Additive --
    -- also present in _ADDED_COLUMNS below for existing deployments.
    first_zone      TEXT NOT NULL DEFAULT '',
    last_zone       TEXT NOT NULL DEFAULT '',
    direction       TEXT NOT NULL DEFAULT '',
    heading_deg     REAL,
    dir_source      TEXT NOT NULL DEFAULT '',
    -- Frigate label of the atom's lead event (event_ids[0]), read off the same
    -- event rows as direction. NULL = unknown (older rows, Frigate unreachable
    -- at link time). Reported as a stop's `label` on /v1/encounters. Also in
    -- _ADDED_COLUMNS.
    lead_label      TEXT
);
CREATE INDEX IF NOT EXISTS idx_encounter_members_enc ON encounter_members(encounter_id, start_time);
CREATE TABLE IF NOT EXISTS encounter_decisions (
    atom_id      TEXT NOT NULL,
    action       TEXT NOT NULL CHECK(action IN ('pin','split')),
    encounter_id TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    note         TEXT,
    PRIMARY KEY (atom_id, action, encounter_id)
);
-- 'watermark' = last reconciled reviewsegment start_time (encounters/service.py's reconcile).
CREATE TABLE IF NOT EXISTS encounter_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- Geometry shadow mode (encounters/geometry.py): what the site model says about
-- each membership after the fact. One row per atom, valid only while its
-- encounter_id still matches the member row (a pin/split re-evaluates it).
CREATE TABLE IF NOT EXISTS encounter_geometry (
    atom_id      TEXT PRIMARY KEY,
    encounter_id TEXT NOT NULL,
    link_reason  TEXT NOT NULL DEFAULT '',
    verdict      TEXT NOT NULL,
    detail_json  TEXT NOT NULL DEFAULT '{}',
    evaluated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_encounter_geometry_eval ON encounter_geometry(evaluated_at);

-- Camera topology (M2): learned inter-camera transition times, directed
-- a -> b per label family (encounters/transitions.py). Read-mostly derived
-- state, same as `encounters`/`encounter_members` -- rebuildable by re-
-- running the learner over `encounter_members`.
CREATE TABLE IF NOT EXISTS camera_transitions (
    cam_a      TEXT NOT NULL,
    cam_b      TEXT NOT NULL,
    family     TEXT NOT NULL,
    samples    INTEGER NOT NULL DEFAULT 0,
    p10_s      REAL,
    p50_s      REAL,
    p90_s      REAL,
    source     TEXT NOT NULL DEFAULT 'default',
    updated_at REAL NOT NULL,
    PRIMARY KEY (cam_a, cam_b, family)
);

-- Camera overlap: per undirected camera pair (cam_a < cam_b), whether the two
-- cameras share a view -- learned from the share of topology samples seen
-- together (encounters/transitions.py). Read-mostly derived state like
-- `camera_transitions`; rebuildable by re-running the learner.
CREATE TABLE IF NOT EXISTS camera_overlap (
    cam_a      TEXT NOT NULL,
    cam_b      TEXT NOT NULL,
    concurrent INTEGER NOT NULL DEFAULT 0,
    samples    INTEGER NOT NULL DEFAULT 0,
    overlap    INTEGER NOT NULL DEFAULT 0,
    source     TEXT NOT NULL DEFAULT 'default',
    updated_at REAL NOT NULL,
    PRIMARY KEY (cam_a, cam_b)
);

-- M-2: one row per doorbell-LCD action attempt (preset/image/custom-text),
-- success or failure -- the audit trail for "what did we tell the console
-- to show" independent of push delivery.
CREATE TABLE IF NOT EXISTS doorbell_actions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    camera      TEXT NOT NULL,
    option_id   TEXT,
    type        TEXT NOT NULL,
    text        TEXT,
    reset_at    INTEGER,
    ok          INTEGER NOT NULL,
    status_code INTEGER,
    error       TEXT
);
CREATE INDEX IF NOT EXISTS idx_doorbell_actions_camera_ts ON doorbell_actions(camera, ts);

-- External event sources (external/, guide_content's external-sources.md):
-- the sighting journal. One row per (source, device event key), upserted by
-- both ingest paths -- MQTT hints (origin 'mqtt', partial) and HTTP polls
-- (origin 'poll', authoritative). `sighting_json` is the normalised
-- external.types.Sighting incl. UPSTREAM media paths, which never leave
-- the server. Upsert rules live in external/store.py: a poll beats a hint,
-- `final` never goes 1 -> 0, non-empty media never becomes empty.
-- SpeciesNet's call on an external sighting's animal boxes
-- (wildlife/sightings.py). Kept apart from external_sightings so the source's
-- re-polls, which rewrite sighting_json, never drop it.
-- status: 'done' | 'no_media' | 'error' (retried up to 3 attempts).
CREATE TABLE IF NOT EXISTS external_species (
    source_id     TEXT NOT NULL,
    native_key    TEXT NOT NULL,
    status        TEXT NOT NULL,
    species_json  TEXT,
    attempts      INTEGER NOT NULL DEFAULT 1,
    detail        TEXT,
    classified_at REAL NOT NULL,
    PRIMARY KEY (source_id, native_key)
);

-- SpeciesNet's second opinion on Frigate's own animal events
-- (wildlife/events.py). named_label is the label the event goes by when
-- SpeciesNet was sure enough to name it, else NULL (Frigate's label stands).
-- status: 'done' | 'no_media' | 'error' (retried up to 3 attempts).
CREATE TABLE IF NOT EXISTS event_species (
    event_id      TEXT PRIMARY KEY,
    camera        TEXT NOT NULL,
    frigate_label TEXT NOT NULL,
    start_time    REAL NOT NULL,
    status        TEXT NOT NULL,
    species_json  TEXT,
    named_label   TEXT,
    attempts      INTEGER NOT NULL DEFAULT 1,
    detail        TEXT,
    classified_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_event_species_named ON event_species(named_label);

CREATE TABLE IF NOT EXISTS external_sightings (
    source_id     TEXT NOT NULL,
    native_key    TEXT NOT NULL,
    native_id     TEXT,
    start_time    REAL NOT NULL,
    end_time      REAL,
    trigger       TEXT NOT NULL DEFAULT '',
    subject       TEXT NOT NULL DEFAULT 'unknown',
    subject_conf  REAL,
    labels_json   TEXT NOT NULL DEFAULT '[]',
    status        TEXT NOT NULL DEFAULT 'pending',
    final         INTEGER NOT NULL DEFAULT 0,
    sighting_json TEXT NOT NULL,
    raw_json      TEXT NOT NULL DEFAULT '{}',
    origin        TEXT NOT NULL,                 -- 'mqtt' | 'poll'
    content_hash  TEXT NOT NULL,
    first_seen    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    PRIMARY KEY (source_id, native_key)
);
CREATE INDEX IF NOT EXISTS idx_external_sightings_start ON external_sightings(start_time);
CREATE INDEX IF NOT EXISTS idx_external_sightings_source_start
    ON external_sightings(source_id, start_time);
CREATE INDEX IF NOT EXISTS idx_external_sightings_open
    ON external_sightings(source_id, start_time) WHERE final = 0;
-- Per-source device state: key 'state' = last StateReport payload,
-- 'alert:<code>' = an active device alert, 'availability' = online/offline.
CREATE TABLE IF NOT EXISTS external_source_state (
    source_id  TEXT NOT NULL,
    key        TEXT NOT NULL,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (source_id, key)
);

-- Standing things (parked vehicles; `marcellus.standing`). One row per item,
-- `gone` rows are kept 30 days then pruned. `sources` is a JSON object of
-- Frigate event id -> open|closed|ignored; `cameras` a JSON list.
CREATE TABLE IF NOT EXISTS standing_items (
    id             TEXT PRIMARY KEY,
    kind           TEXT NOT NULL,
    label          TEXT NOT NULL,
    state          TEXT NOT NULL,
    place_id       TEXT,
    x_ft           REAL NOT NULL,
    y_ft           REAL NOT NULL,
    z_ft           REAL NOT NULL DEFAULT 0,
    radius_ft      REAL NOT NULL DEFAULT 0,
    heading_deg    REAL,
    length_ft      REAL,
    width_ft       REAL,
    since          REAL NOT NULL,
    last_confirmed REAL NOT NULL,
    ended_at       REAL,
    end_reason     TEXT,
    cameras        TEXT NOT NULL DEFAULT '[]',
    sources        TEXT NOT NULL DEFAULT '{}',
    brand          TEXT,
    unconfirmed_s  REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_standing_items_state ON standing_items(state, ended_at);
"""

# Columns added to `push_devices` / `push_handles` after those tables first
# shipped. `CREATE TABLE IF NOT EXISTS` is a no-op against an existing
# deployment, so an additive column has to arrive as an ALTER -- this is the
# whole migration story the sidecar needs (nothing is ever dropped or
# retyped, and SQLite's ALTER ... ADD COLUMN is O(1) metadata only).
_ADDED_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "triage_labels": [
        # Review inbox (2026-10-21): "wrong label" verdicts and provenance.
        # Also in the CREATE TABLE literal above for fresh installs.
        ("correct_label", "TEXT"),
        ("source", "TEXT"),
    ],
    # ONE entry per table: a duplicate key in this literal silently clobbers
    # the earlier one (Python dict semantics) — exactly how the zones_csv
    # migration vanished on 2026-08-14 and broke every card upsert until
    # the next restart. Guarded by test_added_columns_has_no_duplicate_keys.
    "push_decisions": [
        # What was actually sent (push/decision_trace.py). Also in the
        # CREATE TABLE literal.
        ("title", "TEXT"),
        ("body", "TEXT"),
        ("collapse_id", "TEXT"),
        ("thread_id", "TEXT"),
        ("encounter_id", "TEXT"),
        ("kind", "TEXT"),
        ("ephemeral", "INTEGER"),
        ("devices_json", "TEXT"),
        ("zones_current_csv", "TEXT"),
        # Wording round 4 (2026-12-12): the subtitle (path) as sent.
        ("subtitle", "TEXT"),
        # One visit, one sound (2026-12-12): picture attached, and what the
        # Live Activity showed (its story can differ from the card's).
        ("picture", "INTEGER"),
        ("la_title", "TEXT"),
        ("la_body", "TEXT"),
    ],
    "push_card_track_aliases": [
        # Re-entry coalescing (push/card_store.find_reentry_candidate). Also
        # in the CREATE TABLE literal.
        ("drives", "INTEGER NOT NULL DEFAULT 0"),
    ],
    "push_cards": [
        ("peak_level", "TEXT NOT NULL DEFAULT 'log'"),
        # Cross-camera dedup by zone-set intersection (2026-08-14): matching
        # only zone_name (the review's first zone) missed merges whenever
        # overlapping cameras listed the same walk under different first-zones.
        ("zones_csv", "TEXT NOT NULL DEFAULT ''"),
        # Sticky "did a zone override ever fire for this story" flag, read
        # back at resolve time to decide the `ephemeral` payload field.
        ("zone_override_hit", "INTEGER NOT NULL DEFAULT 0"),
        # Device-scoped Live Activities aggregation (2026-08-29): raw label
        # and classified LA family, so the device-wide aggregate can
        # re-derive eligibility for open cards it isn't currently mutating.
        ("label", "TEXT NOT NULL DEFAULT ''"),
        ("family", "TEXT NOT NULL DEFAULT ''"),
        # Sticky thumbnail handle (2026-08-29): persisted so an ESCALATE/
        # RESOLVE mutation (which mints no fresh media) can still surface the
        # card's last-known thumbnail instead of blanking it in the widget.
        ("media_handle", "TEXT NOT NULL DEFAULT ''"),
        # Encounter-aware push (2026-09-20): the encounter this card belongs
        # to (APNs thread-id / cross-camera routing) and the ordered list of
        # cameras the story has crossed, as JSON.
        ("encounter_id", "TEXT NOT NULL DEFAULT ''"),
        ("cameras_path_json", "TEXT NOT NULL DEFAULT '[]'"),
        # Ladder v3 (2026-10-16): sticky "this story left a kept Notification
        # Center row" flags, read at resolve time for `ephemeral`. Existing
        # rows default to 0: an open story from before the upgrade resolves
        # ephemeral unless it reached urgent or a zone override fired, which
        # is how the pre-v3 rule judged it too.
        ("kept_row", "INTEGER NOT NULL DEFAULT 0"),
        ("fallback_row", "INTEGER NOT NULL DEFAULT 0"),
        # Visit rows (2026-12-08): the zones a story has crossed in order,
        # the camera/zone/place of the evaluation that last set or raised
        # its level ("Not this" lowers THAT cell, not the latest camera's),
        # and the zone that first made it Urgent (named in the body once the
        # subject has moved on).
        ("zones_path_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("level_camera", "TEXT NOT NULL DEFAULT ''"),
        ("level_zone", "TEXT NOT NULL DEFAULT ''"),
        ("level_place", "TEXT NOT NULL DEFAULT ''"),
        ("urgent_zone", "TEXT NOT NULL DEFAULT ''"),
        # Notification wording round 4 (2026-12-12): the live title's subject.
        ("copy_who", "TEXT NOT NULL DEFAULT ''"),
        ("delivered_text_json", "TEXT NOT NULL DEFAULT '{}'"),
        # 2026-12-13: vehicles that moved during the visit (comma-separated).
        ("copy_vehicles", "TEXT NOT NULL DEFAULT ''"),
    ],
    "push_devices": [
        # v2 registration shape (notification-experience plan §8). Everything
        # here is persisted whether or not this phase evaluates it, so the app
        # can start sending fields ahead of the phase that consumes them.
        ("schema_version", "INTEGER NOT NULL DEFAULT 1"),
        ("timezone", "TEXT NOT NULL DEFAULT ''"),
        ("location", "TEXT"),  # JSON {"lat":…, "lon":…}; NULL = not shared
        ("situations", "TEXT NOT NULL DEFAULT '[]'"),  # DEAD: retired, unread/unwritten
        ("live_activity_token", "TEXT NOT NULL DEFAULT ''"),  # Phase 2
        ("morning_digest", "TEXT"),  # JSON; Phase 4
        ("llm", "TEXT"),  # JSON; Phase 4
        ("push_to_start_token", "TEXT NOT NULL DEFAULT ''"),  # Phase 2
        ("la_capable", "INTEGER NOT NULL DEFAULT 1"),
        # Phase A: fast (3s) vs default (15s) Live Activity update cadence.
        ("frequent_pushes_enabled", "INTEGER NOT NULL DEFAULT 0"),
        # UniFi Protect doorbell ring -> push opt-out (push/doorbell.py).
        ("doorbell_rings", "INTEGER NOT NULL DEFAULT 1"),
        # M-2: this device's 3 doorbell-LCD quick-reply slot ids (JSON), or
        # NULL for the config default order.
        ("doorbell_slots", "TEXT"),
        # Per-install relay credential (opaque `v1.<b64url>.<b64url>` string
        # the app obtained from the relay). Never returned by any endpoint.
        ("relay_credential", "TEXT NOT NULL DEFAULT ''"),
    ],
    "push_handles": [
        ("situation_id", "TEXT NOT NULL DEFAULT ''"),
        ("track_id", "TEXT NOT NULL DEFAULT ''"),
        ("thumbnail", "BLOB"),
    ],
    "push_activities": [
        # Added alongside SIDECAR_SCHEMA's CREATE TABLE without a matching
        # migration entry here -- on a deployment whose push_activities table
        # predated it, every touch_activity(dwell_seconds=...) call raised
        # "no such column", silently (the caller is a fire-and-forget MQTT
        # task; see push/mqtt.py's _log_task_exception) dropping the activity
        # after the APNs send had already gone out.
        ("dwell_seconds", "INTEGER NOT NULL DEFAULT 0"),
    ],
    "face_captures": [
        # Face gate (2026-10-30): the SCRFD box ([x1, y1, x2, y2], normalized)
        # and det score of the face the thumbnail is cropped to. Also in the
        # CREATE TABLE literal above for fresh installs.
        ("face_box", "TEXT"),
        ("face_score", "REAL"),
    ],
    "face_pair_labels": [
        # Recent-sightings-only draws (faces/accuracy.py): the cutoff used.
        # Also in the CREATE TABLE literal above for fresh installs.
        ("drawn_since", "REAL"),
    ],
    "face_enrichments": [
        # Soft-exclude (Wave 6B-2): added after face_enrichments first shipped.
        ("excluded_at", "TEXT"),
        # Best-face crop (faces/enrich.py). Also in the CREATE TABLE literal.
        ("best_frame_ts", "REAL"),
        ("best_bbox", "TEXT"),
        ("best_crop_path", "TEXT"),
        # Face-stack backfill queue. Also in the CREATE TABLE literal.
        ("stack_status", "TEXT"),
        # Best quality among faces rejected by min_quality. Also in the CREATE TABLE literal.
        ("rejected_best_quality", "REAL"),
    ],
    "face_clusters": [
        # People API (followed/note). Also in the CREATE TABLE literal.
        ("followed_at", "REAL"),
        ("note", "TEXT"),
        # "Not a person" mark (faces/not_face.py). Also in the CREATE TABLE literal.
        ("not_face_at", "REAL"),
    ],
    "face_crops": [
        # Detection confidence (min_det_score gate). Also in the CREATE TABLE literal.
        ("det_score", "REAL"),
    ],
    "encounters": [
        # Notability stamp (encounters/notability.py). Also in the CREATE
        # TABLE literal above for fresh installs. NULL = never stamped.
        ("tag", "TEXT"),
        ("place", "TEXT"),
        ("outcome", "TEXT"),
        ("tag_reason", "TEXT"),
        # Visit class (encounters/visit_class.py). Also in the CREATE TABLE
        # literal above. NULL = not classified.
        ("visit_class", "TEXT"),
        ("visit_edge_ft", "REAL"),
        ("visit_reason", "TEXT"),
    ],
    "encounter_members": [
        # Observations (M1): direction derived from the atom's Frigate event
        # rows at link time (encounters/observations.py). Also present in the
        # CREATE TABLE literal above for fresh installs -- both must list
        # these columns, see the hazard comment above _ADDED_COLUMNS.
        ("first_zone", "TEXT NOT NULL DEFAULT ''"),
        ("last_zone", "TEXT NOT NULL DEFAULT ''"),
        ("direction", "TEXT NOT NULL DEFAULT ''"),
        ("heading_deg", "REAL"),
        ("dir_source", "TEXT NOT NULL DEFAULT ''"),
        # Lead event's Frigate label (2026-11), from the same link-time read.
        ("lead_label", "TEXT"),
    ],
}


def _apply_added_columns(conn: sqlite3.Connection) -> None:
    """Bring an existing sidecar DB up to the current column set.

    Idempotent and cheap: `PRAGMA table_info` then one ALTER per genuinely
    missing column. Runs on the same path that applies the schema, so a fresh
    DB (which already has every column from `SIDECAR_SCHEMA`) finds nothing to
    do.
    """
    for table, columns in _ADDED_COLUMNS.items():
        try:
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        except sqlite3.DatabaseError:  # pragma: no cover - table absent
            continue
        if not have:
            continue
        for name, decl in columns:
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


class FrigateDBMissingError(FileNotFoundError):
    """Frigate's SQLite file isn't on this host — a dev instance running away
    from the deployment box. Routes that need it degrade (server.py handler)
    instead of 500ing."""


def open_frigate_ro(path: str | Path) -> sqlite3.Connection:
    """Open Frigate's DB read-only. Raises FrigateDBMissingError if missing."""
    p = Path(path)
    if not p.exists():
        raise FrigateDBMissingError(f"Frigate DB not found: {p}")
    # `mode=ro` on the URI already enforces read-only for main; do NOT set
    # PRAGMA query_only here because it's a connection-level flag and would
    # also block writes against any DB ATTACHed later (e.g. the sidecar).
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 3000")
    return conn


# Databases whose schema this process has already applied. Every request opens
# its own connection, and replaying ~15 DDL statements plus the seed INSERT on
# each one is pure overhead once the file exists.
_SCHEMA_APPLIED: set[str] = set()

# Serializes schema application within this process. Threads replaying the
# DDL against a brand-new file at once can trip SQLITE_SCHEMA ("database
# schema has changed") when one's CREATE lands mid-way through another's
# statement; only the first open of a file ever takes it.
_SCHEMA_LOCK = threading.Lock()


#: How long `_enable_wal` keeps retrying a fresh DB's switch into WAL.
_WAL_SWITCH_DEADLINE_S = 5.0


def _enable_wal(conn: sqlite3.Connection) -> None:
    """`PRAGMA journal_mode = WAL`, retried while another connection holds
    the lock.

    Switching a database INTO WAL needs an exclusive lock, and SQLite answers
    a contended switch with an immediate SQLITE_BUSY -- the busy_timeout
    handler is not consulted. Two threads opening a brand-new sidecar DB at
    once (the encounters worker and the push link path, every test's
    tmp_path DB, a first boot) could therefore fail one open outright with
    "database is locked". Once a DB is in WAL the mode is persistent and
    re-asserting it takes no lock, so this only ever spins on first open.
    """
    deadline = time.monotonic() + _WAL_SWITCH_DEADLINE_S
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


#: Default busy wait for a sidecar connection. Request handlers and the push
#: pipeline call sqlite synchronously on the event loop, so this is also how
#: long one contended write can stall it; keep it short there.
SIDECAR_BUSY_TIMEOUT_MS = 3000


def _set_sidecar_pragmas(conn: sqlite3.Connection, schema: str = "main") -> None:
    """Per-connection settings every sidecar handle needs.

    `synchronous = NORMAL`: in WAL mode the default (FULL) fsyncs the WAL on
    every commit while the connection still holds the write lock, so each
    commit holds out every other writer for one fsync. On a disk shared with
    Frigate's recordings that fsync is normally 7-25 ms, but under I/O pressure
    it took seconds (one scrub commit measured 89 s), and every other writer's
    3 s busy wait ran out behind it. With NORMAL, commits only write to the
    WAL and checkpoints do the fsync, outside the write lock. The database
    stays consistent across a crash or power cut; the last transactions before
    one may roll back, which is SQLite's documented trade for WAL + NORMAL.
    """
    conn.execute(f"PRAGMA {schema}.synchronous = NORMAL")


def open_sidecar(
    path: str | Path, *, busy_timeout_ms: int = SIDECAR_BUSY_TIMEOUT_MS
) -> sqlite3.Connection:
    """Open the sidecar DB read/write, creating directory + schema if needed."""
    p = Path(path)
    key = str(p.resolve())
    needs_schema = key not in _SCHEMA_APPLIED or not p.exists()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    _enable_wal(conn)
    _set_sidecar_pragmas(conn)
    if needs_schema:
        with _SCHEMA_LOCK:
            if key not in _SCHEMA_APPLIED or not p.exists():
                conn.executescript(SIDECAR_SCHEMA)
                _apply_added_columns(conn)
                conn.commit()
                _SCHEMA_APPLIED.add(key)
    return conn


async def with_sidecar(path: str | Path, fn: Callable[[sqlite3.Connection], T]) -> T:
    """Run `fn` against the sidecar DB on a worker thread.

    `open_sidecar` and every query on the connection it returns are synchronous
    sqlite3 -- called directly inside an `async def` route they stall the whole
    single-worker event loop (including the proxy's video range requests) for
    the duration. Route handlers should use this instead; `fn` owns the whole
    connect/query/commit sequence and the connection is always closed.
    """

    def _run() -> T:
        conn = open_sidecar(path)
        try:
            return fn(conn)
        finally:
            conn.close()

    return await asyncio.to_thread(_run)


def open_joined(
    frigate_path: str | Path,
    sidecar_path: str | Path,
    sidecar_alias: str = "sidecar",
    *,
    busy_timeout_ms: int | None = None,
) -> sqlite3.Connection:
    """Open Frigate read-only with the sidecar ATTACHed under `sidecar_alias`.

    Ensures the sidecar exists (with schema) before attaching. The attached
    sidecar is opened in the default mode by SQLite (rw), so writes are
    allowed against it through the joined handle. `busy_timeout_ms` overrides
    the connection's busy wait (it covers both files); omit it for the default.
    """
    sp = Path(sidecar_path)
    if not sp.exists():
        # Initialize the sidecar so ATTACH succeeds.
        open_sidecar(sp).close()

    conn = open_frigate_ro(frigate_path)
    if busy_timeout_ms is not None:
        conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    # ATTACH uses a separate connection internally; the read-only PRAGMA on
    # `main` doesn't propagate to the attached DB.
    conn.execute(f"ATTACH DATABASE ? AS {sidecar_alias}", (str(sp),))
    _set_sidecar_pragmas(conn, sidecar_alias)
    return conn


def is_lock_error(exc: BaseException) -> bool:
    """`database is locked` / `database table is locked` (SQLITE_BUSY and its
    extended codes, SQLITE_LOCKED). Python 3.10 has no `sqlite_errorcode`, so
    the message is the only signal on the deployment's interpreter."""
    return isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower()


def rollback_quietly(conn: sqlite3.Connection) -> None:
    """End whatever transaction a failed statement left open on `conn`.

    Python's sqlite3 opens a deferred transaction before every INSERT/UPDATE/
    DELETE and leaves it open when the statement fails. A connection that is
    kept and reused after a caught error is then still inside that transaction,
    so its next read pins a snapshot until the next commit, and the write after
    it fails at once with SQLITE_BUSY_SNAPSHOT (still "database is locked")
    whenever any other connection committed in between -- the busy timeout is
    never consulted for that. On production one 3 s lock wait in the scrub
    generator turned into a failure for every later camera in the cycle: about
    2,600 of 3,050 lock tracebacks in a week. Call this in every handler that
    catches a database error and carries on with the same connection.
    """
    if not conn.in_transaction:
        return
    # A rollback that itself fails leaves nothing better to do here; the
    # connection is closed at the end of its owner's scope regardless.
    with contextlib.suppress(sqlite3.Error):
        conn.rollback()


def log_db_failure(
    log: logging.Logger,
    msg: str,
    *args: object,
    exc: BaseException | None = None,
    level: int = logging.ERROR,
) -> None:
    """Log a caught failure: one line for a lock error, a traceback otherwise.

    For call sites that retry on their next cycle anyway (scrub generation, the
    push activity sweep, external-source state). A busy lock is an expected,
    transient condition there and its traceback is always the same few frames,
    so it gets one WARNING line; anything else is a real fault and keeps its
    full traceback at `level`. Call from inside the `except` block.
    """
    if exc is None:
        exc = sys.exc_info()[1]
    if exc is not None and is_lock_error(exc):
        log.warning(msg + " (sidecar DB busy: %s)", *args, exc)
    else:
        log.log(level, msg, *args, exc_info=exc if exc is not None else True)


class DBLockedError(RuntimeError):
    """`database is locked` outlasted every retry in `read_with_retry`.

    Frigate itself writes frigate.db continuously; `busy_timeout = 3000` on
    the connection (`open_frigate_ro`/`open_sidecar`) already makes SQLite's
    own busy handler wait out the common case before `OperationalError` ever
    reaches Python. This is for the rarer case where a writer holds the lock
    past that -- a big transaction, a WAL checkpoint -- so a transient stall
    gets a couple of short retries instead of failing the request outright,
    and a genuinely stuck lock (or a corrupt DB) still fails fast rather than
    retrying forever.
    """


def read_with_retry(fn: Callable[[], T], *, attempts: int = 3, backoff: float = 0.3) -> T:
    """Call `fn` (a full read: open connection, query, fetch, close), retrying
    briefly if it raises `sqlite3.OperationalError` for `database is locked` /
    `database table is locked`.

    `fn` re-runs from scratch on each attempt -- it must open its own
    connection (never reuse one from a failed attempt) so a retry actually
    gets a fresh shot at the lock rather than replaying the same doomed
    connection. Any other `sqlite3.OperationalError` (a real schema/SQL
    problem) is not a locking issue and is re-raised immediately, unretried.
    Exhausting `attempts` raises `DBLockedError` instead of the raw
    `OperationalError`, so callers can map it to a typed response.
    """
    last: sqlite3.OperationalError | None = None
    for attempt in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower():
                raise
            last = exc
            if attempt < attempts - 1:
                time.sleep(backoff * (attempt + 1))
    assert last is not None  # attempts >= 1 guarantees at least one iteration
    raise DBLockedError(str(last)) from last


# Publish lag: how far behind wall-clock a segment's end_time typically is once
# it's committed. Measured live on the current deployment (2026-07-30): 6.2s on
# both alley-wide and doorbell, within the 4-10s range client-side review
# estimated. Used to compute `authoritative_through` (docs spec §4.4 finding 4)
# -- a field that must keep advancing at wall-clock rate even if a camera goes
# silent, unlike `latest_segment_end` (= MAX(end_time)), which freezes on outage.
DEFAULT_PUBLISH_LAG_S = 6.2

# Gap below which two recorded intervals are one interval. Consecutive Frigate
# segments don't abut exactly -- measured live on `street`, 2052 of 2063 seams
# are under 0.1s with a median of 3.3ms, while genuine discontinuities are over
# 1s. An exact-adjacency join therefore never fired and §4.4's "merged
# intervals, not raw segments" shipped as raw segments: 2064 intervals over six
# hours where ~15 describe the same coverage. 0.25s sits an order of magnitude
# above the seams, an order below the real gaps, and well below the finest row
# a client draws.
DEFAULT_MERGE_TOLERANCE_S = 0.25


def recording_coverage(
    conn: sqlite3.Connection,
    camera: str,
    start: float,
    end: float,
    *,
    now: float,
    publish_lag_s: float = DEFAULT_PUBLISH_LAG_S,
    merge_tolerance_s: float = DEFAULT_MERGE_TOLERANCE_S,
) -> dict[str, Any]:
    """Merged recorded intervals for `camera` in [start, end), plus the two
    distinct "how far can I trust this" fields (docs spec §4.4).

    `latest_segment_end` is diagnostic only (freezes if the camera goes
    offline). `authoritative_through` is what gates client coverage claims --
    it keeps advancing at wall-clock rate regardless of camera health, so its
    divergence from `latest_segment_end` IS the outage signal.
    """
    rows = conn.execute(
        "SELECT start_time, end_time FROM recordings "
        "WHERE camera = ? AND start_time < ? AND end_time > ? "
        "ORDER BY start_time",
        (camera, end, start),
    ).fetchall()

    merged: list[list[float]] = []
    for row in rows:
        seg_start = max(row["start_time"], start)
        seg_end = min(row["end_time"], end)
        if seg_end <= seg_start:
            continue
        # Tolerance, not exact adjacency: segment boundaries are milliseconds
        # apart, so `seg_start <= merged[-1][1]` essentially never fired and
        # every segment came back as its own interval.
        if merged and seg_start <= merged[-1][1] + merge_tolerance_s:
            merged[-1][1] = max(merged[-1][1], seg_end)
        else:
            merged.append([seg_start, seg_end])

    latest_row = conn.execute(
        "SELECT MAX(end_time) AS latest FROM recordings WHERE camera = ?", (camera,)
    ).fetchone()
    latest_segment_end = None
    if latest_row and latest_row["latest"] is not None:
        latest_segment_end = latest_row["latest"]

    return {
        "camera": camera,
        "queried": [start, end],
        "recorded": [tuple(interval) for interval in merged],
        "latest_segment_end": latest_segment_end,
        "authoritative_through": now - publish_lag_s,
    }


def newest_recording_end(conn: sqlite3.Connection, camera: str) -> float | None:
    """End time of `camera`'s newest recording segment, or None if it has none.

    Ordered by `start_time` so the `(camera, start_time DESC, end_time DESC)`
    index answers it from its first entry (measured under 1 ms on a 731k-row
    production table); `MAX(end_time)` would walk every row of the camera.
    """
    row = conn.execute(
        "SELECT end_time FROM recordings WHERE camera = ? ORDER BY start_time DESC LIMIT 1",
        (camera,),
    ).fetchone()
    if row is None or row[0] is None:
        return None
    try:
        return float(row[0])
    except (TypeError, ValueError):
        return None


def parse_event_data(row: sqlite3.Row) -> dict[str, Any]:
    """Flatten an event row's `data` JSON blob.

    Frigate stores score/top_score/box/region nested under `data`. This
    keeps the row's columns and adds `data_*` keys for the parsed fields.
    """
    out: dict[str, Any] = {k: row[k] for k in row.keys()}  # noqa: SIM118 (sqlite3.Row needs .keys())
    raw = out.get("data")
    parsed: dict[str, Any] = {}
    if raw:
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except (json.JSONDecodeError, TypeError):
            parsed = {}
    out["data_score"] = parsed.get("score")
    out["data_top_score"] = parsed.get("top_score")
    out["data_box"] = parsed.get("box")
    out["data_region"] = parsed.get("region")
    out["data_type"] = parsed.get("type")
    out["data_attributes"] = parsed.get("attributes")
    out["_data_parsed"] = parsed
    return out


def parse_path_data(raw: Any) -> list[tuple[float, float, float]]:
    """Frigate's `data.path_data` -> [(x, y, t), ...], malformed entries skipped.

    Accepts both storage shapes: ``[[x, y], t]`` and ``[x, y, t]``. Lives here
    (not in the `[annotation]` extra module where it originated) because the
    /v1 read layer needs it without cv2/numpy installed.
    """
    if not raw:
        return []
    out: list[tuple[float, float, float]] = []
    for entry in raw:
        if not entry:
            continue
        if len(entry) == 2 and isinstance(entry[0], (list, tuple)) and len(entry[0]) == 2:
            (x, y), t = entry
        elif len(entry) == 3:
            x, y, t = entry
        else:
            continue
        try:
            out.append((float(x), float(y), float(t)))
        except (TypeError, ValueError):
            continue
    return out


#: How many `event` rows (all cameras) `newest_events` reads newest-first off
#: the start-time index before handing over to the per-camera index. A camera
#: with events near `before` fills its page long before this; one that has
#: been quiet for a long time (detection off, say) would otherwise walk the
#: whole fleet's history to find nothing.
NEWEST_EVENTS_SCAN_BUDGET = 3000

_NEWEST_SCAN_SQL = (
    "SELECT rowid, camera, start_time FROM event WHERE start_time < ? "
    "ORDER BY start_time DESC"
)
_NEWEST_BY_CAMERA_SQL = (
    "SELECT rowid, start_time FROM event WHERE camera = ? AND start_time {op} ? "
    "ORDER BY start_time DESC, rowid LIMIT ?"
)


def _scan_follows_time_index(conn: sqlite3.Connection) -> bool:
    """True when SQLite can read `event` newest-first straight off an index
    (Frigate's `event_start_time_end_time`), i.e. without a sort step. A
    schema without one would sort the whole table on every call, so the
    caller then uses the per-camera query instead."""
    plan = conn.execute("EXPLAIN QUERY PLAN " + _NEWEST_SCAN_SQL, (0.0,)).fetchall()
    detail = " ".join(str(row[3]) for row in plan)
    return "INDEX" in detail and "TEMP B-TREE" not in detail


def _newest_event_keys(
    conn: sqlite3.Connection, camera: str, before: float, limit: int, budget: int
) -> list[tuple[float, int]]:
    """`(start_time, rowid)` of the page `newest_events` returns, in order."""
    # A camera with at most `budget` events in all costs the per-camera query
    # no more than the scan's own bound (and a camera with none, nothing).
    # Counting them, capped, reads only `event_camera`.
    small = conn.execute(
        "SELECT count(*) FROM (SELECT 1 FROM event WHERE camera = ? LIMIT ?)",
        (camera, budget + 1),
    ).fetchone()[0] <= budget
    if small or not _scan_follows_time_index(conn):
        return [
            (row[1], row[0])
            for row in conn.execute(
                _NEWEST_BY_CAMERA_SQL.format(op="<"), (camera, before, limit)
            )
        ]

    picks: list[tuple[float, int]] = []
    # Start time of the `limit`-th pick. Rows tied with it are still read, so
    # the rowid tie-break below sees all of them; the first older row ends it.
    cut: float | None = None
    handover: float | None = None
    scanned = 0
    cur = conn.execute(_NEWEST_SCAN_SQL, (before,))
    try:
        for rowid, row_camera, start in cur:
            if cut is not None and start != cut:
                break
            scanned += 1
            if row_camera == camera:
                picks.append((start, rowid))
                if cut is None and len(picks) >= limit:
                    cut = start
            if cut is None and scanned >= budget:
                handover = start
                break
    finally:
        cur.close()

    if handover is not None:
        # Everything newer than `handover` has been seen; its own ties may
        # not have been, so drop them and let the camera's index pick up from
        # (and including) that instant.
        picks = [p for p in picks if p[0] != handover]
        picks.extend(
            (row[1], row[0])
            for row in conn.execute(
                _NEWEST_BY_CAMERA_SQL.format(op="<="),
                (camera, handover, limit - len(picks)),
            )
        )
    picks.sort(key=lambda p: (-p[0], p[1]))
    return picks[:limit]


def newest_events(
    conn: sqlite3.Connection,
    camera: str,
    before: float,
    limit: int,
    *,
    budget: int = NEWEST_EVENTS_SCAN_BUDGET,
    columns: str = "*",
    prepare: str = "",
) -> list[sqlite3.Row]:
    """Full `event` rows for `camera` starting before `before`, newest first:
    the rows of `SELECT * FROM event WHERE camera = ? AND start_time < ?
    ORDER BY start_time DESC, rowid LIMIT ?`, without that query's cost.

    Frigate indexes `event` by `camera` and by `start_time`, never by both.
    Given the `camera` filter, SQLite (with no `ANALYZE` statistics, the
    stock state) reads every event the camera ever had through
    `event_camera`, `data` blobs included, and sorts them all to keep
    `limit`. Here the page's keys come first, newest-first off the start-time
    index -- stopping as soon as the page is full, or after `budget` rows,
    where the camera index takes over for whatever is older -- and only the
    page's own rows are then read in full.

    Ties on `start_time` break on `rowid`, which is what the stock plan did
    implicitly (its sort keeps rows in `event_camera` order, i.e. rowid
    order). Both reads share one snapshot, so rowids can't move in between.

    `columns` narrows the final read (SQL select-list expressions); each row
    also carries the `_event_rowid` it was fetched by. With `prepare` (extra
    select-list expressions, starting with a comma) the page's rows are first
    materialized with those columns added, and `columns` is evaluated over
    that: a per-row expression `columns` uses several times is then computed
    once. Needs SQLite 3.35+ (`AS MATERIALIZED`).
    """
    in_txn = conn.in_transaction
    if not in_txn:
        conn.execute("BEGIN")
    try:
        keys = _newest_event_keys(conn, camera, before, limit, budget)
        if not keys:
            return []
        rowids = [rowid for _, rowid in keys]
        marks = ",".join("?" * len(rowids))
        if prepare:
            sql = (
                f"WITH page AS MATERIALIZED (SELECT rowid AS _event_rowid, *{prepare} "
                f"FROM event WHERE rowid IN ({marks})) "
                f"SELECT _event_rowid, {columns} FROM page"
            )
        else:
            sql = f"SELECT rowid AS _event_rowid, {columns} FROM event WHERE rowid IN ({marks})"
        rows = conn.execute(sql, rowids).fetchall()
    finally:
        if not in_txn:
            conn.rollback()
    by_rowid = {row["_event_rowid"]: row for row in rows}
    return [by_rowid[rowid] for rowid in rowids if rowid in by_rowid]


def event_top_score(row: sqlite3.Row, parsed: dict[str, Any] | None = None) -> float | None:
    """Peak confidence for an event, wherever this Frigate version keeps it.

    Pass `parsed` (the already-decoded `data` blob) to skip re-parsing --
    path_data blobs run to thousands of points, and the reel handler decodes
    them once per row anyway.

    Current Frigate writes scores into the `data` JSON blob and leaves the
    `score`/`top_score` *columns* NULL -- all 80,664 rows on the reference
    deployment. Reading the column alone therefore returned null for every
    event, which is what made `/v1/highlights`' `score` field permanently
    empty and its "ranked" contract unmeetable. The analysis modules have
    always gone through `parse_event_data` for this reason; the `/v1` read
    layer went straight to the column.
    """
    keys = row.keys()  # noqa: SIM118 - sqlite3.Row needs .keys()
    if parsed is None:
        parsed = {}
        raw = row["data"] if "data" in keys else None
        if raw:
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
            except (json.JSONDecodeError, TypeError):
                parsed = {}
    for value in (
        parsed.get("top_score"),
        parsed.get("score"),
        row["top_score"] if "top_score" in keys else None,
        row["score"] if "score" in keys else None,
    ):
        if isinstance(value, (int, float)):
            return float(value)
    return None


def time_window_clause(days: float, column: str = "start_time") -> tuple[str, list[Any]]:
    """Build a `<column> >= ?` clause for the last `days` days.

    The returned params list is the caller's to extend with further bound
    values (camera, label, ...), so it is deliberately not float-only.
    """
    cutoff = time.time() - days * 86400
    return f"{column} >= ?", [cutoff]


def upsert_scrub_bucket(
    conn: sqlite3.Connection,
    *,
    camera: str,
    start_ts: float,
    end_ts: float,
    interval_s: float,
    width: int,
    height: int,
    generated_through: float,
    complete: bool,
) -> None:
    conn.execute(
        "INSERT INTO scrub_buckets "
        "(camera, start_ts, end_ts, interval_s, width, height, generated_through, complete) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(camera, start_ts, interval_s) DO UPDATE SET "
        "end_ts=excluded.end_ts, generated_through=excluded.generated_through, "
        "complete=excluded.complete",
        (camera, start_ts, end_ts, interval_s, width, height, generated_through, int(complete)),
    )


def list_scrub_buckets(
    conn: sqlite3.Connection, camera: str, start: float, end: float
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM scrub_buckets WHERE camera = ? AND start_ts < ? AND end_ts > ? "
        "ORDER BY start_ts",
        (camera, end, start),
    ).fetchall()
    return [dict(r) for r in rows]


def latest_generated_through(
    conn: sqlite3.Connection,
    camera: str,
    interval_s: float | None = None,
    exclude_intervals_s: Sequence[float] = (),
) -> float | None:
    """Newest `generated_through` across this camera's buckets.

    When `interval_s` is given, restricts to that tier's buckets only -- each
    thinning tier (§5.5) tracks its own resume point independently, since a
    single camera can have both a recent- and an aged-tier bucket in flight
    at once.

    `exclude_intervals_s` instead drops the named tiers and scans the rest.
    Exclusion rather than inclusion, because the caller that needs this
    (coverage, hiding the always-overlapping derived tiers) cannot name the
    tiers to *keep*: `match_keyframe_cadence` can bump the recent tier's
    effective interval past its configured value, so the configured
    recent/aged pair may name intervals no bucket actually has.
    """
    if interval_s is None and exclude_intervals_s:
        placeholders = ",".join("?" for _ in exclude_intervals_s)
        row = conn.execute(
            "SELECT MAX(generated_through) AS g FROM scrub_buckets "
            f"WHERE camera = ? AND interval_s NOT IN ({placeholders})",
            (camera, *exclude_intervals_s),
        ).fetchone()
    elif interval_s is None:
        row = conn.execute(
            "SELECT MAX(generated_through) AS g FROM scrub_buckets WHERE camera = ?", (camera,)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT MAX(generated_through) AS g FROM scrub_buckets "
            "WHERE camera = ? AND interval_s = ?",
            (camera, interval_s),
        ).fetchone()
    return row["g"] if row and row["g"] is not None else None


def delete_scrub_buckets_before(conn: sqlite3.Connection, camera: str | None, cutoff: float) -> int:
    if camera is None:
        cur = conn.execute("DELETE FROM scrub_buckets WHERE end_ts < ?", (cutoff,))
    else:
        cur = conn.execute(
            "DELETE FROM scrub_buckets WHERE camera = ? AND end_ts < ?", (camera, cutoff)
        )
    return cur.rowcount


def set_event_clock_offset(conn: sqlite3.Connection, camera: str, offset_ms: int) -> None:
    """Applies (or clears, with 0) a sidecar-side event-clock offset."""
    if offset_ms == 0:
        conn.execute("DELETE FROM event_clock_offsets WHERE camera = ?", (camera,))
    else:
        conn.execute(
            "INSERT INTO event_clock_offsets (camera, offset_ms, updated_at) "
            "VALUES (?, ?, ?) ON CONFLICT(camera) DO UPDATE SET "
            "offset_ms = excluded.offset_ms, updated_at = excluded.updated_at",
            (camera, offset_ms, time.time()),
        )
    conn.commit()


def event_clock_offsets(conn: sqlite3.Connection) -> dict[str, int]:
    try:
        return {
            r["camera"]: int(r["offset_ms"])
            for r in conn.execute("SELECT camera, offset_ms FROM event_clock_offsets")
        }
    except sqlite3.OperationalError:  # table predates this schema
        return {}


def upsert_scrub_sheet(
    conn: sqlite3.Connection,
    *,
    camera: str,
    start_ts: float,
    interval_s: float,
    cols: int,
    rows: int,
    cell_w: int,
    cell_h: int,
    count: int,
    path: str,
    complete: bool,
) -> None:
    conn.execute(
        "INSERT INTO scrub_sheets "
        "(camera, start_ts, interval_s, cols, rows, cell_w, cell_h, count, path, complete) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(camera, start_ts, interval_s, count) DO UPDATE SET "
        "path=excluded.path, complete=excluded.complete",
        (camera, start_ts, interval_s, cols, rows, cell_w, cell_h, count, path, int(complete)),
    )


def list_scrub_sheets(
    conn: sqlite3.Connection, camera: str, start: float, end: float, interval: float | None = None
) -> list[dict[str, Any]]:
    """Latest published version of each sheet intersecting [start, end).

    Older (superseded) counts stay in the table as immutable objects (their
    URLs remain servable forever, §4.3) but /sheets only advertises the
    current one per (camera, interval_s, start_ts) -- otherwise a client
    listing sheets would see multiple candidate URLs for the same instant
    with no way to tell which is current.

    `interval`, when given, restricts to that one tier's sheets. Without it a
    window covered by more than one tier (e.g. a derived tier overlapping
    recent/aged) returns sheets from all of them, which is the existing
    contract for callers that don't care which cadence they get -- a client
    that does (e.g. picking a derived tier for a whole-history scrubber)
    opts in explicitly.
    """
    params: list[Any] = [camera, end, start]
    sub_clause = ""
    outer_clause = ""
    if interval is not None:
        sub_clause = "AND interval_s = ? "
        outer_clause = "AND s.interval_s = ? "
        params.append(interval)
    params.append(camera)
    if interval is not None:
        params.append(interval)
    rows_ = conn.execute(
        f"""
        SELECT s.* FROM scrub_sheets s
        JOIN (
            SELECT camera, interval_s, start_ts, MAX(count) AS max_count
            FROM scrub_sheets
            WHERE camera = ? AND start_ts < ? AND (start_ts + cols * rows * interval_s) > ?
            {sub_clause}
            GROUP BY camera, interval_s, start_ts
        ) latest
        ON s.camera = latest.camera AND s.interval_s = latest.interval_s
           AND s.start_ts = latest.start_ts AND s.count = latest.max_count
        WHERE s.camera = ?
        {outer_clause}
        ORDER BY s.start_ts
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows_]


def get_scrub_sheet(
    conn: sqlite3.Connection, camera: str, start_ts: float, interval_s: float, count: int
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM scrub_sheets WHERE camera = ? AND start_ts = ? AND interval_s = ? "
        "AND count = ?",
        (camera, start_ts, interval_s, count),
    ).fetchone()
    return dict(row) if row else None


def delete_scrub_sheets_before(
    camera: str | None, cutoff: float, conn: sqlite3.Connection
) -> list[str]:
    """Delete sheet rows ending before `cutoff`, returning their on-disk paths
    so the caller can unlink the files too (mirrors wildlife.py's
    mtime-bounded eviction, but keyed on content time here)."""
    if camera is None:
        rows = conn.execute(
            "SELECT path FROM scrub_sheets WHERE (start_ts + cols * rows * interval_s) < ?",
            (cutoff,),
        ).fetchall()
        conn.execute(
            "DELETE FROM scrub_sheets WHERE (start_ts + cols * rows * interval_s) < ?", (cutoff,)
        )
    else:
        rows = conn.execute(
            "SELECT path FROM scrub_sheets WHERE camera = ? AND "
            "(start_ts + cols * rows * interval_s) < ?",
            (camera, cutoff),
        ).fetchall()
        conn.execute(
            "DELETE FROM scrub_sheets WHERE camera = ? AND "
            "(start_ts + cols * rows * interval_s) < ?",
            (camera, cutoff),
        )
    return [r["path"] for r in rows]


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile. `p` in [0, 100]. NaN on empty input."""
    if not values:
        return float("nan")
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    k = max(0, min(len(s) - 1, int(round((p / 100) * (len(s) - 1)))))
    return s[k]
