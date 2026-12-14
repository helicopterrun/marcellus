"""`/v1` scrub-cache + recording-coverage read layer.

Serves the capability probe, the coverage/reel endpoints and the sprite-sheet
index/images. Coverage comes straight from `frigate.db` (read-only, via
`db.open_frigate_ro`) -- no generation required for `/v1/coverage`, which alone
removes the bug class where "nothing recorded" and "not fetched" looked
identical to the client. The sheets themselves are produced by the generator
(`scrub/generator.py`, docs spec §5) and read back here.

See docs/scrub-cache-and-proxy-spec.md §4 for the full contract this answers to.
Auth (§3.2 -- `/v1` is never less protected than `/api`) is applied centrally in
`marcellus.auth`, which covers every sidecar-owned route, not just these.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import logging
import math
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar, cast

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image

from marcellus import __version__, db, zones
from marcellus.analysis import clock_offset
from marcellus.frigate_api import (
    FrigateAPIError,
    async_activity_motion,
    get_async_client,
)
from marcellus.frigate_config import recording_retention_days
from marcellus.models.wire import (
    CapabilitiesResponse,
    CoverageResponse,
    HighlightsResponse,
    MotionResponse,
    ReelResponse,
    SheetsResponse,
)
from marcellus.push import policy_settings
from marcellus.scrub import grid, heatmap, motion_rate
from marcellus.scrub.motion import aggregate_motion, safe_fetch_scale
from marcellus.scrub.motion_flight import MotionFlight
from marcellus.wildlife import events as event_species

router = APIRouter(prefix="/v1", tags=["v1"])
logger = logging.getLogger(__name__)

_T = TypeVar("_T")

# Error vocabulary (docs spec §4.0) -- always paired with a machine-readable
# `error` field so the client can distinguish "nothing here yet" from "broken".
_ERR_CAMERA_UNKNOWN = "camera_unknown"
_ERR_NOT_GENERATED = "not_generated"
_ERR_BAD_RANGE = "bad_range"
# `upstream_unavailable` also belongs to this vocabulary; it is raised by the
# shared auth gate (marcellus.auth.ERR_UPSTREAM_UNAVAILABLE).

_IMMUTABLE = "public, max-age=31536000, immutable"

# Upper bound on the series length a single request may ask us to build.
# `values` is materialised in memory, so an unbounded (end-start)/scale was an
# allocate-until-OOM lever: scale=0.001 over a multi-day window asks for
# hundreds of millions of buckets.
MAX_MOTION_POINTS = 20_000


def _etag_for(body: dict[str, Any]) -> str:
    digest = hashlib.sha1(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()  # noqa: S324
    return f'"{digest}"'


def _etagged(request: Request, body: dict[str, Any]) -> Response:
    """§4.0: ETag on /v1/coverage and /v1/reel, 304 on a matching If-None-Match."""
    etag = _etag_for(body)
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    return JSONResponse(content=body, headers={"ETag": etag})


#: How long a `/v1/scrub/*` request may reuse the known-camera set cached on
#: `app.state` instead of re-querying `frigate.db`. The set changes only when
#: a camera is added/removed from the fleet, so a per-request
#: `SELECT DISTINCT camera FROM recordings` on every scrub-coverage/sheets/
#: reel/highlights call was paying a query nothing in that window needed.
_CAMERA_CACHE_TTL_S = 30.0


def _known_cameras(app_state: Any, conn: Any) -> set[str]:
    cached = getattr(app_state, "scrub_known_cameras_cache", None)
    now = time.time()
    if cached is not None and now - cached[0] < _CAMERA_CACHE_TTL_S:
        return cast("set[str]", cached[1])
    rows = conn.execute("SELECT DISTINCT camera FROM recordings").fetchall()
    cameras = {row["camera"] for row in rows}
    app_state.scrub_known_cameras_cache = (now, cameras)
    return cameras


async def known_cameras_async(app_state: Any, settings: Any) -> set[str]:
    """`_known_cameras` without touching sqlite on the event loop.

    A fresh cached set is returned inline; a miss opens `frigate.db` and runs
    the query on a worker thread (the `db.with_sidecar` pattern), so a slow
    or busy-locked Frigate DB stalls only this request, not the loop.
    """
    cached = getattr(app_state, "scrub_known_cameras_cache", None)
    if cached is not None and time.time() - cached[0] < _CAMERA_CACHE_TTL_S:
        return cast("set[str]", cached[1])

    def _run() -> set[str]:
        conn = db.open_frigate_ro(settings.frigate.db_path)
        try:
            return _known_cameras(app_state, conn)
        finally:
            conn.close()

    return await asyncio.to_thread(_run)


def _bad_range(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"error": _ERR_BAD_RANGE, "message": message})


def _require_window(start: float, end: float) -> None:
    if not (end > start):
        raise _bad_range("end must be > start")


def _require_series(start: float, end: float, scale: float) -> None:
    """Reject a window/scale pair whose series we refuse to materialise."""
    _require_window(start, end)
    if scale <= 0:
        raise _bad_range("scale must be > 0")
    if (end - start) / scale > MAX_MOTION_POINTS:
        raise _bad_range(
            f"requested range needs more than {MAX_MOTION_POINTS} points at scale={scale}; "
            "widen scale or narrow the window"
        )


async def _require_known_camera(request: Request, camera: str) -> None:
    known = await known_cameras_async(request.app.state, request.app.state.settings)
    if camera not in known:
        raise HTTPException(
            status_code=404,
            detail={"error": _ERR_CAMERA_UNKNOWN, "message": f"no such camera: {camera}"},
        )


def _protect_capabilities(settings: Any, app_state: Any) -> dict[str, Any]:
    """`unifi_protect` block of `/v1/capabilities` (M-1).

    `lcd_message` is `False` until the device-poll loop has completed at
    least one cycle -- `has_lcd` defaults `False` on every
    `ProtectCameraStatus` the loop hasn't populated yet, so this naturally
    reads `False` pre-poll without a separate "polled yet" check.
    `ring_snapshot` (M-2) is `True` only when the feature is enabled and
    `unifi_protect.ring_snapshot == "protect"`.
    """
    section = settings.unifi_protect
    if not section.enabled:
        return {"enabled": False, "cameras": [], "lcd_message": False, "ring_snapshot": False}
    subscriber = getattr(app_state, "protect_subscriber", None)
    cameras = sorted(set(section.cameras.values()))
    lcd_message = False
    if subscriber is not None:
        lcd_message = any(cam.has_lcd for cam in subscriber.cameras.values())
    return {
        "enabled": True,
        "cameras": cameras,
        "lcd_message": lcd_message,
        "ring_snapshot": section.ring_snapshot == "protect",
    }


def _encounters_capabilities(settings: Any) -> dict[str, Any]:
    """`encounters` block of `/v1/capabilities`: `enabled` mirrors
    `encounters.enabled` (whether the linking service runs); `loops` is
    reserved for the loop-video feature and is always `False` for now. `tags`
    says encounters carry the background/notable stamp and `filters` lists the
    `GET /v1/encounters` filters this build accepts (empty while disabled)."""
    enabled = bool(settings.encounters.enabled)
    return {
        "enabled": enabled,
        "loops": False,
        "tags": enabled,
        "filters": ["tag", "label", "place", "camera"] if enabled else [],
    }


def _people_capabilities(settings: Any) -> dict[str, Any]:
    """`people` block of `/v1/capabilities`: `enabled` mirrors
    `face_enrich.enabled`; `filters` / `sorts` list what `GET /v1/people`
    accepts (empty while disabled); `merge_suggestions` says the merge
    suggestion routes exist (same gate as `enabled`); `encounter_filter` says
    `GET /v1/encounters` accepts `person=` (same gate); `event_lookup` says
    `GET /v1/people/by-events` exists (same gate)."""
    from marcellus.faces import people

    enabled = bool(settings.face_enrich.enabled)
    return {
        "enabled": enabled,
        "filters": list(people.FILTERS) if enabled else [],
        "sorts": list(people.SORTS) if enabled else [],
        "merge_suggestions": enabled,
        "encounter_filter": enabled,
        "event_lookup": enabled,
    }


def _external_sources_capabilities(settings: Any, state: Any) -> dict[str, Any]:
    """`external_sources` block of `/v1/capabilities` (guide_content's
    `external-sources.md`): which non-Frigate sources this build serves
    sightings for. Per-source `healthy` is a hint from cached service state;
    `/healthz` is authoritative. Before the service is up (or when it failed
    to start) the configured sources are listed as not healthy."""
    section = settings.external_sources
    if not section.enabled:
        return {"enabled": False, "sources": []}
    service = getattr(state, "external_sources", None)
    if service is not None:
        caps: dict[str, Any] = service.capabilities()
        return caps
    return {
        "enabled": True,
        "sources": [
            {
                "id": cfg.id,
                "kind": cfg.kind,
                "name": cfg.name,
                "enabled": cfg.enabled,
                "healthy": False,
                "subjects": [],
                "media": [],
            }
            for cfg in section.sources
        ],
    }


@router.get(
    "/capabilities", response_model=CapabilitiesResponse, response_model_exclude_unset=True,
)
async def capabilities(request: Request) -> dict[str, Any]:
    """No auth required -- this is the one `/v1` endpoint the client probes
    before it knows whether the sidecar is even reachable."""
    settings = request.app.state.settings
    generated = False
    generated_cameras: list[str] = list(settings.scrub.cameras)
    if settings.scrub.enabled:
        cams_with_data = await db.with_sidecar(
            settings.sidecar.db_path,
            lambda conn: {
                r["camera"]
                for r in conn.execute("SELECT DISTINCT camera FROM scrub_buckets").fetchall()
            },
        )
        # Cached buckets can outlive a camera rename; don't advertise ghosts.
        configured = zones.configured_camera_names(settings.frigate.config_path)
        if configured is not None:
            cams_with_data &= configured
        if not generated_cameras:
            generated_cameras = sorted(cams_with_data)
        else:
            generated_cameras = [c for c in generated_cameras if c in cams_with_data] or list(
                settings.scrub.cameras
            )
        generated = bool(cams_with_data)

    # What `/sheets?interval=` can be asked for: the two decode tiers plus
    # every configured derived tier. Configured, not queried-from-the-DB --
    # `cameras`/`generated` above already answer "has it backfilled"; this
    # just tells the client which cadences exist to select.
    intervals = sorted(
        {settings.scrub.recent_interval_s, settings.scrub.aged_interval_s}
        | set(settings.scrub.derived_intervals_s)
    )

    caps: dict[str, Any] = {
        "version": __version__,
        "scrub_cache": {
            "enabled": settings.scrub.enabled,
            "format": settings.scrub.format,
            "cameras": generated_cameras,
            "generated": generated,
            "intervals": intervals,
            "cells": settings.scrub.enabled,
        },
        # Change grids + condensed timeline (docs/motion-visibility-spec.md
        # §4). Additive; both blocks are absent on older sidecars.
        "change": {
            "enabled": settings.change.enabled,
            "grid_w": settings.change.grid_w,
            "levels": len(settings.change.levels),
            "activity": settings.change.enabled,
            "sheet_fields": settings.change.enabled,
        },
        "condensed": {
            "enabled": settings.change.enabled,
            "max_span_s": settings.change.condensed_max_span_s,
        },
        "proxy": {"enabled": settings.proxy.enabled},
        "push": {
            "enabled": settings.push.enabled,
            "transport": settings.push.transport,
            # One alerts stack: which subjects the outcomes/routing tables
            # accept. The app hides the V3 ladder rows -- and omits their
            # keys from PUTs -- unless this list says they're routable.
            "attention_subjects": list(policy_settings.SUBJECTS_V3),
            # Attention ladder v3 (`docs/ladder-v3.md` §2.7): settings carry
            # the authoritative `ladder` (4 levels x 4 places). The app uses
            # `ladder` only when it sees this; otherwise it treats the
            # sidecar as v2. Additive.
            "ladder_version": policy_settings.SETTINGS_VERSION,
            # Registrations may carry a per-install `relay_credential`
            # (docs/push-notifications.md). The app asks the relay for one
            # only when it sees this. Additive.
            "relay_credentials": True,
            # One Notification Center row per visit (`push.encounter_merge`):
            # later cameras update the first camera's row, whose `card_key`
            # keeps its usual shape. An app that knows this opens the visit
            # by `encounter_id`; one that does not simply sees fewer rows.
            # Additive.
            "visit_rows": bool(
                settings.push.encounter_merge and settings.encounters.enabled
            ),
        },
        "decisions": {"enabled": True},
        # `/v1/motion` may carry the absolute series (`rate`, `recorded`,
        # `rate_reference`, `rate_unit`; §4.6). Best-effort per response, so
        # a client still checks for the keys. Additive.
        "motion": {
            "rate": True,
            "noise": settings.change.enabled,
            "heatmap": await asyncio.to_thread(heatmap.supported, settings.frigate.db_path),
        },
        # `/v1/highlights` items carry `id` (and `severity` when known).
        # Additive; the whole `highlights` block is absent on older sidecars.
        "highlights": {"id": True, "severity": True},
        "search": {"enabled": True, "related_events": True},
        "unifi_protect": _protect_capabilities(settings, request.app.state),
        "encounters": _encounters_capabilities(settings),
        "people": _people_capabilities(settings),
        "external_sources": _external_sources_capabilities(settings, request.app.state),
        # Review inbox, event labels and missed detections (routes/review_v1.py).
        # Additive; absent on older sidecars.
        "inbox": {
            "enabled": True,
            "daily_budget": settings.triage.daily_budget,
            "plus": bool(getattr(request.app.state, "plus_enabled", False)),
            "undo_window_s": settings.triage.plus_delay_s,
        },
        "labels": {"enabled": True},
        "missed": {
            "enabled": settings.wildlife.enabled,
            "cameras": list(settings.wildlife.cameras),
            "retention_days": settings.wildlife.retention_days,
        },
    }
    # Site model + live objects in site feet (docs/site-api.md). Additive;
    # the block is absent unless `site_model.model_dir` or a site pack is set.
    from marcellus.routes import site_model

    site_block = site_model.capabilities_block(request.app)
    if site_block is not None:
        caps["site"] = site_block
    return caps


@router.get("/coverage/{camera}", responses={200: {"model": CoverageResponse}})
async def coverage(camera: str, start: float, end: float, request: Request) -> Any:
    """Recording coverage (§4.4) -- what Frigate actually recorded, read live
    from `frigate.db` so it never drifts from reality."""
    settings = request.app.state.settings
    _require_window(start, end)

    def _read() -> dict[str, Any] | None:
        conn = db.open_frigate_ro(settings.frigate.db_path)
        try:
            if camera not in _known_cameras(request.app.state, conn):
                return None
            return db.recording_coverage(conn, camera, start, end, now=time.time())
        finally:
            conn.close()

    result = await asyncio.to_thread(_read)
    if result is None:
        raise HTTPException(
            status_code=404,
            detail={"error": _ERR_CAMERA_UNKNOWN, "message": f"no such camera: {camera}"},
        )

    # Named for what it is. `retention_days` here was the *scrub cache's*
    # horizon on an endpoint otherwise entirely about what Frigate recorded, and
    # §4.2 tells clients to compare a queried range against `retention_days` to
    # tell "will never exist" from "still lagging" -- apply that to this
    # response and you conclude recordings stop at 4 days when the motion band
    # runs to 8. (That reasoning belongs to /v1/scrub/{camera}/coverage, which
    # reports its own `retention_days` and is unambiguous there.)
    result["scrub_retention_days"] = settings.scrub.retention_days
    result["recording_retention_days"] = recording_retention_days(
        settings.frigate.config_path, camera
    )
    CoverageResponse.model_validate(result)
    return _etagged(request, result)


def _bucket_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "start": row["start_ts"],
        "end": row["end_ts"],
        "interval": row["interval_s"],
        "width": row["width"],
        "height": row["height"],
    }


@router.get("/scrub/{camera}/coverage")
async def scrub_coverage(camera: str, start: float, end: float, request: Request) -> Any:
    """Scrub-cache coverage (§4.2) -- what sprite data exists, distinct from
    recording coverage (§4.4). Past `retention_days` there is nothing to
    sample and never will be; the client distinguishes that from "lagging" by
    comparing the queried range against `retention_days` (both already in the
    response) -- no separate flag needed, per spec.
    """
    settings = request.app.state.settings
    _require_window(start, end)
    await _require_known_camera(request, camera)

    # Derived tiers (settings.scrub.derived_intervals_s) deliberately overlap
    # the recent/aged decode tiers in time, and each other. `list_scrub_buckets`
    # and the unfiltered `generated_through` both scan every tier, so leaving
    # derived tiers in would double- (or triple-)report coverage for any span
    # they also cover -- multiple bucket rows for one instant, and a
    # `generated_through` pulled ahead by whichever tier happens to be further
    # along. `grid.exclude_derived_buckets` drops them, keeping this response's
    # one-bucket-per-instant contract exactly (shared with `/v1/reel`, which
    # applies the same exclusion to its own `frames` list).
    def _read_coverage(conn: Any) -> tuple[list[Any], float]:
        bucket_rows = db.list_scrub_buckets(conn, camera, start, end)
        exclude = sorted(
            grid.excluded_derived_intervals(bucket_rows, settings.scrub.derived_intervals_s)
        )
        if exclude:
            bucket_rows = [r for r in bucket_rows if r["interval_s"] not in exclude]
            generated_through = (
                db.latest_generated_through(conn, camera, exclude_intervals_s=exclude) or 0.0
            )
        else:
            generated_through = db.latest_generated_through(conn, camera) or 0.0
        return bucket_rows, generated_through

    bucket_rows, generated_through = await db.with_sidecar(
        settings.sidecar.db_path, _read_coverage
    )

    return {
        "camera": camera,
        "buckets": [_bucket_json(r) for r in bucket_rows],
        "generated_through": generated_through,
        "retention_days": settings.scrub.retention_days,
    }


@router.get("/scrub/{camera}/sheets", responses={200: {"model": SheetsResponse}})
async def scrub_sheets(
    camera: str, start: float, end: float, request: Request, interval: float | None = None
) -> Any:
    """Sheet index for a window (§4.3) -- content-addressed, immutable URLs
    keyed by (start, interval, count).

    `interval` is optional and restricts the response to that one tier (e.g.
    a derived tier, which overlaps recent/aged in time) -- omit it to get
    every tier's sheets for the window, same as before this param existed.
    """
    settings = request.app.state.settings
    _require_window(start, end)
    await _require_known_camera(request, camera)

    def _read_sheets(conn: Any) -> tuple[list[dict[str, Any]], dict[tuple[float, float], int]]:
        rows = db.list_scrub_sheets(conn, camera, start, end, interval=interval)
        have: dict[tuple[float, float], int] = {}
        if settings.change.enabled:
            have = {
                (r["start_ts"], r["interval_s"]): r["count"]
                for r in conn.execute(
                    "SELECT start_ts, interval_s, count FROM change_sheets WHERE camera = ? "
                    "AND start_ts < ? AND start_ts + count * interval_s > ?",
                    (camera, end, start),
                ).fetchall()
            }
        return rows, have

    sheet_rows, change_have = await db.with_sidecar(settings.sidecar.db_path, _read_sheets)
    derived = set(settings.scrub.derived_intervals_s)

    sheets = [
        {
            # Extension comes from the row's own on-disk path so the advertised
            # URL matches the bytes actually stored (jpeg vs webp).
            "url": grid.sheet_url(
                camera,
                r["start_ts"],
                r["interval_s"],
                r["count"],
                ext=Path(r["path"]).suffix,
            ),
            "start": r["start_ts"],
            "interval": r["interval_s"],
            "cols": r["cols"],
            "rows": r["rows"],
            "cell_w": r["cell_w"],
            "cell_h": r["cell_h"],
            "count": r["count"],
            **_sheet_change_fields(
                camera, r, change_have, enabled=settings.change.enabled, derived=derived
            ),
        }
        for r in sheet_rows
    ]
    # The index changes as sheets are published, so it isn't immutable like a
    # sheet image -- ETag it (304 on a matching If-None-Match, via the same
    # helper /v1/coverage and /v1/reel use) and mark it must-revalidate.
    sheets_body = {"sheets": sheets}
    SheetsResponse.model_validate(sheets_body)
    response = _etagged(request, sheets_body)
    response.headers["Cache-Control"] = "no-cache"
    return response


def _sheet_change_fields(
    camera: str,
    row: dict[str, Any],
    have: dict[tuple[float, float], int],
    *,
    enabled: bool,
    derived: set[float],
) -> dict[str, Any]:
    """`change_count` (+ `change_url` when > 0) for a decode-tier sheet when
    change grids are on: saves the client a `/change` index request and a
    pairing step per window. Nothing on derived tiers, which have no grids."""
    if not enabled or row["interval_s"] in derived:
        return {}
    n = min(have.get((row["start_ts"], row["interval_s"]), 0), row["count"])
    out: dict[str, Any] = {"change_count": n}
    if n:
        out["change_url"] = grid.change_url(camera, row["start_ts"], row["interval_s"], n)
    return out


async def _resolve_sheet(request: Request, camera: str, spec: str) -> tuple[dict[str, Any], Path]:
    """Shared lookup for the whole-sheet and single-cell routes: camera check,
    spec parse, DB row, on-disk path. Raises 404 for anything unknown/missing."""
    settings = request.app.state.settings
    await _require_known_camera(request, camera)
    try:
        start, interval, count = grid.parse_sheet_spec(spec)
    except ValueError as exc:
        raise HTTPException(
            status_code=404, detail={"error": _ERR_NOT_GENERATED, "message": str(exc)}
        ) from exc

    row = await db.with_sidecar(
        settings.sidecar.db_path,
        lambda conn: db.get_scrub_sheet(conn, camera, start, interval, count),
    )
    if row is None:
        raise HTTPException(
            status_code=404,
            detail={"error": _ERR_NOT_GENERATED, "message": "sheet not generated"},
        )

    path = Path(settings.scrub.cache_dir) / row["path"]
    if not path.exists():
        raise HTTPException(
            status_code=404,
            detail={"error": _ERR_NOT_GENERATED, "message": "sheet file missing on disk"},
        )
    return row, path


@router.get("/scrub/{camera}/sheet/{spec}")
async def scrub_sheet_image(camera: str, spec: str, request: Request) -> Any:
    """Serve one sheet image (§4.3). `spec` is `{start}-{interval}-{count}.jpg`
    -- every version of a still-filling sheet is its own immutable object, so
    the header is unconditional (no freshness reasoning exists anywhere in
    this path)."""
    _, path = await _resolve_sheet(request, camera, spec)
    # `FileResponse` stats lazily in `__call__` (send time) when it isn't given
    # a `stat_result` up front -- and on a missing file it raises RuntimeError
    # there, not FileNotFoundError, which is both untimely (after we've
    # returned from the route) and the wrong exception type to catch as a 404.
    # Doing the stat here ourselves and handing it in via `stat_result=` moves
    # the failure back into this function, where a vanished file is still a
    # plain FileNotFoundError we can turn into a 404 -- closing the window
    # down to just the send itself, which is the best a file-backed response
    # can do.
    try:
        stat_result = path.stat()
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={"error": _ERR_NOT_GENERATED, "message": "sheet file missing on disk"},
        ) from exc
    media_type = "image/webp" if path.suffix == ".webp" else "image/jpeg"
    return FileResponse(
        path,
        media_type=media_type,
        stat_result=stat_result,
        headers={"Cache-Control": _IMMUTABLE},
    )


# --- single-cell crops (`GET .../sheet/{spec}/cell/{index}`) ----------------

_CELL_CACHE_MAX = 128
_CELL_CROP_SLOTS = 2  # the NVR has 4 cores and runs Frigate
_cell_crop_sem = asyncio.Semaphore(_CELL_CROP_SLOTS)
#: (camera, spec, index) -> (encoded bytes, media type). Specs are
#: content-addressed, so entries never go stale.
_cell_cache: OrderedDict[tuple[str, str, int], tuple[bytes, str]] = OrderedDict()
_cell_inflight: dict[tuple[str, str, int], asyncio.Future[tuple[bytes, str]]] = {}


def _crop_cell(path: Path, index: int, cols: int, cell_w: int, cell_h: int) -> tuple[bytes, str]:
    """Blocking: open the sheet, crop one cell, re-encode in the sheet's format
    (quality matches `scrub.tiling`'s defaults: JPEG 85, WebP 75)."""
    x = (index % cols) * cell_w
    y = (index // cols) * cell_h
    webp = path.suffix == ".webp"
    with Image.open(path) as sheet:
        cell = sheet.crop((x, y, x + cell_w, y + cell_h)).convert("RGB")
    buf = io.BytesIO()
    if webp:
        cell.save(buf, format="WEBP", quality=75, lossless=False)
    else:
        cell.save(buf, format="JPEG", quality=85)
    return buf.getvalue(), "image/webp" if webp else "image/jpeg"


async def _crop_cell_or_404(path: Path, index: int, row: dict[str, Any]) -> tuple[bytes, str]:
    try:
        return await _crop_cell_bounded(path, index, row["cols"], row["cell_w"], row["cell_h"])
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={"error": _ERR_NOT_GENERATED, "message": "sheet file missing on disk"},
        ) from exc


async def _crop_cell_bounded(
    path: Path, index: int, cols: int, cell_w: int, cell_h: int
) -> tuple[bytes, str]:
    async with _cell_crop_sem:
        return await asyncio.to_thread(_crop_cell, path, index, cols, cell_w, cell_h)


@router.get("/scrub/{camera}/sheet/{spec}/cell/{index}")
async def scrub_sheet_cell(camera: str, spec: str, index: int, request: Request) -> Response:
    """One cell of a sheet as its own small image (row-major `index`), so the
    first still of an event doesn't need the whole multi-MB sheet."""
    row, path = await _resolve_sheet(request, camera, spec)
    if index < 0 or index >= row["count"]:
        raise HTTPException(
            status_code=404,
            detail={"error": _ERR_NOT_GENERATED, "message": "cell index out of range"},
        )
    key = (camera, spec, index)
    hit = _cell_cache.get(key)
    if hit is None:
        pending = _cell_inflight.get(key)
        if pending is not None:
            try:
                hit = await asyncio.shield(pending)
            except Exception:
                # The first request's crop failed or was cancelled with its client:
                # crop for this one rather than inherit someone else's outcome.
                hit = await _crop_cell_or_404(path, index, row)
        else:
            fut: asyncio.Future[tuple[bytes, str]] = asyncio.get_running_loop().create_future()
            _cell_inflight[key] = fut
            try:
                hit = await _crop_cell_bounded(
                    path, index, row["cols"], row["cell_w"], row["cell_h"]
                )
            except FileNotFoundError as exc:
                fut.set_exception(exc)
                fut.exception()  # mark retrieved; waiters re-raise it themselves
                raise HTTPException(
                    status_code=404,
                    detail={"error": _ERR_NOT_GENERATED, "message": "sheet file missing on disk"},
                ) from exc
            except BaseException as exc:
                fut.set_exception(exc)
                fut.exception()
                raise
            else:
                fut.set_result(hit)
                _cell_cache[key] = hit
                while len(_cell_cache) > _CELL_CACHE_MAX:
                    _cell_cache.popitem(last=False)
            finally:
                _cell_inflight.pop(key, None)
    else:
        _cell_cache.move_to_end(key)
    data, media_type = hit
    return Response(content=data, media_type=media_type, headers={"Cache-Control": _IMMUTABLE})


async def _fetch_and_aggregate_motion(
    request: Request, camera: str, start: float, end: float, scale: float
) -> tuple[list[float], bool]:
    """Returns (values, unavailable) -- `unavailable` is True when Frigate's
    API could not be reached, so callers can distinguish a zero-filled trace
    caused by an outage from one that genuinely reflects a quiet camera."""
    settings = request.app.state.settings
    fetch_scale = safe_fetch_scale(scale)
    unavailable = False
    try:
        raw = await async_activity_motion(
            get_async_client(request.app),
            settings.frigate.base_url,
            camera,
            start,
            end,
            fetch_scale,
        )
    except FrigateAPIError:
        raw = []
        unavailable = True

    points: list[tuple[float, float]] = []
    for item in raw:
        ts = item.get("start_time")
        val = item.get("motion")
        if ts is None or val is None:
            continue
        points.append((float(ts), float(val)))
    return aggregate_motion(points, start, end, scale, fetch_scale), unavailable


def _motion_flight(app_state: Any) -> MotionFlight:
    flight = getattr(app_state, "reel_motion_flight", None)
    if not isinstance(flight, MotionFlight):
        flight = MotionFlight()
        app_state.reel_motion_flight = flight
    return flight


async def _reel_motion(
    request: Request, camera: str, start: float, end: float, scale: float
) -> tuple[list[float], bool]:
    """`/v1/reel`'s motion: `_fetch_and_aggregate_motion` raced against
    `scrub.reel_motion_deadline_s`.

    Motion is the only part of a reel that waits on Frigate's HTTP API, and
    the reel is what a client needs before it can show its first still -- a
    Frigate slow to answer (CPU-bound on detection) must not hold coverage,
    frames and events hostage. On a miss the reel answers with a zero-filled
    trace and `motion_unavailable: true`; the fetch keeps running (one per
    window at most) and its result is cached for the next request.
    """
    deadline_s = float(request.app.state.settings.scrub.reel_motion_deadline_s)
    if deadline_s <= 0:
        return await _fetch_and_aggregate_motion(request, camera, start, end, scale)
    # Looked up at call time (not bound into the closure at import) so a
    # test's monkeypatch of `_fetch_and_aggregate_motion` is what runs.
    fetch_fn = _fetch_and_aggregate_motion
    return await _motion_flight(request.app.state).get(
        (camera, start, end, scale),
        end,
        lambda: fetch_fn(request, camera, start, end, scale),
        deadline_s=deadline_s,
        zero_fill=lambda: aggregate_motion([], start, end, scale),
    )


#: The absolute motion series (`rate`/`recorded`/`rate_reference`, §4.6) is
#: best-effort: `/v1/motion` waits at most this long for it (queueing for a
#: read slot included) and otherwise answers without it. It runs alongside
#: the Frigate HTTP fetch `values` already waits on, so on a healthy box it
#: adds nothing (a 6 h window reads in ~10 ms in production).
_MOTION_RATE_DEADLINE_S = 1.5
#: At most this many window reads on worker threads at once. Own permits,
#: not `/v1/highlights`' -- neither can starve the other.
_MOTION_RATE_CONCURRENCY = 2
#: Reference computations (7 days of one camera, a few hundred ms) get one
#: slot of their own, so a grid of cameras opening at once queues them
#: behind each other instead of in front of the window reads.
_MOTION_REFERENCE_CONCURRENCY = 1
#: A queued reference computation gives up after this long; a later request
#: for that camera retries (no sooner than `REFERENCE_RETRY_S`).
_MOTION_REFERENCE_QUEUE_TIMEOUT_S = 30.0
#: A read on a worker thread can't be cancelled from the loop; SQLite aborts
#: the statement at this ceiling instead, so a stuck read can't hold its slot.
_MOTION_READ_CEILING_S = 10.0


def _motion_rate_gate(app_state: Any) -> _Gate:
    gate = getattr(app_state, "motion_rate_gate", None)
    if gate is None:
        gate = app_state.motion_rate_gate = _Gate(_MOTION_RATE_CONCURRENCY)
    return cast(_Gate, gate)


def _motion_reference_gate(app_state: Any) -> _Gate:
    gate = getattr(app_state, "motion_reference_gate", None)
    if gate is None:
        gate = app_state.motion_reference_gate = _Gate(_MOTION_REFERENCE_CONCURRENCY)
    return cast(_Gate, gate)


def _motion_reference_cache(app_state: Any) -> motion_rate.RateReferenceCache:
    cache = getattr(app_state, "motion_reference_cache", None)
    if not isinstance(cache, motion_rate.RateReferenceCache):
        cache = app_state.motion_reference_cache = motion_rate.RateReferenceCache()
    return cache


async def _gated_read(gate: _Gate, fn: Callable[[], _T], *, timeout_s: float) -> _T:
    """Run `fn` on a worker thread holding one of `gate`'s permits, within
    `timeout_s` overall (queueing included); `asyncio.TimeoutError` past it.

    As in `/v1/highlights`, the permit goes back when the thread finishes,
    not when the caller stops waiting, so a read that missed its deadline
    still counts against the gate until it is done.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    if not await gate.acquire(timeout_s):
        raise asyncio.TimeoutError
    work = asyncio.ensure_future(asyncio.to_thread(fn))
    work.add_done_callback(lambda done: _release_after(gate, done))
    return await asyncio.wait_for(asyncio.shield(work), timeout=max(0.0, deadline - loop.time()))


def _read_motion_rate(
    settings: Any, camera: str, start: float, end: float, scale: float
) -> tuple[list[float], list[float]]:
    conn = db.open_frigate_ro(settings.frigate.db_path)
    try:
        motion_rate.interrupt_after(conn, _MOTION_READ_CEILING_S)
        segments = motion_rate.read_segments(conn, camera, start, end)
    finally:
        conn.close()
    return motion_rate.apportion(segments, start, end, scale)


def _read_motion_reference(settings: Any, camera: str) -> float | None:
    conn = db.open_frigate_ro(settings.frigate.db_path)
    try:
        motion_rate.interrupt_after(conn, _MOTION_READ_CEILING_S)
        return motion_rate.compute_reference(conn, camera, time.time())
    finally:
        conn.close()


async def _motion_reference(app_state: Any, camera: str, deadline_s: float) -> float | None:
    """The camera's `rate_reference`, cached per camera (never raises)."""
    settings = app_state.settings
    gate = _motion_reference_gate(app_state)

    async def _compute() -> float | None:
        return await _gated_read(
            gate,
            lambda: _read_motion_reference(settings, camera),
            timeout_s=_MOTION_REFERENCE_QUEUE_TIMEOUT_S,
        )

    return await _motion_reference_cache(app_state).get(camera, _compute, deadline_s=deadline_s)


async def _motion_absolute(
    request: Request, camera: str, start: float, end: float, scale: float
) -> dict[str, Any] | None:
    """The additive `/v1/motion` fields, or None when the window could not be
    read within `_MOTION_RATE_DEADLINE_S` (the response then has exactly the
    old shape). `rate_reference` alone may be missing (not computed yet, or
    too little recorded). Never raises, cancellation aside."""
    state = request.app.state
    settings = state.settings
    deadline_s = _MOTION_RATE_DEADLINE_S
    started = time.monotonic()
    # Both reads start now and share the deadline.
    reference = asyncio.ensure_future(_motion_reference(state, camera, deadline_s))
    try:
        rate, recorded = await _gated_read(
            _motion_rate_gate(state),
            lambda: _read_motion_rate(settings, camera, start, end, scale),
            timeout_s=deadline_s,
        )
    except asyncio.TimeoutError:
        logger.info(
            "motion: rate read for %s missed its %.2fs deadline; answering without it",
            camera, deadline_s,
        )
        return None
    except Exception as exc:  # noqa: BLE001 -- the absolute series is best-effort
        logger.warning(
            "motion: rate read for %s failed after %.2fs: %r",
            camera, time.monotonic() - started, exc,
        )
        return None
    body: dict[str, Any] = {"rate": rate, "recorded": recorded}
    ref = await reference
    if ref is not None:
        body["rate_reference"] = ref
    body["rate_unit"] = motion_rate.RATE_UNIT
    return body


@router.get("/motion/{camera}")
async def motion(camera: str, start: float, end: float, scale: float, request: Request) -> Any:
    """Total motion (§4.6) -- any `scale`, always covering the full requested
    `[start, end)`, zero-filled where there is genuinely no data. Fixes
    Frigate's two measured cliffs (all-zero wide scale, short-window
    truncation) by fetching at a safe scale and aggregating ourselves.

    Additive, present only when they could be read in time: `rate`,
    `recorded`, `rate_reference` and `rate_unit`, an absolute series from
    `frigate.db` that is comparable between windows of one camera."""
    _require_series(start, end, scale)
    await _require_known_camera(request, camera)
    (values, unavailable), absolute = await asyncio.gather(
        _fetch_and_aggregate_motion(request, camera, start, end, scale),
        _motion_absolute(request, camera, start, end, scale),
    )
    body: dict[str, Any] = {"start": start, "interval": scale, "values": values}
    if unavailable:
        body["motion_unavailable"] = True
    if absolute is not None:
        body.update(absolute)
    MotionResponse.model_validate(body)
    return body


#: `annotation_offset` cache: (config mtime, epoch, offset seconds) per camera.
#: The config is a file read + YAML parse and the override is a DB row, and
#: /v1/reel is called on a 10 s cadence per open reel -- once per camera per
#: config edit (or per Settings-page apply, which bumps the epoch) is enough.
#: The real cache lives in `analysis.clock_offset` (shared with
#: `encounters/service.py`'s reconciler); aliased here under its old name so
#: existing tests that reach into `scrub_routes._annotation_offset_cache`
#: keep working against the same dict object.
_annotation_offset_cache = clock_offset._cache


def invalidate_event_clock_offsets() -> None:
    """Called by the Settings apply endpoint after writing new overrides."""
    clock_offset.invalidate()


def _event_clock_offset_s(settings: Any, camera: str) -> float:
    """Seconds to add to detect-stream event times to land on the record clock.

    Thin wrapper over `analysis.clock_offset.event_clock_offset_s` -- kept as
    a module-level name here since every call site in this file already uses
    it, and `encounters/service.py` imports the shared helper directly.
    """
    return clock_offset.event_clock_offset_s(settings, camera)


def _event_clock_shift(settings: Any, camera: str) -> clock_offset.ClockShift:
    """The full detect-to-picture shift for `camera`: the constant above plus
    the recording segments' own sub-second clock error
    (`analysis.clock_offset.ClockShift`)."""
    return clock_offset.event_clock_shift(settings, camera)


def _constant_shift(camera: str, offset_s: float) -> clock_offset.ClockShift:
    return clock_offset.ClockShift(camera=camera, constant_s=offset_s)


# Path-summary tuning (§4.5). Drift is capped so a thousands-of-points
# trajectory ships as a handful of numbers; dwell is "stayed within
# _DWELL_RADIUS (normalized frame units) for at least _DWELL_MIN_S".
_PATH_MAX_DRIFT_POINTS = 16
_PATH_MIN_POINTS = 3
_PATH_MIN_DURATION_S = 5.0
_DWELL_RADIUS = 0.05
_DWELL_MIN_S = 10.0
_DWELL_MAX_SPANS = 4


def _path_summary(
    parsed: dict[str, Any], offset_s: float | clock_offset.ClockShift
) -> dict[str, Any] | None:
    """`data.path_data` -> {"drift": [[t, x], ...], "dwell": [[t0, t1], ...]}.

    Timestamps are shifted onto the record clock like start/end. Purely a
    function of the stored path (deterministic -- the reel body is ETagged on
    content, so any instability here would bust the client cache every poll).
    """
    shift = (
        offset_s
        if isinstance(offset_s, clock_offset.ClockShift)
        else _constant_shift("", offset_s)
    )
    points = db.parse_path_data(parsed.get("path_data"))
    if len(points) < _PATH_MIN_POINTS:
        return None
    if points[-1][2] - points[0][2] < _PATH_MIN_DURATION_S:
        return None

    stride = max(1, -(-len(points) // _PATH_MAX_DRIFT_POINTS))  # ceil division
    sampled = points[::stride]
    if sampled[-1] != points[-1]:
        sampled.append(points[-1])  # always keep the exit position
    drift = [[round(shift.shift(t), 3), round(x, 4)] for x, _y, t in sampled]

    dwell: list[list[float]] = []
    anchor_x, anchor_y, anchor_t = points[0]
    last_t = anchor_t
    for x, y, t in points[1:]:
        if abs(x - anchor_x) <= _DWELL_RADIUS and abs(y - anchor_y) <= _DWELL_RADIUS:
            last_t = t
            continue
        if last_t - anchor_t >= _DWELL_MIN_S:
            dwell.append([round(shift.shift(anchor_t), 3), round(shift.shift(last_t), 3)])
            if len(dwell) >= _DWELL_MAX_SPANS:
                break
        anchor_x, anchor_y, anchor_t = x, y, t
        last_t = t
    if len(dwell) < _DWELL_MAX_SPANS and last_t - anchor_t >= _DWELL_MIN_S:
        dwell.append([round(shift.shift(anchor_t), 3), round(shift.shift(last_t), 3)])

    return {"drift": drift, "dwell": dwell}


# A continuation must start within this many seconds after the event does
# (matches the crosscam visit dedup_window_s: real visits fire on the next
# camera within seconds).
_CONTINUES_WINDOW_S = 60.0


def _attach_continuations(
    conn: Any,
    settings: Any,
    camera: str,
    events: list[dict[str, Any]],
) -> None:
    """Fill each event's `continues` with the same visit's next appearance
    on another camera: {"camera", "event_id", "start"} or None.

    One query for the whole window, matched in memory. Cross-camera time
    comparison happens on the record clock: every candidate start is shifted
    by ITS OWN camera's offset (offsets are per camera), and the returned
    `start` stays on the target camera's record clock -- that is the time the
    app scrubs to after switching.
    """
    if not events:
        return
    win_start = min(e["start"] for e in events)
    win_end = max((e["end"] or e["start"]) for e in events) + _CONTINUES_WINDOW_S
    # Query bounds are detect-clock and per-camera offsets vary; widen by the
    # apply endpoint's ±60 s offset cap so no candidate is clipped pre-shift
    # (the segment-clock term adds under a second on top).
    try:
        rows = conn.execute(
            "SELECT id, camera, label, start_time FROM event "
            "WHERE camera != ? AND start_time BETWEEN ? AND ? "
            "ORDER BY start_time",
            (camera, win_start - 60.0, win_end + 60.0),
        ).fetchall()
    except sqlite3.Error:
        for ev in events:
            ev["continues"] = None
        return

    candidates = []
    shifts: dict[str, clock_offset.ClockShift] = {}
    for row in rows:
        cam = row["camera"]
        cand_shift = shifts.get(cam)
        if cand_shift is None:
            cand_shift = shifts[cam] = _event_clock_shift(settings, cam)
        candidates.append(
            (cand_shift.shift(row["start_time"]), cam, row["id"], row["label"])
        )
    candidates.sort()

    for ev in events:
        ev_start = ev["start"]
        ev_end = ev["end"] if ev["end"] is not None else ev_start
        best: dict[str, Any] | None = None
        for cand_start, cand_camera, cand_id, cand_label in candidates:
            if cand_label != ev["label"] or cand_start < ev_start:
                continue
            if cand_start > ev_end + _CONTINUES_WINDOW_S:
                break
            best = {
                "camera": cand_camera,
                "event_id": cand_id,
                "start": round(cand_start, 3),
            }
            break  # candidates are sorted: first hit is the earliest
        ev["continues"] = best


def _events_json(
    conn: Any,
    camera: str,
    start: float,
    end: float,
    offset_s: float = 0.0,
    shift: clock_offset.ClockShift | None = None,
) -> list[dict[str, Any]]:
    if shift is None:
        shift = _constant_shift(camera, offset_s)
    offset_s = shift.constant_s
    margin = shift.max_dev_s
    cols = {r[1] for r in conn.execute("PRAGMA table_info(event)")}
    # The window bounds arrive on the record clock; the DB stores detect-clock
    # times, so the query shifts the bounds down and the results back up. A
    # time-dependent shift widens the query by its bound and filters after
    # shifting; a constant one (margin 0) runs exactly the old query.
    rows = conn.execute(
        "SELECT * FROM event WHERE camera = ? AND start_time < ? "
        "AND (end_time IS NULL OR end_time > ?) ORDER BY start_time",
        (camera, end - offset_s + margin, start - offset_s - margin),
    ).fetchall()
    out = []
    for row in rows:
        ev_start = shift.shift(row["start_time"])
        ev_end = shift.shift(row["end_time"]) if row["end_time"] is not None else None
        if margin and (ev_start >= end or (ev_end is not None and ev_end <= start)):
            continue
        zones_raw = row["zones"] if "zones" in cols else None
        try:
            zones = json.loads(zones_raw) if zones_raw else []
        except (json.JSONDecodeError, TypeError):
            zones = []
        # Decode the `data` blob once per row; it feeds both the score lookup
        # and the path summary (path_data runs to thousands of points).
        parsed: dict[str, Any] = {}
        if "data" in cols and row["data"]:
            try:
                loaded = json.loads(row["data"])
                parsed = loaded if isinstance(loaded, dict) else {}
            except (json.JSONDecodeError, TypeError):
                parsed = {}
        score = db.event_top_score(row, parsed=parsed if "data" in cols else None)
        out.append(
            {
                "id": row["id"],
                "label": row["label"],
                "zones": zones,
                "start": ev_start,
                # events[].end is nullable and null means "still in progress"
                # (§4.5) -- must not synthesize a placeholder timestamp.
                "end": ev_end,
                "score": score,
                # Who, and whether there is anything to open. Column-gated the
                # same way `zones` is: these are read straight off Frigate's
                # schema, and a Frigate that has not got them yet should give a
                # reel without sub-labels rather than a 500.
                "sub_label": row["sub_label"] if "sub_label" in cols else None,
                "has_clip": bool(row["has_clip"]) if "has_clip" in cols else False,
                "has_snapshot": (
                    bool(row["has_snapshot"]) if "has_snapshot" in cols else False
                ),
                # Trajectory digest for the wheel's wiggle/dwell rendering;
                # null when the blob is missing or too short to say anything.
                "path": _path_summary(parsed, shift),
                # Frigate's own `data.box` ([x, y, w, h], 0..1 of the detect
                # frame), served as stored -- never recomputed. Null when
                # Frigate recorded none or the value is malformed.
                "box": _event_box(parsed),
            }
        )
    return out


def _event_box(parsed: dict[str, Any]) -> list[float] | None:
    """`data.box` when it is four finite numbers, else None."""
    raw = parsed.get("box")
    if not isinstance(raw, list) or len(raw) != 4:
        return None
    box: list[float] = []
    for v in raw:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return None
        box.append(float(v))
    return box


def _reviews_json(
    conn: Any,
    camera: str,
    start: float,
    end: float,
    offset_s: float = 0.0,
    shift: clock_offset.ClockShift | None = None,
) -> list[dict[str, Any]]:
    """Frigate's own alert/detection decision for a window.

    This is `reviewsegment`, not `event`: the severity here is what drove (or
    did not drive) a notification, and it is the one signal on the reel that
    separates routine traffic from the thing you were meant to look at. Scores
    cannot do that job on this fleet -- the Frigate+ model is bimodal and high
    (measured p10 0.83, median 0.87), so confidence is nearly constant across
    every event and carries no separation at all.

    `detections` travels because it is the join back to `events[]`: it is what
    lets a client answer "which tracks caused this alert" without a second
    query.

    Returns `[]` rather than raising when the table is absent, so a Frigate
    without it degrades to a reel with no severity spine instead of a broken
    endpoint -- the same forward/backward posture as the column gating above.
    """
    if shift is None:
        shift = _constant_shift(camera, offset_s)
    offset_s = shift.constant_s
    margin = shift.max_dev_s
    try:
        rows = conn.execute(
            "SELECT id, start_time, end_time, severity, data FROM reviewsegment "
            "WHERE camera = ? AND start_time < ? "
            "AND (end_time IS NULL OR end_time > ?) ORDER BY start_time",
            (camera, end - offset_s + margin, start - offset_s - margin),
        ).fetchall()
    except sqlite3.Error:
        return []

    out = []
    for row in rows:
        rv_start = shift.shift(row["start_time"])
        rv_end = shift.shift(row["end_time"]) if row["end_time"] is not None else None
        if margin and (rv_start >= end or (rv_end is not None and rv_end <= start)):
            continue
        try:
            data = json.loads(row["data"]) if row["data"] else {}
        except (json.JSONDecodeError, TypeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        out.append(
            {
                "id": row["id"],
                "start": rv_start,
                # Nullable for the same reason events[].end is: a segment that
                # has not closed has no end, and inventing one asserts an exit.
                "end": rv_end,
                "severity": row["severity"],
                "objects": data.get("objects") or [],
                "zones": data.get("zones") or [],
                "detections": data.get("detections") or [],
            }
        )
    return out


async def compose_reel(
    request: Request,
    settings: Any,
    camera: str,
    start: float,
    end: float,
    motion_scale: float,
) -> dict[str, Any]:
    """Build the `/v1/reel/{camera}` body (§4.5) without the HTTP wrapper --
    shared by `reel()` and `/v1/timeline`, which composes several lanes in
    one request.

    Nothing here touches sqlite on the event loop: the Frigate-DB reads
    (coverage, events, continuations, reviews -- plus the clock-offset lookup,
    which may parse the Frigate config and read the sidecar) run on one worker
    thread with their own connection, the scrub-bucket read on another via
    `db.with_sidecar`, and the motion fetch is async and deadline-bounded
    (`_reel_motion`). All three run concurrently, so a reel costs the slowest
    of them -- not their sum -- and several windows requested at once (an
    arrival asks for up to five) don't queue behind one another on the loop.
    """
    if camera not in await known_cameras_async(request.app.state, settings):
        raise HTTPException(
            status_code=404,
            detail={"error": _ERR_CAMERA_UNKNOWN, "message": f"no such camera: {camera}"},
        )

    def _frigate_reads() -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        conn = db.open_frigate_ro(settings.frigate.db_path)
        try:
            coverage_result = db.recording_coverage(conn, camera, start, end, now=time.time())
            shift = _event_clock_shift(settings, camera)
            events = _events_json(conn, camera, start, end, shift=shift)
            _attach_continuations(conn, settings, camera, events)
            # Review segments come off the detect stream too -- same clock shift.
            reviews = _reviews_json(conn, camera, start, end, shift=shift)
        finally:
            conn.close()
        return coverage_result, events, reviews

    (coverage_result, events, reviews), bucket_rows, (motion_values, motion_unavailable) = (
        await asyncio.gather(
            asyncio.to_thread(_frigate_reads),
            db.with_sidecar(
                settings.sidecar.db_path,
                lambda conn: db.list_scrub_buckets(conn, camera, start, end),
            ),
            _reel_motion(request, camera, start, end, motion_scale),
        )
    )

    # SpeciesNet's second opinion, for the animal events classified so far.
    animal_ids = [
        e["id"] for e in events if e["label"] in settings.wildlife.event_labels
    ]
    species = (
        await db.with_sidecar(
            settings.sidecar.db_path, lambda conn: event_species.for_events(conn, animal_ids)
        )
        if animal_ids
        else {}
    )
    for e in events:
        e["species"] = species.get(e["id"])

    # Same exclusion `/v1/scrub/{camera}/coverage` applies -- without it, a
    # window covered by both a decode tier and an overlapping derived tier
    # double-reports `frames` for the same span.
    bucket_rows = grid.exclude_derived_buckets(bucket_rows, settings.scrub.derived_intervals_s)

    frames = [
        {
            "start": r["start_ts"],
            "interval": r["interval_s"],
            "count": round((min(r["end_ts"], end) - r["start_ts"]) / r["interval_s"]),
        }
        for r in bucket_rows
    ]

    body: dict[str, Any] = {
        "queried": [start, end],
        "recorded": coverage_result["recorded"],
        "latest_segment_end": coverage_result["latest_segment_end"],
        "authoritative_through": coverage_result["authoritative_through"],
        "frames": frames,
        "motion": {"start": start, "interval": motion_scale, "values": motion_values},
        "events": events,
        "reviews": reviews,
    }
    if motion_unavailable:
        body["motion_unavailable"] = True
    return body


@router.get("/reel/{camera}", responses={200: {"model": ReelResponse}})
async def reel(
    camera: str, start: float, end: float, request: Request, motion_scale: float = 10.0
) -> Any:
    """One call per reel window (§4.5) -- collapses coverage + scrub buckets +
    motion + events into one response with one cache lifetime."""
    settings = request.app.state.settings
    _require_series(start, end, motion_scale)
    body = await compose_reel(request, settings, camera, start, end, motion_scale)
    ReelResponse.model_validate(body)
    return _etagged(request, body)


#: `max_severity` values `/v1/highlights` passes through, with their rank.
#: Anything else (or no key: the event was in no review segment) is omitted
#: from the item.
_SEVERITY_RANK = {"alert": 2, "detection": 1}


def _cluster_highlights(
    highlights: list[dict[str, Any]], cluster_s: float
) -> list[dict[str, Any]]:
    """Collapse runs of highlights into one destination each.

    One person walking past a camera emits three or four events -- measured
    across three cameras, 40-50% of consecutive highlights are under 45s apart
    -- so a naive "jump to the next highlight" presses the same person four
    times. The gap is measured end-to-start, so a long event followed closely
    by another counts as continuing rather than as a new destination.

    `highlights` must be in ascending start order; the result keeps that order.
    """
    if cluster_s <= 0 or not highlights:
        return highlights

    def _extent(item: dict[str, Any]) -> float:
        """Where an item finishes, treating in-progress as still at its start."""
        return cast(float, item["start"] if item["end"] is None else item["end"])

    clusters: list[dict[str, Any]] = []
    for item in highlights:
        current = clusters[-1] if clusters else None
        if current is not None and item["start"] - _extent(current) <= cluster_s:
            # A member with no end is still running, so the destination has no
            # end either -- synthesising one would assert an exit that hasn't
            # happened, the same reason events[].end stays null in /v1/reel.
            current["end"] = (
                None
                if current["end"] is None or item["end"] is None
                else max(current["end"], item["end"])
            )
            current["events"] += 1
            # `id` stays the earliest member's (input is ascending); severity
            # is the strongest member's.
            if _SEVERITY_RANK.get(item.get("severity", ""), 0) > _SEVERITY_RANK.get(
                current.get("severity", ""), 0
            ):
                current["severity"] = item["severity"]
            # The destination is described by its most confident member.
            if (item["score"] or -1.0) > (current["score"] or -1.0):
                current["score"] = item["score"]
                current["reason"] = item["reason"]
        else:
            clusters.append({**item, "events": 1})
    return clusters


#: At most this many `/v1/highlights` reads run on worker threads at once. A
#: client walking a camera's index fires pages back to back; without a cap
#: they could fill the default thread pool that every other `to_thread` read
#: (reel, coverage, the sidecar DB) shares.
_HIGHLIGHTS_CONCURRENCY = 2

#: How long a `/v1/highlights` request may queue for one of those slots
#: before it is answered 503 with `Retry-After`. A read takes milliseconds,
#: so a wait this long means reads are stuck (a locked Frigate DB), and
#: piling more onto the queue helps no one. Kept well short of a client's
#: own request timeout, and long enough that ordinary bursts never hit it
#: (the app's index walk backs off 30 s after a failure and gives up after
#: three).
_HIGHLIGHTS_QUEUE_TIMEOUT_S = 5.0
_HIGHLIGHTS_RETRY_AFTER_S = 2

#: In-process page cache for `/v1/highlights`. Only pages whose `before` is at
#: least `_HIGHLIGHTS_CACHE_HORIZON_S` old and that hold no in-progress event
#: are kept, and only for `_HIGHLIGHTS_CACHE_TTL_S`: an old event can still be
#: deleted (by a person or by retention) or re-shifted (an event-alignment
#: change), so the response carries no HTTP caching headers and a page is at
#: most this stale.
_HIGHLIGHTS_CACHE_SIZE = 256
_HIGHLIGHTS_CACHE_TTL_S = 300.0
_HIGHLIGHTS_CACHE_HORIZON_S = 3600.0


class _PageCache:
    """A small LRU with a per-entry TTL. Lives on `app.state`, loop-only."""

    def __init__(self, size: int, ttl_s: float) -> None:
        self._size = size
        self._ttl_s = ttl_s
        self._entries: OrderedDict[Any, tuple[float, list[dict[str, Any]]]] = OrderedDict()

    def get(self, key: Any, now: float) -> list[dict[str, Any]] | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if now - entry[0] > self._ttl_s:
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return entry[1]

    def put(self, key: Any, value: list[dict[str, Any]], now: float) -> None:
        self._entries[key] = (now, value)
        self._entries.move_to_end(key)
        while len(self._entries) > self._size:
            self._entries.popitem(last=False)


def _highlights_cache(app_state: Any) -> _PageCache:
    cache = getattr(app_state, "highlights_cache", None)
    if cache is None:
        cache = app_state.highlights_cache = _PageCache(
            _HIGHLIGHTS_CACHE_SIZE, _HIGHLIGHTS_CACHE_TTL_S
        )
    return cast(_PageCache, cache)


class _Gate:
    """At most `size` holders; waiters queue in order, each for a bounded time.

    Not `asyncio.Semaphore` + `wait_for`: whether a cancelled or timed-out
    waiter can lose or keep a permit differs across the Python versions this
    runs on. Here a release hands the permit straight to the next live
    waiter, and a waiter that gives up after being handed one passes it on,
    so the count can't drift. Loop-only (no locking).
    """

    def __init__(self, size: int) -> None:
        self._free = size
        self._waiters: deque[asyncio.Future[None]] = deque()

    @property
    def free(self) -> int:
        return self._free

    async def acquire(self, timeout_s: float) -> bool:
        """True with a permit held; False if none came within `timeout_s`."""
        if self._free > 0 and not self._waiters:
            self._free -= 1
            return True
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            await asyncio.wait((waiter,), timeout=timeout_s)
        except BaseException:
            self._give_up(waiter)
            raise
        if waiter.done() and not waiter.cancelled():
            return True
        self._give_up(waiter)
        return False

    def _give_up(self, waiter: asyncio.Future[None]) -> None:
        if waiter.done() and not waiter.cancelled():
            self.release()  # handed a permit just as we left: pass it on
            return
        waiter.cancel()
        with contextlib.suppress(ValueError):
            self._waiters.remove(waiter)

    def release(self) -> None:
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                return
        self._free += 1


def _release_after(gate: _Gate, done: asyncio.Future[Any]) -> None:
    gate.release()
    if not done.cancelled():
        done.exception()  # retrieved: a read nobody awaits any more logs nothing


def _highlights_gate(app_state: Any) -> _Gate:
    gate = getattr(app_state, "highlights_gate", None)
    if gate is None:
        gate = app_state.highlights_gate = _Gate(_HIGHLIGHTS_CONCURRENCY)
    return cast(_Gate, gate)


#: When a row's `data` is plainly the JSON Python would parse the same way,
#: the two scores `event_top_score` looks for in it are cut out in SQL:
#: parsing a blob that carries the whole `path_data` in Python just to read
#: two numbers was most of a call's CPU, and it held the GIL (so the event
#: loop) while it ran. `->` returns each value's own JSON text, which Python
#: then parses exactly as it would inside the whole blob, so SQLite's float
#: conversion never gets a say. Any other row -- NULL or empty, not strict
#: JSON, not an object, carrying Python's `NaN`/`Infinity` (which `json.dumps`
#: writes and `json_valid` rejects), or naming a score key twice (SQLite reads
#: the first, Python keeps the last; `json.dumps` of a dict never writes one)
#: -- comes back with its whole `data`, parsed in Python as before.
_HIGHLIGHT_CLEAN = (
    ", CASE"
    " WHEN data IS NULL OR data = '' OR NOT json_valid(data) THEN 0"
    " WHEN json_type(data) <> 'object' THEN 0"
    " WHEN instr(data, 'NaN') > 0 OR instr(data, 'Infinity') > 0 THEN 0"
    " WHEN (SELECT count(*) - count(DISTINCT key) FROM json_each(data)"
    "       WHERE key IN ('top_score', 'score')) > 0 THEN 0"
    " ELSE 1 END AS _clean"
)
_HIGHLIGHT_COLUMNS = (
    "id, start_time, end_time, label, top_score, score, _clean, "
    "CASE WHEN _clean THEN data -> '$.top_score' END AS _data_top_score, "
    "CASE WHEN _clean THEN data -> '$.score' END AS _data_score, "
    "CASE WHEN _clean THEN data -> '$.max_severity' END AS _data_severity, "
    "CASE WHEN _clean THEN NULL ELSE data END AS data"
)

_sql_scores: bool | None = None
_sql_scores_lock = threading.Lock()


def sql_scores_supported() -> bool:
    """Whether this process's SQLite can run `_HIGHLIGHT_COLUMNS` (JSON
    functions, `->` from 3.38, materialized CTEs). Decided once, by running
    the real query shape against an in-memory table, and logged. Without it
    `/v1/highlights` parses `data` in Python, as it always did: `json_extract`
    (older) would hand Python SQLite's own float conversion instead of the
    number's text, and could change a score in its last digit.
    """
    global _sql_scores
    with _sql_scores_lock:
        if _sql_scores is None:
            probe = sqlite3.connect(":memory:")
            probe.row_factory = sqlite3.Row
            try:
                probe.execute(
                    "CREATE TABLE event (id, start_time, end_time, label, top_score, score, data)"
                )
                probe.execute(
                    "INSERT INTO event VALUES ('p', 1, 2, 'person', NULL, NULL, ?)",
                    ('{"top_score": 0.5}',),
                )
                row = probe.execute(
                    "WITH page AS MATERIALIZED (SELECT rowid AS _event_rowid, *"
                    f"{_HIGHLIGHT_CLEAN} FROM event) "
                    f"SELECT _event_rowid, {_HIGHLIGHT_COLUMNS} FROM page"
                ).fetchone()
                _sql_scores = row["_data_top_score"] == "0.5"
            except sqlite3.Error:
                _sql_scores = False
            finally:
                probe.close()
            logger.info(
                "highlights: SQLite %s -- event scores read %s",
                sqlite3.sqlite_version,
                "in SQL (data -> '$.top_score')"
                if _sql_scores
                else "by parsing data in Python (no JSON '->' support)",
            )
        return _sql_scores


def _json_value(text: Any) -> Any:
    """A `->` result (JSON text, or NULL for a missing key) as Python."""
    return None if text is None else json.loads(text)


def _row_score(row: sqlite3.Row, from_sql: bool) -> float | None:
    if from_sql and row["_clean"]:
        return db.event_top_score(
            row,
            {
                "top_score": _json_value(row["_data_top_score"]),
                "score": _json_value(row["_data_score"]),
            },
        )
    return db.event_top_score(row)


def _row_severity(row: sqlite3.Row, from_sql: bool) -> str | None:
    """`data.max_severity` if it is `alert` or `detection`, else None."""
    value: Any
    if from_sql and row["_clean"]:
        value = _json_value(row["_data_severity"])
    else:
        raw = row["data"]
        parsed: Any = None
        if raw:
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
            except (json.JSONDecodeError, TypeError):
                parsed = None
        value = parsed.get("max_severity") if isinstance(parsed, dict) else None
    return value if isinstance(value, str) and value in _SEVERITY_RANK else None


def _highlight_items(
    settings: Any, camera: str, before: float, limit: int
) -> list[dict[str, Any]]:
    """The newest-first `/v1/highlights` items before clustering/ranking.

    Synchronous -- run on a worker thread: it reads `frigate.db` and the
    segment clock (which may itself query the DB and waits on its lock).
    """
    conn = db.open_frigate_ro(settings.frigate.db_path)
    try:
        # Same clock shift as /v1/reel: `before` is record-clock, rows are
        # detect-clock -- shift the bound down, the results back up.
        shift = _event_clock_shift(settings, camera)
        margin = shift.max_dev_s
        # A time-dependent shift can move an event across `before`: read a
        # little past it, shift, filter, then cut to `limit`. With the
        # correction off (margin 0) this is exactly the old query.
        query = (camera, before - shift.constant_s + margin, limit + (20 if margin else 0))
        from_sql = sql_scores_supported()
        if from_sql:
            rows = db.newest_events(
                conn, *query, columns=_HIGHLIGHT_COLUMNS, prepare=_HIGHLIGHT_CLEAN
            )
        else:
            rows = db.newest_events(conn, *query)
        items: list[dict[str, Any]] = []
        for r in rows:
            h_start = shift.shift(r["start_time"])
            if margin and h_start >= before:
                continue
            item: dict[str, Any] = {
                "id": r["id"],
                "start": h_start,
                "end": shift.shift(r["end_time"]) if r["end_time"] is not None else None,
                "reason": r["label"],
                "score": _row_score(r, from_sql),
            }
            severity = _row_severity(r, from_sql)
            if severity is not None:
                item["severity"] = severity
            items.append(item)
            if len(items) >= limit:
                break
    finally:
        conn.close()
    return items


@router.get(
    "/highlights/{camera}",
    response_model=HighlightsResponse,
    response_model_exclude_unset=True,
)
async def highlights(
    camera: str,
    request: Request,
    before: float,
    limit: int = 10,
    order: str = "recent",
    cluster_s: float = 0.0,
) -> Any:
    """Index of interesting moments (§4.7), from `event` rows -- `reason` is a
    Frigate object label (person/car/package/...), the same vocabulary the
    client already maps to lanes.

    These are **raw events by default**, newest first: `limit` bounds the events
    considered, not the destinations returned, and one subject crossing the
    frame produces several. Two opt-in knobs, both off by default so an existing
    consumer sees no change:

    * `cluster_s` groups events within that many seconds of each other into one
      destination (`events` counts the members) -- what a "jump to the next
      interesting thing" control actually wants.
    * `order=score` ranks by peak confidence instead of recency. Recency stays
      the default because a client scanning for adjacency depends on time order.
    """
    settings = request.app.state.settings
    limit = max(1, min(limit, 100))
    if order not in ("recent", "score"):
        raise _bad_range("order must be 'recent' or 'score'")
    if cluster_s < 0:
        raise _bad_range("cluster_s must be >= 0")
    await _require_known_camera(request, camera)

    state = request.app.state
    now = time.time()
    key = (camera, before, limit)
    cache = _highlights_cache(state)
    cached = cache.get(key, now)
    if cached is None:
        gate = _highlights_gate(state)
        if not await gate.acquire(_HIGHLIGHTS_QUEUE_TIMEOUT_S):
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "upstream_busy",
                    "message": "too many highlight reads queued; retry shortly",
                },
                headers={"Retry-After": str(_HIGHLIGHTS_RETRY_AFTER_S)},
            )
        try:
            # A caller that gave up while queued gets nothing read for it.
            gone = await request.is_disconnected()
        except BaseException:
            gate.release()
            raise
        if gone:
            gate.release()
            return Response(status_code=499)
        # The permit goes back when the thread finishes, not when this
        # handler stops waiting: a cancelled request must not let a third
        # read start while its own is still running.
        work = asyncio.ensure_future(
            asyncio.to_thread(_highlight_items, settings, camera, before, limit)
        )
        work.add_done_callback(lambda done: _release_after(gate, done))
        items = await asyncio.shield(work)
        if before <= now - _HIGHLIGHTS_CACHE_HORIZON_S and all(
            h["end"] is not None for h in items
        ):
            cache.put(key, items, now)
    else:
        items = cached
    # Fresh dicts either way: clustering below builds on them, and a cached
    # page is shared.
    items = [dict(h) for h in items]

    # Clustering needs ascending order; the response is newest-first.
    items = _cluster_highlights(list(reversed(items)), cluster_s)
    items.reverse()
    if order == "score":
        items.sort(key=lambda h: (h["score"] if h["score"] is not None else -1.0), reverse=True)

    return {"highlights": items}
