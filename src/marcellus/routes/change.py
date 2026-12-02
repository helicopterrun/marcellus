"""`/v1` change-grid reads (docs/motion-visibility-spec.md §4.2, §4.3, §4.5).

* `GET /v1/scrub/{camera}/change` -- which change-grid blobs exist for a window,
  keyed like the sheets they describe.
* `GET /v1/scrub/{camera}/change/{start}-{interval}-{count}.chg` -- one blob
  (binary, format in `scrub/change.py`), immutable, gzipped as stored.
* `GET /v1/condensed/{camera}` -- the window as change / static / unknown runs.
* `GET /v1/motion/{camera}/noise` -- per-cell "how often does this change",
  the map `ignore_noisy` uses, plus the camera's suggested `level`/`min_cells`
  (computed by the change pass, `scrub/suggest.py`).
* `GET /v1/motion/{camera}/heatmap` -- Frigate's own 16x16 per-segment
  heatmaps, bucketed: the coarse fallback where there are no change grids.
  Read from `frigate.db`, so it does not depend on `change.enabled`.

Apart from the heatmap, all of it reads what `marcellus scrub change` wrote;
nothing is computed from video here. Those routes answer 404 `not_generated`
while `change.enabled` is off, and `/v1/capabilities` says so up front.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import sqlite3
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response

from marcellus import db
from marcellus.models.wire import (
    ActivityResponse,
    ChangeGridsResponse,
    CondensedResponse,
    HeatmapResponse,
    NoiseResponse,
)
from marcellus.routes.scrub import (
    _ERR_NOT_GENERATED,
    _IMMUTABLE,
    _bad_range,
    _etagged,
    _require_known_camera,
    _require_window,
)
from marcellus.scrub import change, condensed, grid, heatmap, motion_rate, suggest
from marcellus.scrub.change_pass import read_blob

router = APIRouter(prefix="/v1", tags=["v1"])

#: /v1/condensed and /noise do real work (blob reads, big-int scans); the NVR
#: has 4 cores and runs Frigate.
_SCAN_SLOTS = 2
_scan_sem = asyncio.Semaphore(_SCAN_SLOTS)

_NOISE_CACHE_TTL_S = 600.0
_NOISE_CACHE_MAX = 64
_noise_cache: OrderedDict[tuple[str, float, int], tuple[float, condensed.NoiseMap | None]] = (
    OrderedDict()
)


def _not_generated(message: str) -> HTTPException:
    return HTTPException(status_code=404, detail={"error": _ERR_NOT_GENERATED, "message": message})


def _require_enabled(request: Request) -> Any:
    settings = request.app.state.settings
    if not settings.change.enabled:
        raise _not_generated("change grids are not enabled on this sidecar")
    return settings


def _noise_for(
    conn: Any, settings: Any, camera: str, interval: float, level: int
) -> condensed.NoiseMap | None:
    key = (camera, interval, level)
    now = time.time()
    hit = _noise_cache.get(key)
    if hit is not None and now - hit[0] < _NOISE_CACHE_TTL_S:
        _noise_cache.move_to_end(key)
        return hit[1]
    result = condensed.noise_map(
        conn, camera, interval, level, window_d=settings.change.noise_window_d, now=now
    )
    _noise_cache[key] = (now, result)
    while len(_noise_cache) > _NOISE_CACHE_MAX:
        _noise_cache.popitem(last=False)
    return result


@router.get("/scrub/{camera}/change", responses={200: {"model": ChangeGridsResponse}})
async def change_grids(
    camera: str, start: float, end: float, request: Request, interval: float | None = None
) -> Any:
    settings = _require_enabled(request)
    _require_window(start, end)
    await _require_known_camera(request, camera)
    derived = set(settings.scrub.derived_intervals_s)

    def _read(conn: Any) -> tuple[list[dict[str, Any]], dict[tuple[float, float], Any]]:
        sheets = [
            s for s in db.list_scrub_sheets(conn, camera, start, end, interval=interval)
            if s["interval_s"] not in derived
        ]
        have = {
            (r["start_ts"], r["interval_s"]): r
            for r in conn.execute(
                "SELECT * FROM change_sheets WHERE camera = ? AND start_ts < ? "
                "AND start_ts + count * interval_s > ?",
                (camera, end, start),
            ).fetchall()
        }
        return sheets, have

    sheets, have = await db.with_sidecar(settings.sidecar.db_path, _read)
    levels = len(settings.change.levels)
    grids: list[dict[str, Any]] = []
    missing: list[dict[str, float]] = []
    for s in sheets:
        iv, st = s["interval_s"], s["start_ts"]
        row = have.get((st, iv))
        covered = min(row["count"], s["count"]) if row is not None else 0
        if row is not None and covered:
            grids.append({
                "url": grid.change_url(camera, st, iv, covered),
                "start": st,
                "interval": iv,
                "count": covered,
                "grid_w": row["grid_w"],
                "grid_h": row["grid_h"],
                "levels": levels,
                "basis": "consecutive",
            })
        if covered < s["count"]:
            missing.append({"start": st + covered * iv, "end": st + s["count"] * iv})
    body = {"camera": camera, "grids": grids, "missing": missing}
    ChangeGridsResponse.model_validate(body)
    response = _etagged(request, body)
    response.headers["Cache-Control"] = "no-cache"
    return response


@router.get("/scrub/{camera}/change/{spec}")
async def change_blob(camera: str, spec: str, request: Request) -> Response:
    """One blob, truncated to the spec's `count`. Records are append-only, so
    `(start, interval, count)` always names the same bytes: immutable."""
    settings = _require_enabled(request)
    await _require_known_camera(request, camera)
    try:
        start, interval, count = grid.parse_change_spec(spec)
    except ValueError as exc:
        raise _not_generated(str(exc)) from exc
    row = await db.with_sidecar(
        settings.sidecar.db_path,
        lambda conn: conn.execute(
            "SELECT count, path FROM change_sheets WHERE camera = ? AND start_ts = ? "
            "AND interval_s = ?",
            (camera, start, interval),
        ).fetchone(),
    )
    if row is None or count < 1 or count > row["count"]:
        raise _not_generated("change grid not generated")

    def _load() -> bytes:
        return change.truncate(read_blob(Path(settings.scrub.cache_dir) / row["path"]), count)

    try:
        raw = await asyncio.to_thread(_load)
    except (OSError, EOFError, ValueError) as exc:
        raise _not_generated("change grid missing on disk") from exc
    headers = {"Cache-Control": _IMMUTABLE, "Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("accept-encoding", ""):
        body = gzip.compress(raw, compresslevel=6, mtime=0)
        headers["Content-Encoding"] = "gzip"
    else:
        body = raw
    return Response(content=body, media_type="application/octet-stream", headers=headers)


@router.get("/scrub/{camera}/activity", responses={200: {"model": ActivityResponse}})
async def change_activity(
    camera: str, start: float, end: float, request: Request, interval: float | None = None
) -> Any:
    """Per-frame "how much changed" for long spans: each gridded frame's
    4-byte record head (status/night, score, hot) without its grid -- ~1% of
    the blob bytes. The full grid is only needed for the frame on screen."""
    settings = _require_enabled(request)
    _require_window(start, end)
    await _require_known_camera(request, camera)
    cache_dir = Path(settings.scrub.cache_dir)

    def _run(conn: Any) -> dict[str, Any] | None:
        iv = interval if interval is not None else condensed.choose_interval(
            conn, camera, start, end, max_frames=condensed.MAX_ACTIVITY_FRAMES
        )
        if iv is None:
            finest = condensed.choose_interval(conn, camera, start, end)
            if finest is None:
                return None
            raise _bad_range(
                f"only the {finest:g} s tier has grids for this window, and it needs more "
                f"than {condensed.MAX_ACTIVITY_FRAMES} frames; narrow the window"
            )
        if (end - start) / iv > condensed.MAX_ACTIVITY_FRAMES:
            raise _bad_range(
                f"window needs more than {condensed.MAX_ACTIVITY_FRAMES} frames at "
                f"interval={iv:g}; narrow it or ask for a coarser interval"
            )
        runs, missing = condensed.activity(conn, cache_dir, camera, iv, start, end)
        geo = conn.execute(
            "SELECT grid_w, grid_h FROM change_sheets WHERE camera = ? AND interval_s = ? "
            "ORDER BY start_ts DESC LIMIT 1",
            (camera, iv),
        ).fetchone()
        if not runs and not missing:
            return None
        return {
            "camera": camera,
            "interval": iv,
            "grid_w": geo["grid_w"] if geo else 0,
            "grid_h": geo["grid_h"] if geo else 0,
            "format": "status:u8,score:u8,hot:u16le",
            "runs": [
                {"start": r["start"], "count": r["count"],
                 "heads": base64.b64encode(bytes(r["heads"])).decode()}
                for r in runs
            ],
            "missing": missing,
        }

    async with _scan_sem:
        body = await db.with_sidecar(settings.sidecar.db_path, _run)
    if body is None:
        raise _not_generated("no change grids cover this window")
    ActivityResponse.model_validate(body)
    response = _etagged(request, body)
    response.headers["Cache-Control"] = "no-cache"
    return response


def _parse_regions(values: list[str]) -> list[tuple[float, float, float, float]]:
    out = []
    for v in values:
        try:
            x, y, w, h = (float(p) for p in v.split(","))
        except ValueError as exc:
            raise _bad_range(f"region must be x,y,w,h (normalised): {v!r}") from exc
        if not (0 <= x <= 1 and 0 <= y <= 1 and w > 0 and h > 0):
            raise _bad_range(f"region out of range: {v!r}")
        out.append((x, y, w, h))
    return out


@router.get("/condensed/{camera}", responses={200: {"model": CondensedResponse}})
async def condensed_timeline(
    camera: str,
    start: float,
    end: float,
    request: Request,
    region: list[str] = Query(default=[]),  # noqa: B008 -- FastAPI's list-query idiom
    level: int = 2,
    min_cells: int = 2,
    ignore_noisy: bool = True,
    pad_s: float = 3.0,
    merge_gap_s: float = 10.0,
    interval: float | None = None,
) -> Any:
    settings = _require_enabled(request)
    _require_window(start, end)
    if end - start > settings.change.condensed_max_span_s:
        raise _bad_range(
            f"window longer than change.condensed_max_span_s "
            f"({settings.change.condensed_max_span_s:g} s)"
        )
    levels = len(settings.change.levels)
    if not 1 <= level <= levels:
        raise _bad_range(f"level must be 1..{levels}")
    if min_cells < 1 or pad_s < 0 or merge_gap_s < 0:
        raise _bad_range("min_cells must be >= 1; pad_s and merge_gap_s >= 0")
    regions = _parse_regions(region)
    await _require_known_camera(request, camera)
    cache_dir = Path(settings.scrub.cache_dir)
    change_cfg = settings.change

    def _run(conn: Any) -> dict[str, Any] | None:
        iv = interval if interval is not None else condensed.choose_interval(
            conn, camera, start, end
        )
        if iv is None:
            return None
        noise = _noise_for(conn, settings, camera, iv, level)
        result, ignored = condensed.scan(
            conn, cache_dir, camera, iv, start, end, level=level, min_cells=min_cells,
            regions=regions, noise=noise if ignore_noisy else None,
            noise_max_share=change_cfg.noise_max_share,
        )
        if not result.frames:
            return None
        runs = condensed.build_runs(
            result.frames, start, end, iv, pad_s=pad_s, merge_gap_s=merge_gap_s
        )
        n_cells = result.grid_w * result.grid_h
        dominated = {
            regime: bool(noise) and len(noise.noisy(regime, change_cfg.noise_max_share))
            > change_cfg.noise_max_cover * n_cells
            for regime in ("day", "night")
        } if noise is not None else {"day": False, "night": False}
        return {
            "camera": camera,
            "interval": iv,
            "level": level,
            "grid_w": result.grid_w,
            "grid_h": result.grid_h,
            "runs": runs,
            "kept_frames": sum(r.get("frames", 0) for r in runs),
            "total_frames": len(result.frames),
            "noisy_cells_ignored": ignored if ignore_noisy else {"day": 0, "night": 0},
            "noise_dominated": dominated,
        }

    async with _scan_sem:
        body = await db.with_sidecar(settings.sidecar.db_path, _run)
    if body is None:
        raise _not_generated("no change grids cover this window")
    body["noisy_cells_ignored"] = {
        "day": body["noisy_cells_ignored"].get("day", 0),
        "night": body["noisy_cells_ignored"].get("night", 0),
    }
    CondensedResponse.model_validate(body)
    response = _etagged(request, body)
    response.headers["Cache-Control"] = "no-cache"
    return response


@router.get("/motion/{camera}/noise", responses={200: {"model": NoiseResponse}})
async def motion_noise(
    camera: str, request: Request, level: int = 2, interval: float | None = None
) -> Any:
    settings = _require_enabled(request)
    levels = len(settings.change.levels)
    if not 1 <= level <= levels:
        raise _bad_range(f"level must be 1..{levels}")
    await _require_known_camera(request, camera)
    change_cfg = settings.change

    def _run(conn: Any) -> dict[str, Any] | None:
        iv = interval
        if iv is None:
            row = conn.execute(
                "SELECT interval_s FROM change_rollup WHERE camera = ? "
                "ORDER BY interval_s LIMIT 1",
                (camera,),
            ).fetchone()
            if row is None:
                return None
            iv = row["interval_s"]
        noise = _noise_for(conn, settings, camera, iv, level)
        if noise is None:
            return None
        n = noise.grid_w * noise.grid_h
        regimes = {}
        for regime, (frames, shares) in noise.regimes.items():
            noisy = noise.noisy(regime, change_cfg.noise_max_share)
            regimes[regime] = {
                "frames": frames,
                "cells": [round(s, 4) for s in shares],
                "noisy_cells": len(noisy),
                "noise_dominated": len(noisy) > change_cfg.noise_max_cover * n,
                "baseline": frames >= condensed.MIN_NOISE_BASELINE_FRAMES,
            }
        return {
            "camera": camera,
            "interval": iv,
            "level": noise.level,
            "grid_w": noise.grid_w,
            "grid_h": noise.grid_h,
            "window_d": change_cfg.noise_window_d,
            "max_share": change_cfg.noise_max_share,
            "regimes": regimes,
            **_suggestion_fields(suggest.load(conn, camera)),
        }

    async with _scan_sem:
        body = await db.with_sidecar(settings.sidecar.db_path, _run)
    if body is None:
        raise _not_generated("no change rollup for this camera yet")
    NoiseResponse.model_validate(body)
    response = _etagged(request, body)
    response.headers["Cache-Control"] = "no-cache"
    return response


def _suggestion_fields(stored: dict[str, Any] | None) -> dict[str, Any]:
    """`suggested` (null unless ready) and `suggestion` (why, plus the trials)."""
    if stored is None:
        return {"suggested": None, "suggestion": {"status": "not_computed"}}
    status = {
        k: stored.get(k)
        for k in ("status", "computed_at", "history_d", "events")
    }
    status["trials"] = stored.get("trials", [])
    suggested = None
    if stored["status"] == suggest.READY:
        suggested = {
            k: stored[k]
            for k in ("level", "min_cells", "kept_share", "event_recall", "reason",
                      "events", "interval", "window_h", "computed_at")
        }
    return {"suggested": suggested, "suggestion": status}


#: Bound on the frigate.db read plus bucketing (SQLite interrupt + the loop's
#: own check). A busy camera's full 48 h window measured well inside it.
_HEATMAP_DEADLINE_S = 3.0


@router.get("/motion/{camera}/heatmap", responses={200: {"model": HeatmapResponse}})
async def motion_heatmap(
    camera: str, start: float, end: float, request: Request, scale: float = 60.0
) -> Any:
    settings = request.app.state.settings
    _require_window(start, end)
    if scale < heatmap.MIN_SCALE_S:
        raise _bad_range(f"scale must be >= {heatmap.MIN_SCALE_S:g} s (one Frigate segment)")
    if end - start > heatmap.MAX_SPAN_S:
        raise _bad_range(f"window longer than {heatmap.MAX_SPAN_S:g} s")
    if (end - start) / scale > heatmap.MAX_BUCKETS:
        raise _bad_range(
            f"requested range needs more than {heatmap.MAX_BUCKETS} buckets at scale={scale:g}; "
            "widen scale or narrow the window"
        )
    await _require_known_camera(request, camera)

    def _read() -> dict[str, Any] | None:
        conn = db.open_frigate_ro(settings.frigate.db_path)
        try:
            if not heatmap.has_heatmap_column(conn):
                return None
            give_up = time.monotonic() + _HEATMAP_DEADLINE_S
            motion_rate.interrupt_after(conn, _HEATMAP_DEADLINE_S)
            segments = heatmap.read_segments(conn, camera, start, end)
            since = heatmap.heatmap_since(conn, camera)
        finally:
            conn.close()
        buckets = heatmap.bucket(segments, start, end, scale, deadline=give_up)
        return {
            "camera": camera,
            "start": start,
            "end": end,
            "scale": scale,
            "grid_w": heatmap.GRID,
            "grid_h": heatmap.GRID,
            "source": "frigate",
            "heatmap_since": since,
            "buckets": buckets,
        }

    try:
        async with _scan_sem:
            body = await asyncio.to_thread(_read)
    except (sqlite3.OperationalError, heatmap.Overrun) as exc:
        raise HTTPException(
            status_code=503,
            detail={"error": "upstream_unavailable", "message": f"frigate.db: {exc}"},
        ) from exc
    if body is None:
        raise _not_generated("this Frigate stores no motion heatmaps (needs 0.18+)")
    HeatmapResponse.model_validate(body)
    response = _etagged(request, body)
    response.headers["Cache-Control"] = "no-cache"
    return response
