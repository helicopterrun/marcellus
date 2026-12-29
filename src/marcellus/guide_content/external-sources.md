---
title: External event sources
section: encounters
order: 5
routes: ["/v1/sightings", "/v1/sources/{source_id}/audio", "/v1/sources/{source_id}/audio/history", "/v1/sources/{source_id}/audio/activity", "/v1/sources/{source_id}/audio/quality", "/v1/sources/{source_id}/audio/quality/hourly", "/v1/sources/{source_id}/sightings/{key}/audio/{stream}", "/v1/sources/{source_id}/sightings/{key}", "/v1/sources/{source_id}/sightings/{key}/poster", "/v1/sources/{source_id}/sightings/{key}/stills/{stream}/{index}", "/v1/sources/{source_id}/sightings/{key}/clip/{stream}"]
config: ["external_sources"]
---

Not every camera is a Frigate camera. External sources are non-Frigate
devices whose events Marcellus ingests, journals and serves, so the app has
one place to ask. The first (and so far only) kind is `bernardo`: a Raspberry
Pi wildlife camera ([github.com/helicopterrun/wildlife-cam](https://github.com/helicopterrun/wildlife-cam))
with an IR/NoIR camera (`cam`), a colour camera (`cam2`), clips with audio,
and MegaDetector classification.

Off by default (`enabled`), with its own switch independent of `push.enabled`.

## How it works

- **MQTT is the live trigger.** The device publishes `<base>/availability`,
  `<base>/state`, `<base>/event` and `<base>/alert` on the same broker Frigate
  uses. A message only tells Marcellus *something happened*.
- **HTTP polling is the record and the safety net.** Marcellus fetches the
  device API for the authoritative sighting, and polls every
  `poll_interval_s` so a missed MQTT message costs a minute, not a sighting.
- **The sighting journal** lives in the Marcellus database; rows are pruned
  after `retention_days`.
- **Media is relayed** through Marcellus (poster, stills per stream, clips
  with `Range`), so clients never contact the device and never learn its URL.
- **Separate MQTT client.** This pipeline's client is not push's, so a source
  can never take push down. `mqtt_client_id` must differ from
  `push.mqtt_client_id` (two clients with one id kick each other off the
  broker in a loop; config validation refuses it). Broker settings left unset
  inherit `push.mqtt_*`.

## Setup

1. On the device, open **Settings → MQTT** and point it at the broker
   Frigate uses. A dedicated broker user for the device is recommended, so it
   can be revoked without touching Frigate or Marcellus.
2. Note the device's API origin (e.g. `http://192.0.2.37:8000`) and its MQTT
   base topic (default `bernardo`).
3. Add the source to the config and restart the sidecar:

   ```yaml
   external_sources:
     enabled: true
     sources:
       - id: bernardo
         base_url: "http://192.0.2.37:8000"
   ```

   Marcellus is read-only against the device and never needs its write token.
4. Check `/healthz` for a `source:bernardo` check, and the
   [Encounters](/encounters) page for the **Wildlife camera** section of
   recent sightings.

## Configuration: `external_sources`

- `enabled` -- default `false`; turns the whole subsystem (MQTT client, pollers, journal, routes' data) on or off.
- `mqtt_enabled` -- default `true`; when `false`, sources are polled over HTTP only (slower, no live trigger).
- `mqtt_host` -- broker host; unset inherits `push.mqtt_host`.
- `mqtt_port` -- broker port; unset inherits `push.mqtt_port`.
- `mqtt_username` -- broker user; unset inherits `push.mqtt_username`.
- `mqtt_password` -- broker password; unset inherits `push.mqtt_password`. Env-overridable (`MARCELLUS_EXTERNAL_SOURCES__MQTT_PASSWORD`), never logged.
- `mqtt_client_id` -- default `marcellus-sources`; must differ from `push.mqtt_client_id`.
- `poll_interval_s` -- default `60.0`, minimum 10; seconds between HTTP polls per source.
- `backfill_limit` -- default `200` (0..2000); rows fetched per source on startup to backfill the journal.
- `retention_days` -- default `30`; journal rows older than this are pruned. Upstream media may be gone sooner (Bernardo keeps ~14 days).
- `state_stale_s` -- default `180.0`, minimum 30; with no retained `state` message for this long a source's health is `stale`.
- `sources` -- default empty list; the devices to ingest, configured as below. Ids must be unique.

## Configuration: `external_sources.sources[]`

- `kind` -- default `bernardo`; the adapter to use (the only kind today).
- `id` -- required; lowercase letters, digits and `_`, starting with a letter, max 32. It is the journal key, the `{source_id}` URL segment and the `source:<id>` health name. Never rename once set.
- `name` -- default `Wildlife camera`; the display name shown in the app.
- `enabled` -- default `true`; set `false` to keep the entry but stop ingesting and serving it.
- `base_url` -- required; the device API origin, e.g. `http://192.0.2.37:8000`.
- `mqtt_base_topic` -- default `bernardo`; the device's MQTT base topic (its own Settings → MQTT page).
- `poll_limit` -- default `50` (1..500); rows fetched per poll, newest first.
- `max_connections` -- default `4` (1..16); concurrent upstream connections for polling plus media relay. The Pi is small; keep this low.
- `request_timeout_s` -- default `10.0`; per-request timeout to the device.
- `mic_history` -- default `false`; serve the device's continuous microphone history (the last 48 hours of everything it heard) to callers on the home network. See [Sound](/guide/sound) for what that includes and why it is off.
- `settle_after_s` -- default `900.0`, minimum 60; a sighting still unclassified this long after it started is settled as-is (Bernardo classifies about 45 s after an event finalises and silently gives up on events that never finish).

## API

- `GET /v1/sightings` -- query `source`, `subject`, `since`, `before`, `limit`; returns `{sightings, next_before}` (pass `next_before` as `before` for the next page). `subject` takes a comma-separated list (`subject=animal,unknown`); any value outside `animal`, `person`, `vehicle`, `none`, `unknown` is a 400 `bad_subject`. A single value behaves as before.
- Every sighting (list and detail) carries `source_name`, `title`, `tag` and `has_audio` alongside the original summary fields. `title` is `"<who> · <source_name>"` built like an encounter title, e.g. `Animal · Wildlife camera`; with no labels, subject `unknown` reads `Activity` and `none` reads `Nothing`. `tag` is `notable` for `animal` and `unknown`, `background` for `person`, `vehicle` and `none`. `has_audio` is true when any stream has audio. `source_name` moved from detail-only to the summary; the detail still includes it.
- `GET /v1/sources/{source_id}/sightings/{key}` -- one sighting.
- Media: `.../poster`, `.../stills/{stream}/{index}` and `.../clip/{stream}` (Range supported) under the same prefix.
- Sound. A sighting and each of its streams carry `audio_url`, which points at the raw microphone recording (`.../audio/{stream}`, Range supported, never cached) and is null until the sighting is final, because the device deletes the recording of a person once it has classified them. Each stream also carries `audio_offset_s`: its recording starts that many seconds before that same stream's clip, so `audio_time = clip_time + audio_offset_s`. A sighting's own `audio_url` is for the stream whose recording is best to listen to, which is not always the stream `clip_url` plays, so take both from one stream to line sound up with video. A sighting's `start` is the trigger, not the start of the recording. `has_audio` still means the clip itself has sound.
- `GET /v1/sources/{source_id}/audio` -- `{source, source_name, history, hum}`. `history` is `{available, reason, start, end, ranges, max_s, activity, quality, bit_depth, chain, changes}`: `reason` is null when available, otherwise `off` (`mic_history` is false), `lan_only` (the caller is not on the home network), `unsupported` or `unavailable` (the device is not answering). `ranges` lists the stretches actually recorded; `max_s` is the longest cut. `hum` lists the device's known machine tones as `{hz, width_hz}` (plus or minus). Always 200 for a known source.
- `GET /v1/sources/{source_id}/audio/history?start=<epoch>&seconds=<1..600>` -- one FLAC cut (default 60 s). Time the device was not recording is silence, so the time in the file is `epoch - X-Audio-Start`; `X-Audio-Missing-S` says how much of it was silence. Refusals: 403 `mic_history_off`, 403 `mic_history_lan_only`, 404 `no_audio_history`, 404 `unknown_source`, 404 `media_gone` (nothing was recorded then). Marcellus asks the device for one cut at a time per source, and ignores any `Range` header.
- `activity` (in `history`) is true when `/audio/activity` can be asked: the history is available to this caller and the device has the summary. It is decided by one small request to the device, remembered for 10 minutes (2 minutes when the device said no, so a freshly deployed device shows up soon); it is not asked for a caller who cannot have the history, and a device that does not answer reads false without being remembered.
- `quality` (in `history`) is true when `/audio/quality` can be asked, decided and remembered exactly like `activity` (one small request for the last day, hourly). `bit_depth` is the bit depth of the newest sound (24 or 16), or null. `chain` says what was done to the recording over each time range, `[{start, end, chain, codec, bit_depth, highpass_hz, digital_gain_db, limiter, gain_db}]`: `chain` is `raw` or `legacy`, `codec` `flac` or `aac`, `gain_db` the analog gain in force, and a new entry starts whenever anything changes. `changes` lists where processing switched, `[{ts, from, to, level_offset_db}]`: values before `ts` were left as they were, so to draw one series add `level_offset_db` to them. A device that sends none of these reads `bit_depth` null and empty lists; malformed entries are dropped. Here the times are named `start`/`end`, like `ranges`.
- `GET /v1/sources/{source_id}/audio/activity?start=<epoch>&end=<epoch>&step=<10|60|300>` -- how loud the microphone was over time, so a sound that never set off the camera still leaves a mark. The device summarises each 10 s of recording once; this relays it, same fields: `{start_ts, step_s, bands: [{name, lo_hz, hi_hz}], level: {band: [dBFS or null]}, peak: {band: [dBFS or null]}, pending, server_ts}`. Bands are `low` 100-1000 Hz, `mid` 1000-4000, `high` 4000-10000 and `all` 100-20000. Entry `i` of every array covers `[start_ts + i*step_s, start_ts + (i+1)*step_s)`; `start_ts` is `start` rounded down to a multiple of `step_s`. Values are dBFS (a full-scale sine is 0 dB, digital silence -120): `level` is the RMS over the step, `peak` the loudest 100 ms in it. `null` means nothing was recorded there, or it is not summarised yet; `pending` counts the not-yet-summarised segments in range (a freshly deployed device backfills newest first). `start` and `end` default to the whole history, which is capped to the device's `mic_history` window; `step` defaults to 60. Same access as the history cut (403 `mic_history_off`, 403 `mic_history_lan_only`, 404 `no_audio_history`, 404 `unknown_source`), plus 422 `bad_step` / `bad_start` / `bad_end` / `bad_range`, 404 `no_audio_activity` (the device is older than the summary: treat it as not offered) and 502 `{"error": "upstream_unavailable"}` (the device did not answer within 5 s or sent something unusable). Never cached.
- `/audio/activity` also returns `chain` and `changes` (same entries as above, for the asked range), with this response's own naming: chain entries use `start_ts`/`end_ts`. To draw one series, add `level_offset_db` to the values before a change's `ts`. Empty lists when the device sends none.
- `GET /v1/sources/{source_id}/audio/quality?start=<epoch>&end=<epoch>` -- how well the microphone recorded: `{segments: [{start_ts, seconds, samples, bit_depth, clipped, peak_dbfs, lost_s, overruns, gain_db, clock_offset_ms, clock_synced}], clock_ppm, totals, server_ts}`. `clipped` is null for audio recorded before the device counted clipping; `clock_offset_ms`, `clock_synced` and `clock_ppm` are null when the device has no clock reading; `totals` is an object of sums over the range whose keys are the device's own (finite numbers only). The range defaults to the last hour and may not exceed 6 hours. Same access as the history cut, plus 422 `bad_start` / `bad_end` / `bad_range` / `range_too_long`, 404 `no_audio_quality` (the device is older than the records: treat it as not offered) and 502 `{"error": "upstream_unavailable"}`. Never cached.
- `GET /v1/sources/{source_id}/audio/quality/hourly?days=<1..30>` (default 7) -- the same, one entry per hour: `{hours: [{hour_ts, segments, clipped, clipped_segments, peak_dbfs, lost_s, overruns, gain_db, clock_ppm}]}`. Same access and errors (422 `bad_days`).

Media errors are explicit: `media_gone` (404) means the device already pruned
the file; `upstream_unavailable` (502) means the device could not be reached
right now. Journal rows survive a `media_gone`.

## Health and capabilities

`/healthz` gains a `source:<id>` check per source with state `starting`,
`ok`, `offline`, `unreachable`, `stale`, `alert` or `disabled`. A source
**never** makes `/healthz` fail: a flaky wildlife camera must not look like a
sick sidecar.

`alert` means a condition the source says still holds, such as low disk. Bernardo
also sends notices it never clears, `degraded_event` and `watchdog_restart`.
Those don't change the state: `source:<id>:notices` lists them for 24 hours.

`/v1/capabilities` gains `external_sources: {enabled, sources: [{id, kind,
name, enabled, healthy, subjects, media, audio_history}]}` so the app only shows the
Wildlife camera section when a source is actually there. `audio_history` says `mic_history` is on for that source; it says nothing about whether the caller is on the home network.
