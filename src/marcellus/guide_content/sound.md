---
title: Sound
section: encounters
order: 6
routes: ["/sound"]
config: []
---

The Sound page plays the recordings from an
[external wildlife camera](/guide/external-sources) and shows each one as a
spectrogram. It needs a source that has a microphone; with external sources
off the page says so and links here.

Nothing is stored by Marcellus. Recordings are fetched from the device when
you open them, and the spectrograms are drawn in your browser. Close the tab
and nothing is left behind on the server.

## What the page does

- **Recent sightings** with a recording are listed newest first, grouped by
  day. Pick one to see its spectrogram and play it.
- **Boost** raises the volume so the loudest moment sits just under full
  scale. The raw recordings are quiet; the boost is only in your browser and
  never changes the recording.
- **Max frequency** crops the picture to 4, 8, 12 or 20 kHz. Most animal calls
  sit low; the high bands are mostly hiss.
- **Hear around this** plays the minute before the sighting and the minute
  after it, from the continuous history, when that is switched on.
- The sightings lightbox on the [Encounters](/encounters) page shows the same
  spectrogram under the video. The part outside the clip is dimmed, and
  clicking inside the clip seeks the video.

A recording starts some seconds before the camera was triggered, so you can
hear what set it off. Its time axis counts seconds from the start of the
recording; the history below shows clock times, good to about a second.

## Reading a spectrogram

Time runs left to right and pitch from bottom (low) to top (high). Brightness
is loudness. A steady horizontal line is a tone that does not change; a
rising or falling streak is a call or a chirp; a wide vertical smear is a
click, a knock or a footstep. Colours are scaled for each recording on its
own, so brightness cannot be compared between two recordings.

**Hum lines.** The device filters known machine tones out of the video's
sound, but the raw recording still has them. Turn on
**Hum lines** to draw thin guide lines at them, so you can tell a motor from
an animal. They are labelled in the legend, not on each line.

## The last 48 hours

The device keeps a continuous recording for 48 hours, including the long
stretches between sightings. The **Last 48 hours** bar shows what was
recorded, with gaps where it was not, and marks where sightings happened.
Click to choose a window of 1, 2, 5 or 10 minutes and use the earlier and
later buttons to move along it.

The camera also keeps a small loudness summary of that history (low, mid and high
bands, per time step), which Marcellus relays at `/v1/sources/{source_id}/audio/activity`
so an app can mark sounds that never set off the camera. It needs a camera software
update and follows the same rules as the history.

This is **off by default** and **only served on your home network**:

- Turn it on per source with `mic_history: true` (see
  [External event sources](/guide/external-sources)). Until then the page
  says it is off and names the setting.
- A request that does not come from a loopback, private or link-local
  address, or that a proxy or tunnel says came from somewhere else, is
  refused. Marcellus cannot tell a proxy on your own network that adds no
  forwarding header from a person at home, so keep any such proxy from
  forwarding to this page.
- The history still contains the sound of people whose sighting audio the
  device dropped. The device deletes a person's recording once it has
  classified them, but the continuous history keeps everything for 48 hours.
  That is why it is a separate switch from the sighting recordings.

If the device is not answering, the page says the camera is not answering
rather than showing an empty bar.

## When a recording will not play

- **"The camera has already deleted this recording"**: the device prunes
  media after a while (empty events after about a week). The sighting stays in
  Marcellus; the sound is gone.
- **No recording at all**: person sightings lose their audio once classified,
  and a recording only appears once a sighting is final.
- **The camera could not be reached**: try again when it is back.
