---
title: "Links into Elsinore"
banner:
  content: "Design note: written alongside the code and may lag behind it. The <a href=\"/marcellus/guide/welcome/\">guide</a> describes current behavior."
---

Elsinore (the iPhone, iPad and Mac app) opens "smart links" at a camera moment, an event,
or a time range. Anything that knows a camera and a time can build one: no app or server
call is needed. In this repository use `marcellus.elsinore_links.elsinore_link()`.

## Two forms, the same parameters

- **Web (preferred):** `https://helicopterrun.github.io/Elsinore/go#v=1&k=m&c=gate-face&t=1796551200`.
  A universal link: on a device with Elsinore it opens the app directly; elsewhere it shows
  a page with an "Open in Elsinore" button. The parameters sit in the fragment (after `#`),
  so they never reach the web host.
- **App:** `elsinore://go?v=1&k=m&c=gate-face&t=1796551200`. Works only where the app is installed.

| Key | Meaning | Rule |
|---|---|---|
| `v` | version | `1`. A newer number makes the app ask to be updated. |
| `k` | kind | `m` moment, `e` event, `r` range |
| `c` | camera | Frigate's camera **id**, not its display name: `^[A-Za-z0-9_-]{1,64}$` |
| `t` | start | Unix seconds, 0.1 s precision, after 2015-01-01; a future time is clamped to now |
| `e` | end | Event: optional. Range: required, after `t`, capped at `t + 3600`. |
| `id` | Frigate event id | Event only, optional: `^[A-Za-z0-9._-]{1,64}$` |

A link may be at most 512 characters. The app rejects a malformed link rather than guessing.

## Examples

```
moment  https://helicopterrun.github.io/Elsinore/go#v=1&k=m&c=gate-face&t=1796551200
event   https://helicopterrun.github.io/Elsinore/go#v=1&k=e&c=alley-wide&t=1796551200&e=1796551245&id=1796551200.123456-abc123
range   https://helicopterrun.github.io/Elsinore/go#v=1&k=r&c=street&t=1796551200&e=1796551500
```

```python
from marcellus.elsinore_links import elsinore_link

elsinore_link("gate-face", 1796551200)                                  # moment
elsinore_link("alley-wide", start, end=end, event_id=event["id"])       # event
elsinore_link("street", start, end=start + 300)                         # range
```

## Behaviour to expect

- **No server in the link.** The app opens it against the server it is signed in to. A
  camera that server doesn't have reads "this link is for a different server".
- **Prefer an event link with its id** when there is one: the app lands on that event
  rather than on a bare time.
- **Unlock.** Opening a link currently needs Elsinore Unlock. Without it the app opens
  Search instead. Free opening limited to the linked stretch is planned.
- The older `elsinore://scrub/<camera>?t=<epoch>` form still works, but it carries no
  event or range and has no web form.
