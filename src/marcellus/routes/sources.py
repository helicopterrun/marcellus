"""External event sources (Bernardo wildlife camera, ...): the `/v1` JSON
read surface for sightings plus the media relay routes.

Upstream media paths live only in the journal. Clients address media by
(kind, stream, index) and these routes resolve that against the stored
sighting via `media_upstream_path`; an upstream path never appears in any
JSON body. The service object (`app.state.external_sources`) is absent when
the feature is disabled."""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from starlette.responses import JSONResponse, Response

from marcellus import db
from marcellus.encounters.linker import KNOWN_LABELS
from marcellus.encounters.notability import TAG_BACKGROUND, TAG_NOTABLE
from marcellus.encounters.title import who
from marcellus.errors import error_detail
from marcellus.external import store
from marcellus.external.types import (
    SUBJECTS,
    AudioActivity,
    AudioCoverage,
    AudioQuality,
    AudioQualityHourly,
    ChainChange,
    ChainEntry,
    HumLine,
    MediaRef,
    Sighting,
    media_upstream_path,
)
from marcellus.lan import is_lan_request
from marcellus.models.wire import (
    AudioActivityResponse,
    AudioQualityHourlyResponse,
    AudioQualityResponse,
    SightingDetail,
    SightingsResponse,
    SourceAudioResponse,
)
from marcellus.wildlife import sightings

logger = logging.getLogger(__name__)

v1_router = APIRouter(prefix="/v1", tags=["v1"])


class _Service(Protocol):
    db_path: str

    def source_name(self, source_id: str) -> str | None: ...

    async def relay_media(
        self, source_id: str, upstream_path: str, headers: Mapping[str, str]
    ) -> Response: ...


class _AudioSource(Protocol):
    mic_history: bool


def _service(request: Request) -> _Service:
    service: _Service | None = getattr(request.app.state, "external_sources", None)
    if service is None:
        raise HTTPException(
            404,
            error_detail("external_sources_disabled", "External sources are not enabled."),
        )
    return service


def _q(segment: str) -> str:
    return quote(segment, safe="")


def _detail_url(s: Sighting) -> str:
    return f"/v1/sources/{_q(s.source_id)}/sightings/{_q(s.native_key)}"


#: Sources classify with family words ("animal", "vehicle") as well as
#: specific labels, so those count as known labels when building titles.
_TITLE_LABELS = KNOWN_LABELS | {"animal", "vehicle"}
_NOTABLE_SUBJECTS = frozenset({"animal", "unknown"})


def sighting_tag(s: Sighting) -> str:
    """animal and unknown are worth a look; person, vehicle and none are not."""
    return TAG_NOTABLE if s.subject in _NOTABLE_SUBJECTS else TAG_BACKGROUND


#: A species names the sighting (title, `species.named`) from this rolled-up score.
SPECIES_NAME_MIN_SCORE = sightings.NAME_MIN_SCORE


def species_name(s: Sighting) -> str | None:
    """The species label worth naming the sighting by, if SpeciesNet was sure."""
    sp = s.species
    if not sp or sp.get("verdict") != "animal" or not sp.get("label"):
        return None
    if float(sp.get("score") or 0.0) < SPECIES_NAME_MIN_SCORE:
        return None
    return str(sp["label"])


def species_wire(s: Sighting, *, boxes: bool = False) -> dict[str, Any] | None:
    sp = s.species
    if not sp:
        return None
    out = {
        k: sp.get(k)
        for k in ("verdict", "label", "score", "common_name", "common_score", "model")
    }
    out["candidates"] = list(sp.get("candidates") or [])
    out["top_classes"] = list(sp.get("top_classes") or [])
    out["named"] = species_name(s) is not None
    if boxes:
        out["boxes"] = list(sp.get("boxes") or [])
    return out


def sighting_title(s: Sighting, source_name: str) -> str:
    """"{who} · {source_name}", built like an encounter title."""
    named = species_name(s)
    if named is not None:
        return f"{who([named], (), _TITLE_LABELS | {named})} · {source_name}"
    if not s.labels and s.subject == "none":
        who_part = "Nothing"
    else:
        labels = list(s.labels) or ([] if s.subject == "unknown" else [s.subject])
        who_part = who(labels, (), _TITLE_LABELS)
    return f"{who_part} · {source_name}"


def _audio_url(s: Sighting, stream: Any) -> str | None:
    """The recording's URL, only once the sighting is final: a person event
    loses its audio when the device classifies it, so a recording offered
    before that could be taken back."""
    if stream is None or not stream.audio or not s.final:
        return None
    return _detail_url(s) + f"/audio/{_q(stream.name)}"


def sighting_summary(s: Sighting, source_name: str) -> dict[str, Any]:
    base = _detail_url(s)
    clip_stream = s.preferred_clip_stream()
    audio_stream = s.stream(s.audio_stream) if s.audio_stream else None
    return {
        "id": s.wire_id,
        "source": s.source_id,
        "source_name": source_name,
        "title": sighting_title(s, source_name),
        "tag": sighting_tag(s),
        "has_audio": any(st.has_audio for st in s.streams),
        "key": s.native_key,
        "start": s.start,
        "end": s.end,
        "status": s.status,
        "final": s.final,
        "subject": s.subject,
        "subject_conf": s.subject_conf,
        "labels": list(s.labels),
        "trigger": s.trigger,
        "is_dark": s.is_dark,
        "species": species_wire(s),
        "poster_url": base + "/poster" if s.poster else None,
        "clip_url": base + f"/clip/{_q(clip_stream.name)}" if clip_stream else None,
        "detail_url": base,
        "audio_url": _audio_url(s, audio_stream),
    }


def sighting_detail(s: Sighting, source_name: str) -> dict[str, Any]:
    base = _detail_url(s)
    still_urls: dict[str, str] = {}
    streams: list[dict[str, Any]] = []
    for st in s.streams:
        urls = []
        for i, path in enumerate(st.stills):
            url = base + f"/stills/{_q(st.name)}/{i}"
            urls.append(url)
            still_urls.setdefault(path, url)
        streams.append(
            {
                "name": st.name,
                "role": st.role,
                "stills": urls,
                "clip_url": base + f"/clip/{_q(st.name)}" if st.clip else None,
                "has_audio": st.has_audio,
                "audio_url": _audio_url(s, st),
                "audio_offset_s": st.audio_offset_s,
            }
        )
    boxes = [
        {
            "label": b.label,
            "conf": b.conf,
            "box": list(b.box),
            "still_url": still_urls.get(b.still) if b.still else None,
        }
        for b in s.boxes
    ]
    out = sighting_summary(s, source_name)
    out.update(
        {
            "model": s.model,
            "streams": streams,
            "boxes": boxes,
            "species": species_wire(s, boxes=True),
        }
    )
    return out


_STREAM_LABELS = {"color": "Colour", "ir": "IR"}


def _page_item(s: Sighting, name: str) -> dict[str, Any]:
    d = sighting_summary(s, name)
    base = _detail_url(s)
    primary = s.preferred_clip_stream()
    ordered = sorted(
        (st for st in s.streams if st.clip), key=lambda st: primary is None or st is not primary
    )
    d["conf_pct"] = None if s.subject_conf is None else int(round(s.subject_conf * 100))
    d["time_label"] = datetime.fromtimestamp(s.start).strftime("%H:%M")
    d["hover_clip_url"] = d["clip_url"]
    d["streams"] = [
        {
            "name": st.name,
            "role": st.role,
            "label": _STREAM_LABELS.get(st.role, st.name),
            "clip_url": base + f"/clip/{_q(st.name)}",
            "audio_url": _audio_url(s, st),
            "audio_offset_s": st.audio_offset_s,
        }
        for st in ordered
    ]
    return d


def sightings_for_page(
    conn: sqlite3.Connection,
    *,
    since: float,
    limit: int = 50,
    source_names: Mapping[str, str],
) -> list[dict[str, Any]]:
    """Recent sightings for the Encounters HTML page: summary dicts plus
    `source_name` and the gallery keys (`conf_pct`, `time_label`,
    `hover_clip_url`, `streams`). Rows from sources not in `source_names`
    are dropped."""
    rows = store.list_sightings(conn, since=since, limit=limit)
    out: list[dict[str, Any]] = []
    for s in rows:
        name = source_names.get(s.source_id)
        if name is None:
            continue
        out.append(_page_item(s, name))
    return out


def _filter_class(subject: str) -> str:
    if subject == "person":
        return "people"
    if subject == "none":
        return "empty"
    return "wildlife"


def _counts(items: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    c = {"wildlife": 0, "people": 0, "empty": 0, "all": len(items)}
    for it in items:
        c[_filter_class(it["subject"])] += 1
    return c


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _day_summary(items: Sequence[Mapping[str, Any]]) -> str:
    by: dict[str, int] = {}
    for it in items:
        by[it["subject"]] = by.get(it["subject"], 0) + 1
    parts = (
        (by.get("animal", 0), "animal", "animals"),
        (by.get("person", 0), "person", "people"),
        (by.get("vehicle", 0), "vehicle", "vehicles"),
        (by.get("none", 0), "empty", "empty"),
        (by.get("unknown", 0), "not yet classified", "not yet classified"),
    )
    return " \u00b7 ".join(_plural(n, a, b) for n, a, b in parts if n)


def group_sightings_by_day(
    items: Sequence[Mapping[str, Any]], *, now: float
) -> list[dict[str, Any]]:
    """Group page items by local calendar day, newest day first, items newest
    first. Local time matches `fmt.fmt_ts`."""
    today = datetime.fromtimestamp(now).date()
    buckets: dict[Any, list[dict[str, Any]]] = {}
    for it in sorted(items, key=lambda i: i["start"], reverse=True):
        day = datetime.fromtimestamp(it["start"]).date()
        buckets.setdefault(day, []).append(dict(it))
    groups: list[dict[str, Any]] = []
    for day in sorted(buckets, reverse=True):
        delta = (today - day).days
        if delta == 0:
            label = "Today"
        elif delta == 1:
            label = "Yesterday"
        else:
            label = f"{day:%A} {day.day} {day:%b}"
        day_items = buckets[day]
        for it in day_items:
            it["day_label"] = label
        groups.append(
            {
                "key": day.isoformat(),
                "label": label,
                "summary": _day_summary(day_items),
                "counts": _counts(day_items),
                "items": day_items,
            }
        )
    return groups


def sightings_page_context(
    conn: sqlite3.Connection,
    *,
    since: float,
    now: float,
    source_names: Mapping[str, str],
    limit: int = 300,
) -> dict[str, Any] | None:
    items = sightings_for_page(conn, since=since, limit=limit, source_names=source_names)
    if not items:
        return None
    names = sorted({i["source_name"] for i in items})
    return {
        "source_name": names[0] if len(names) == 1 else "External sources",
        "groups": group_sightings_by_day(items, now=now),
        "totals": _counts(items),
    }


@v1_router.get("/sightings", response_model=SightingsResponse)
async def list_sightings(
    request: Request,
    source: str | None = None,
    subject: str | None = Query(
        None, description="Comma-separated subjects, e.g. `animal,unknown`."
    ),
    since: float | None = None,
    before: float | None = None,
    limit: int = Query(50, ge=1, le=200),
    species: str | None = Query(
        None, description="Comma-separated animals SpeciesNet named, e.g. `raccoon,cat`."
    ),
) -> dict[str, Any]:
    service = _service(request)
    wanted_species = (
        [v.strip().lower() for v in species.split(",") if v.strip()] if species else None
    )
    if source is not None and service.source_name(source) is None:
        raise HTTPException(404, error_detail("unknown_source", f"Unknown source {source!r}."))
    subjects: list[str] | None = None
    if subject is not None:
        subjects = [v.strip() for v in subject.split(",")]
        bad = [v for v in subjects if v not in SUBJECTS]
        if bad:
            raise HTTPException(
                400,
                error_detail(
                    "bad_subject",
                    f"Unknown subject {bad[0]!r}; expected one of {', '.join(SUBJECTS)}.",
                ),
            )
    rows = await db.with_sidecar(
        service.db_path,
        lambda conn: store.list_sightings(
            conn, source_id=source, subjects=subjects, since=since, before=before,
            limit=limit, species=wanted_species, species_min_score=SPECIES_NAME_MIN_SCORE,
        ),
    )
    kept = [s for s in rows if service.source_name(s.source_id) is not None]
    next_before = rows[-1].start if len(rows) == limit else None
    return {
        "sightings": [sighting_summary(s, service.source_name(s.source_id) or "") for s in kept],
        "next_before": next_before,
    }


async def _load(service: _Service, source_id: str, key: str) -> Sighting:
    if service.source_name(source_id) is None:
        raise HTTPException(404, error_detail("not_found", "Sighting not found."))
    s = await db.with_sidecar(
        service.db_path, lambda conn: store.get_sighting(conn, source_id, key)
    )
    if s is None:
        raise HTTPException(404, error_detail("not_found", "Sighting not found."))
    return s


@v1_router.get("/sources/{source_id}/sightings/{key}", response_model=SightingDetail)
async def sighting_detail_route(request: Request, source_id: str, key: str) -> dict[str, Any]:
    service = _service(request)
    s = await _load(service, source_id, key)
    name = service.source_name(source_id) or source_id
    return sighting_detail(s, name)


async def _relay(request: Request, source_id: str, key: str, ref: MediaRef) -> Response:
    service = _service(request)
    s = await _load(service, source_id, key)
    path = media_upstream_path(s, ref)
    if path is None:
        raise HTTPException(404, error_detail("no_media", "No such media for this sighting."))
    return await service.relay_media(source_id, path, request.headers)


@v1_router.get("/sources/{source_id}/sightings/{key}/poster")
async def sighting_poster(request: Request, source_id: str, key: str) -> Response:
    return await _relay(request, source_id, key, MediaRef("poster"))


@v1_router.get("/sources/{source_id}/sightings/{key}/stills/{stream}/{index}")
async def sighting_still(
    request: Request, source_id: str, key: str, stream: str, index: int
) -> Response:
    return await _relay(request, source_id, key, MediaRef("still", stream, index))


@v1_router.get("/sources/{source_id}/sightings/{key}/clip/{stream}")
async def sighting_clip(request: Request, source_id: str, key: str, stream: str) -> Response:
    return await _relay(request, source_id, key, MediaRef("clip", stream))


@v1_router.get("/sources/{source_id}/sightings/{key}/audio/{stream}")
async def sighting_audio(request: Request, source_id: str, key: str, stream: str) -> Response:
    service = _service(request)
    s = await _load(service, source_id, key)
    path = media_upstream_path(s, MediaRef("audio", stream))
    # Not before the sighting is final: see `_audio_url`.
    if path is None or not s.final:
        raise HTTPException(404, error_detail("no_media", "No such media for this sighting."))
    response = await service.relay_media(source_id, path, request.headers)
    # A recording can be withdrawn (person events), so nothing may keep it.
    response.headers["cache-control"] = "no-store"
    return response


# --------------------------------------------------------------------------
# The device's continuous microphone history
# --------------------------------------------------------------------------

#: Longest cut a client may ask for; the device enforces its own `max_s` too.
MAX_HISTORY_S = 600

#: The device offers exactly these (its API docs).
ACTIVITY_STEPS = (10, 60, 300)

#: Quality records: the longest range one request may cover, the default
#: range, and the most days the hourly summary may span.
QUALITY_MAX_SPAN_S = 6 * 3600
QUALITY_DEFAULT_SPAN_S = 3600
QUALITY_MAX_DAYS = 30


def _audio_source(service: Any, source_id: str) -> _AudioSource | None:
    """The source if it keeps a microphone history at all, else None."""
    getter = getattr(service, "audio_source", None)
    src: _AudioSource | None = getter(source_id) if getter is not None else None
    return src


def _history_refusal(request: Request, src: _AudioSource | None) -> str | None:
    """Why the caller can't have the history: unsupported | off | lan_only."""
    if src is None:
        return "unsupported"
    if not src.mic_history:
        return "off"
    if not is_lan_request(request):
        return "lan_only"
    return None


def _chain_wire(
    chain: tuple[ChainEntry, ...], start_key: str, end_key: str
) -> list[dict[str, Any]]:
    """Chain entries; `/audio` names the times `start`/`end`, `/audio/activity`
    `start_ts`/`end_ts`."""
    return [
        {
            start_key: c.start_ts,
            end_key: c.end_ts,
            "chain": c.chain,
            "codec": c.codec,
            "bit_depth": c.bit_depth,
            "highpass_hz": c.highpass_hz,
            "digital_gain_db": c.digital_gain_db,
            "limiter": c.limiter,
            "gain_db": c.gain_db,
        }
        for c in chain
    ]


def _changes_wire(changes: tuple[ChainChange, ...]) -> list[dict[str, Any]]:
    return [
        {"ts": c.ts, "from": c.from_, "to": c.to, "level_offset_db": c.level_offset_db}
        for c in changes
    ]


def _history_info(
    reason: str | None,
    cov: AudioCoverage | None,
    activity: bool = False,
    quality: bool = False,
) -> dict[str, Any]:
    if reason is not None or cov is None:
        return {
            "activity": False,
            "quality": False,
            "bit_depth": None,
            "chain": [],
            "changes": [],
            "available": False,
            "reason": reason,
            "start": None,
            "end": None,
            "ranges": [],
            "max_s": 0.0,
        }
    return {
        "activity": activity,
        "quality": quality,
        "bit_depth": cov.bit_depth,
        "chain": _chain_wire(cov.chain, "start", "end"),
        "changes": _changes_wire(cov.changes),
        "available": True,
        "reason": None,
        "start": cov.start,
        "end": cov.end,
        "ranges": [{"start": a, "end": b} for a, b in cov.ranges],
        "max_s": cov.max_s,
    }


async def _coverage_and_hum(
    service: Any, source_id: str, want_ring: bool
) -> tuple[AudioCoverage | None, tuple[HumLine, ...], bool]:
    """(coverage, hum lines, device answered). The ring is not asked about
    when `want_ring` is false (history refused)."""

    async def ring() -> AudioCoverage | None:
        return await service.audio_coverage(source_id) if want_ring else None

    ring_r: AudioCoverage | None | BaseException
    hum_r: tuple[HumLine, ...] | BaseException
    ring_r, hum_r = await asyncio.gather(
        ring(), service.audio_hum(source_id), return_exceptions=True
    )
    hum: tuple[HumLine, ...] = ()
    if isinstance(hum_r, asyncio.CancelledError):
        raise hum_r
    if isinstance(hum_r, BaseException):
        logger.warning("external %s: hum lines unavailable: %s", source_id, hum_r)
    else:
        hum = hum_r
    if isinstance(ring_r, asyncio.CancelledError):
        raise ring_r
    if isinstance(ring_r, BaseException):
        logger.warning("external %s: audio coverage unavailable: %s", source_id, ring_r)
        return None, (), False
    return ring_r, hum, True


@v1_router.get("/sources/{source_id}/audio", response_model=SourceAudioResponse)
async def source_audio(request: Request, response: Response, source_id: str) -> dict[str, Any]:
    service = _service(request)
    name = service.source_name(source_id)
    if name is None:
        raise HTTPException(404, error_detail("unknown_source", f"Unknown source {source_id!r}."))
    response.headers["cache-control"] = "no-store"
    src = _audio_source(service, source_id)
    reason = _history_refusal(request, src)
    cov: AudioCoverage | None = None
    hum: tuple[HumLine, ...] = ()
    if src is not None:
        cov, hum, answered = await _coverage_and_hum(service, source_id, reason is None)
        if not answered:
            reason = "unavailable"
    # Only worth a probe when the caller can have the history at all.
    offers = False
    offers_quality = False
    if reason is None and cov is not None:
        svc: Any = service
        has = getattr(svc, "has_audio_activity", None)
        offers = bool(await has(source_id)) if has is not None else False
        has_q = getattr(svc, "has_audio_quality", None)
        offers_quality = bool(await has_q(source_id)) if has_q is not None else False
    return {
        "source": source_id,
        "source_name": name,
        "history": _history_info(reason, cov, offers, offers_quality),
        "hum": [{"hz": h.hz, "width_hz": h.width_hz} for h in hum],
    }


@v1_router.get("/sources/{source_id}/audio/history")
async def source_audio_history(
    request: Request,
    source_id: str,
    start: float,
    seconds: float = Query(60.0, ge=1, le=MAX_HISTORY_S),
) -> Response:
    service = _service(request)
    if service.source_name(source_id) is None:
        raise HTTPException(404, error_detail("unknown_source", f"Unknown source {source_id!r}."))
    src = _audio_source(service, source_id)
    reason = _history_refusal(request, src)
    if reason == "unsupported":
        raise HTTPException(
            404, error_detail("no_audio_history", "This source keeps no microphone history.")
        )
    if reason == "off":
        raise HTTPException(
            403,
            error_detail(
                "mic_history_off", "Microphone history is off (set `mic_history` on the source)."
            ),
        )
    if reason == "lan_only":
        raise HTTPException(
            403,
            error_detail(
                "mic_history_lan_only", "Microphone history is only served on the home network."
            ),
        )
    if not math.isfinite(start) or start <= 0:
        raise HTTPException(422, error_detail("bad_start", "`start` must be an epoch time."))
    svc: Any = service  # the audio methods are optional on a source's service
    relay: Response = await svc.relay_audio_history(source_id, start, seconds)
    relay.headers["cache-control"] = "no-store"
    return relay


def activity_wire(got: AudioActivity) -> dict[str, Any]:
    return {
        "start_ts": got.start_ts,
        "step_s": got.step_s,
        "bands": [{"name": b.name, "lo_hz": b.lo_hz, "hi_hz": b.hi_hz} for b in got.bands],
        "level": {k: list(v) for k, v in got.level.items()},
        "peak": {k: list(v) for k, v in got.peak.items()},
        "pending": got.pending,
        "server_ts": got.server_ts,
        "chain": _chain_wire(got.chain, "start_ts", "end_ts"),
        "changes": _changes_wire(got.changes),
    }


@v1_router.get("/sources/{source_id}/audio/activity", response_model=AudioActivityResponse)
async def source_audio_activity(
    request: Request,
    response: Response,
    source_id: str,
    start: float | None = None,
    end: float | None = None,
    step: int = 60,
) -> Any:
    """The device's per-step loudness summary of its microphone history,
    under exactly the access rule of `/audio/history`."""
    service = _service(request)
    if service.source_name(source_id) is None:
        raise HTTPException(404, error_detail("unknown_source", f"Unknown source {source_id!r}."))
    src = _audio_source(service, source_id)
    reason = _history_refusal(request, src)
    if reason == "unsupported":
        raise HTTPException(
            404, error_detail("no_audio_history", "This source keeps no microphone history.")
        )
    if reason == "off":
        raise HTTPException(
            403,
            error_detail(
                "mic_history_off", "Microphone history is off (set `mic_history` on the source)."
            ),
        )
    if reason == "lan_only":
        raise HTTPException(
            403,
            error_detail(
                "mic_history_lan_only", "Microphone history is only served on the home network."
            ),
        )
    if step not in ACTIVITY_STEPS:
        raise HTTPException(
            422, error_detail("bad_step", "`step` must be 10, 60 or 300 (seconds).")
        )
    for label, v in (("start", start), ("end", end)):
        if v is not None and (not math.isfinite(v) or v <= 0):
            raise HTTPException(
                422, error_detail(f"bad_{label}", f"`{label}` must be an epoch time.")
            )
    if start is not None and end is not None and end <= start:
        raise HTTPException(422, error_detail("bad_range", "`end` must be after `start`."))
    svc2: Any = service
    try:
        got = await svc2.audio_activity(source_id, start, end, step)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("external %s: audio activity unavailable: %s", source_id, exc)
        return JSONResponse(
            {"error": "upstream_unavailable"},
            status_code=502,
            headers={"cache-control": "no-store"},
        )
    if got is None:
        raise HTTPException(
            404,
            error_detail(
                "no_audio_activity", "This source does not offer a sound activity summary."
            ),
        )
    response.headers["cache-control"] = "no-store"
    return activity_wire(got)


def quality_wire(got: AudioQuality) -> dict[str, Any]:
    return {
        "segments": [
            {
                "start_ts": g.start_ts,
                "seconds": g.seconds,
                "samples": g.samples,
                "bit_depth": g.bit_depth,
                "clipped": g.clipped,
                "peak_dbfs": g.peak_dbfs,
                "lost_s": g.lost_s,
                "overruns": g.overruns,
                "gain_db": g.gain_db,
                "clock_offset_ms": g.clock_offset_ms,
                "clock_synced": g.clock_synced,
            }
            for g in got.segments
        ],
        "clock_ppm": got.clock_ppm,
        "totals": dict(got.totals),
        "server_ts": got.server_ts,
    }


def quality_hourly_wire(got: AudioQualityHourly) -> dict[str, Any]:
    return {
        "hours": [
            {
                "hour_ts": h.hour_ts,
                "segments": h.segments,
                "clipped": h.clipped,
                "clipped_segments": h.clipped_segments,
                "peak_dbfs": h.peak_dbfs,
                "lost_s": h.lost_s,
                "overruns": h.overruns,
                "gain_db": h.gain_db,
                "clock_ppm": h.clock_ppm,
            }
            for h in got.hours
        ]
    }


def _require_history(request: Request, service: Any, source_id: str) -> None:
    """The history's access rule, for the routes that follow it."""
    if service.source_name(source_id) is None:
        raise HTTPException(404, error_detail("unknown_source", f"Unknown source {source_id!r}."))
    reason = _history_refusal(request, _audio_source(service, source_id))
    if reason == "unsupported":
        raise HTTPException(
            404, error_detail("no_audio_history", "This source keeps no microphone history.")
        )
    if reason == "off":
        raise HTTPException(
            403,
            error_detail(
                "mic_history_off", "Microphone history is off (set `mic_history` on the source)."
            ),
        )
    if reason == "lan_only":
        raise HTTPException(
            403,
            error_detail(
                "mic_history_lan_only", "Microphone history is only served on the home network."
            ),
        )


def _quality_unavailable() -> JSONResponse:
    return JSONResponse(
        {"error": "upstream_unavailable"}, status_code=502, headers={"cache-control": "no-store"}
    )


_NO_QUALITY = error_detail(
    "no_audio_quality", "This source does not offer recording-quality records."
)


@v1_router.get("/sources/{source_id}/audio/quality", response_model=AudioQualityResponse)
async def source_audio_quality(
    request: Request,
    response: Response,
    source_id: str,
    start: float | None = None,
    end: float | None = None,
) -> Any:
    """The device's recording-quality records (clipping, lost audio, clock) per
    segment, under the access rule of `/audio/history`. Defaults to the last
    hour; at most 6 h."""
    service = _service(request)
    _require_history(request, service, source_id)
    for label, v in (("start", start), ("end", end)):
        if v is not None and (not math.isfinite(v) or v <= 0):
            raise HTTPException(
                422, error_detail(f"bad_{label}", f"`{label}` must be an epoch time.")
            )
    svc: Any = service
    if end is None:
        end = float(svc.now()) if start is None else start + QUALITY_DEFAULT_SPAN_S
    if start is None:
        start = end - QUALITY_DEFAULT_SPAN_S
    if end <= start:
        raise HTTPException(422, error_detail("bad_range", "`end` must be after `start`."))
    if end - start > QUALITY_MAX_SPAN_S:
        raise HTTPException(
            422, error_detail("range_too_long", "The range may be at most 6 hours.")
        )
    try:
        got = await svc.audio_quality(source_id, start, end)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("external %s: audio quality unavailable: %s", source_id, exc)
        return _quality_unavailable()
    if got is None:
        raise HTTPException(404, _NO_QUALITY)
    response.headers["cache-control"] = "no-store"
    return quality_wire(got)


@v1_router.get(
    "/sources/{source_id}/audio/quality/hourly", response_model=AudioQualityHourlyResponse
)
async def source_audio_quality_hourly(
    request: Request,
    response: Response,
    source_id: str,
    days: int = 7,
) -> Any:
    """Recording quality summarised per hour, last `days` days (1..30)."""
    service = _service(request)
    _require_history(request, service, source_id)
    if not 1 <= days <= QUALITY_MAX_DAYS:
        raise HTTPException(422, error_detail("bad_days", "`days` must be between 1 and 30."))
    svc: Any = service
    try:
        got = await svc.audio_quality_hourly(source_id, days)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("external %s: audio quality unavailable: %s", source_id, exc)
        return _quality_unavailable()
    if got is None:
        raise HTTPException(404, _NO_QUALITY)
    response.headers["cache-control"] = "no-store"
    return quality_hourly_wire(got)
