---
title: What leaves your network
section: getting-started
order: 6
config: []
---

Marcellus runs on your own hardware and keeps its data there. This page lists
exactly what it sends elsewhere, taken from the code, so you can decide
whether you are comfortable with it. It is accurate for the version of the
code this guide ships with.

**Short version:** with push notifications off (the default), Marcellus makes
no connections outside your own network that you did not configure. With push
on, one outside service sees a small amount of alert text and routing
information, described below. Video, snapshots, face data and the database
never leave your server.

## Who sees what when push is on

An alert travels like this:

1. Frigate reports an event over MQTT.
2. Marcellus decides whether it is worth an alert.
3. Marcellus posts the finished alert to the **push relay**, a small
   Cloudflare Worker run by the app's developer.
4. The relay forwards it, unchanged, to Apple's push service (APNs), which
   delivers it to your phone.

The relay exists because Apple only lets the developer team that owns the
app sign push messages. It is the only third party Marcellus talks to on your
behalf (Apple is behind it). The relay's source is public at
`github.com/helicopterrun/elsinore-push-relay`; it states that it forwards the
alert in flight and does not store or log the message body. That is a claim
about the relay, not something this repository can prove, which is why you can
run your own (see below).

### The relay receives

Every request carries the phone's **APNs device token** and its APNs
environment (`production` or `sandbox`), an `apns-collapse-id` (the alert's
card key, below), and a credential: the install's own relay credential as an
`Authorization: Bearer` header, plus `push.relay_key` as an `x-relay-key` header
if you set one. The rest depends on the kind of alert. For each, these are all the
fields (see `push/delivery.py`, `push/live_activities.py`,
`push/doorbell.py`):

**Alert banner (a "card")**

- `title`, `subtitle` and `body` text, for example "Person near the
  Charger", "Alley → Parking Area → Charger" and "Running toward the house ·
  40 s". These contain Frigate's object labels, a delivery brand when Frigate
  recognised one (Amazon, UPS, FedEx, USPS, DHL), your zone display names and
  the place phrases you configured, sometimes a camera name, how long, and
  short status words such as "walking toward the house", "at night", "arrived
  by car" or a rounded distance in feet.
- `camera`, `zone_name`, `subject_kind`, `place_class` (Public, Grounds,
  Entrances or Restricted), `level`, `mutation` (created, escalated,
  resolved and so on), and `glyph` (an icon id).
- `card_key`: built from the camera name, the subject kind and Frigate's
  internal track id for the object.
- `event_id` and `label`: Frigate's event id for the object the alert is about
  (the same kind of id as in `card_key`) and its Frigate label, such as
  `person` or `car`, so the app can show that event as soon as you open the
  alert. Left out when the sidecar does not know them. Never a name, a handle
  or a face number: a recognized person's alert carries the same fields as
  anyone else's.
- Timestamps, a sound name, and an interruption level.
- `media`: a URL of the form `<push.external_base_url>/v1/push/thumbnail/<handle>`.
  This is a link to **your** server, not a picture. The relay (and Apple) see
  the address you set in `external_base_url`. If you leave it empty (the
  default), `media` is left out entirely.
- When an object crossed several cameras: `encounter_id` and the ordered list
  of camera names (`cameras_path`).

**Live Activity (the Lock Screen widget)**

The `content-state` contains: `level`, `mutation`, `glyph`, `primary` and
`secondary` (the same title and body text as above), `elapsed_seconds`,
`deep_link_card_key`, `thumbnail_handle` (the same opaque handle as in the
`media` URL), `thumbnail_revision`, `state_since_ts`, `story_started_ts`,
`camera`, `extra_stories`, `cameras_path`, `encounter_id`, and three
optional drawing aids:

- `motion`: a heading word (approaching, leaving, passing, stationary) and
  optionally a speed word.
- `zones`: up to five zone display names and which one the object is in.
- `path`: up to 30 `[x, y]` points, each rounded to two decimals and
  expressed as a fraction of the camera frame (0 to 1). It is the object's
  recent trail inside one camera's picture. It is not a map position and
  carries no timestamps, and it is only a few dozen numbers.

A Live Activity start also carries `attributes`: `card_key`, `family`,
`camera` and `track_id`.

**Doorbell ring (only if you set up UniFi Protect)**

Title "Someone's at the door", a body of the camera name and the local time,
the camera name, the Protect event id, a `media` URL as above, and the labels
of the quick-reply options you configured.

**Test push**

Only the device token and environment. The relay supplies fixed text itself.

### Do people's names reach alerts?

No. The code that writes alert text is `push/wording.py`. Its docstring
states "Never takes an identity". It reads Frigate's object labels and the
review's sub-labels, but it keeps only sub-labels that are delivery brands
(`brands_of`, matched against a fixed list: Amazon, UPS, FedEx, USPS and DHL).
A face name that Frigate puts in the same sub-label list is dropped before
any text is built, and a test checks this. When a face is recognised
(`handle_recognition_event` in `push/delivery_wire.py`) the alert may be
downgraded to a quieter level, but the words are built the same way and so
are identical to an unrecognised person's. Recognised-person names appear on
the Encounters pages and the Identities pages of your own server, never in a
push.

The camera and zone names are your own labels, and can be personal (for
example a zone you named after a room). Rename them if you do not want them
passing through the relay.

### What the relay never receives

- Video, recordings, snapshot or thumbnail **image bytes**. The phone fetches
  the thumbnail itself from your server using the `media` URL or handle, so
  the image goes from your server to your phone and nowhere else. (This
  requires the phone to be able to reach `external_base_url`.)
- Face crops, face embeddings, names or identity numbers.
- Your Frigate address, Frigate credentials, or anything from the database.
- Your sidecar or Frigate login. The phone's sign-in goes to your server only.

## Everything else Marcellus connects to

All of these are addresses **you** configure, on your network unless you point
them elsewhere:

- **Frigate** (`frigate.base_url`, `frigate.proxy_base_url`) for events,
  snapshots and the authenticated proxy.
- **Frigate's MQTT broker** (`push.mqtt_host`), for events when push is on.
- **UniFi Protect console** (`unifi_protect.console_url`), only if enabled.
- **External sources**, such as a wildlife camera on your network
  (`external_sources`), only if enabled.
- **The push relay** (`push.relay_base_url`), only when push is enabled and
  `push.transport` is `relay`, or `auto` (the default) once a device has
  supplied a relay credential or `relay_key` is set.
- **Model download for face recognition.** If you install the `enrich` extra,
  the face-model library (insightface) downloads its model pack, roughly
  300 MB, the first time into `face_enrich.model_dir`. After that it works
  offline. This is the library's behaviour; Marcellus has no download code of
  its own.

Marcellus has **no telemetry, analytics, crash reporting or update check**.
A search of the source finds no code that contacts any other host, and the
web pages load no scripts, fonts or images from other sites. Updating is
something you do yourself. The login page and the Inbox page contain ordinary
links to GitHub and to Frigate's websites, which your browser only follows if
you click them.

## Microphone history

If you use an external wildlife camera with a microphone, Marcellus can
relay the device's recordings. A sighting's own recording is served like its
video. The device's continuous history, which also holds the sound between
events, is off by default (`mic_history`) and is only served to callers on
your home network. It still contains the sound of people whose sighting audio
the device drops. Marcellus stores none of it: each listen is a fresh request
to the device. See [Sound](/guide/sound).

## Running with push off

Push is off by default. Leave `push.enabled: false` and Marcellus never
contacts the relay or Apple, and runs fine without them: scrub, triage,
encounters, People and the web pages do not depend on push.

If you want to try the push features without sending anything outside,
set `push.enabled: true` and `push.transport: mock`. Alerts are then built and
logged but never sent anywhere. (The default, `auto`, sends nothing until a
device supplies a relay credential, so choose `mock` to guarantee it.)

## Running your own relay

The relay is a small open-source Cloudflare Worker. Because Apple ties push
signing to the team that owns the app, a relay can only deliver to an app
built by that same team, so this is mainly for forks of the app. Point
`push.relay_base_url` at your own deployment and set `push.relay_key` to the
`RELAY_KEY` secret you chose there; `push.transport: auto` then uses it.
