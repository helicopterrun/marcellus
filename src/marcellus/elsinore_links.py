"""Links that open the Elsinore app at a camera moment, an event, or a time range.

Elsinore calls these "smart links". They carry no server information: the app opens them
against whichever server it is signed in to (a camera it doesn't have reads "this link is
for a different server"). See docs/elsinore-links.md for the format; Elsinore's own
definition is Shared/SmartLink.swift in the app repository.
"""

from __future__ import annotations

import re
from typing import Literal
from urllib.parse import urlencode

WEB_BASE = "https://helicopterrun.github.io/Elsinore/go"
APP_BASE = "elsinore://go"
VERSION = 1
MAX_RANGE_S = 3600.0
EARLIEST_S = 1_420_070_400.0  # 2015-01-01 UTC; the app rejects anything earlier
MAX_URL_LENGTH = 512

_CAMERA = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_EVENT_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

Kind = Literal["m", "e", "r"]


def _seconds(value: float) -> str:
    """Epoch seconds at the app's 0.1 s precision, without a trailing '.0'."""
    text = f"{round(value, 1):.1f}"
    return text[:-2] if text.endswith(".0") else text


def elsinore_link(
    camera: str,
    start: float,
    end: float | None = None,
    event_id: str | None = None,
    kind: Kind | None = None,
    web: bool = True,
) -> str:
    """Build a link Elsinore opens at `camera` from `start` (Unix seconds).

    kind defaults to "e" (event) when `event_id` is given, "r" (range) when `end` is,
    else "m" (moment). `camera` must be Frigate's camera id, not its display name.
    A range is capped at one hour, as the app caps it. `web=True` gives the universal
    link (opens the app if installed, else a landing page); `web=False` the app scheme.
    """
    if not _CAMERA.match(camera):
        raise ValueError(f"camera must be a Frigate camera id ([A-Za-z0-9_-], 1-64): {camera!r}")
    if not start > EARLIEST_S:
        raise ValueError("start must be Unix seconds after 2015-01-01")
    resolved: Kind = kind or ("e" if event_id else "r" if end is not None else "m")
    params: dict[str, str] = {"v": str(VERSION), "k": resolved, "c": camera, "t": _seconds(start)}
    if resolved == "r":
        if end is None or not end > start:
            raise ValueError("a range needs an end after its start")
        params["e"] = _seconds(min(end, start + MAX_RANGE_S))
    elif resolved == "e":
        if end is not None and end > start:
            params["e"] = _seconds(end)
        if event_id is not None:
            if not _EVENT_ID.match(event_id):
                raise ValueError(f"event id must match [A-Za-z0-9._-], 1-64: {event_id!r}")
            params["id"] = event_id
    query = urlencode(params)
    url = f"{WEB_BASE}#{query}" if web else f"{APP_BASE}?{query}"
    if len(url) > MAX_URL_LENGTH:
        raise ValueError("link longer than the app accepts")
    return url
