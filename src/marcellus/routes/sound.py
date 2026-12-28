"""`/sound`: listen to sightings and browse the device's microphone history
as spectrograms (guide_content's `sound.md`).

The page is a shell. Spectrograms are computed in the browser from the JSON
and media routes in `routes/sources.py`; nothing is cached or stored here.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from marcellus.routes._deps import templates_of as _templates

router = APIRouter(tags=["sound"])


@router.get("/sound", response_class=HTMLResponse)
def sound_page(request: Request) -> Any:
    service = getattr(request.app.state, "external_sources", None)
    sources = (
        [{"id": sid, "name": name} for sid, name in service.source_names().items()]
        if service is not None
        else []
    )
    return _templates(request).TemplateResponse(
        request,
        "sound.html",
        {"enabled": service is not None, "sources": sources, "active_page": "sound"},
    )
