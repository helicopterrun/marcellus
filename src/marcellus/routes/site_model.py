"""`/v1/site/model*` and `/v1/site/objects/live` (docs/site-api.md).

The model routes serve a prebuilt 3D model of the site from
`site_model.model_dir` (never loaded into memory beyond the small
`site_app.json`); the live route reads the in-process `ObjectTracker` once,
synchronously, and never touches the database.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response

from marcellus.errors import error_detail
from marcellus.models.wire import SiteLiveResponse, SiteModelResponse
from marcellus.push import live_objects, site_pack

router = APIRouter(prefix="/v1/site", tags=["site"])

#: Known model formats, in the order `files` lists them.
FORMATS: dict[str, str] = {"usdz": "model/vnd.usdz+zip", "glb": "model/gltf-binary"}
_VERSION_RE = re.compile(r"^[0-9A-Za-z]{1,64}$")
_FILENAME_RE = re.compile(r"^([0-9A-Za-z]{1,64})\.([a-z0-9]{1,8})$")
FEET_TO_MODEL = "X=x*0.3048, Y=z*0.3048, Z=-y*0.3048"
IMMUTABLE = "private, max-age=31536000, immutable"

_sha_cache: dict[str, tuple[int, int, str]] = {}


def _sha256(path: Path, st: os.stat_result) -> str:
    """sha256 of a file, streamed; cached by (mtime_ns, size)."""
    key = str(path)
    hit = _sha_cache.get(key)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    digest = h.hexdigest()
    _sha_cache[key] = (st.st_mtime_ns, st.st_size, digest)
    return digest


def _nums(v: Any, n: int) -> list[float] | None:
    if (
        isinstance(v, list) and len(v) == n
        and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v)
    ):
        return [float(x) for x in v]
    return None


def current_version(model_dir: str) -> str | None:
    """The version in `<model_dir>/site_app.json`, or None. Cheap (small JSON)."""
    meta = _read_meta(model_dir)
    return meta["version"] if meta else None


def _read_meta(model_dir: str) -> dict[str, Any] | None:
    if not model_dir:
        return None
    try:
        with open(Path(model_dir) / "site_app.json", "rb") as fh:
            data = json.loads(fh.read(4 << 20))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    version = data.get("version")
    if not isinstance(version, str) or not _VERSION_RE.match(version):
        return None
    return data


def resolve_geo(settings: Any) -> dict[str, float] | None:
    """The property's location for the model answer: `site_model.geo`, each of
    latitude/longitude falling back to `encounters`. None unless both resolve
    (the key is then omitted, not null). Rounded to 4 places (~10 m)."""
    geo = settings.site_model.geo
    lat = geo.latitude if geo.latitude is not None else settings.encounters.latitude
    lon = geo.longitude if geo.longitude is not None else settings.encounters.longitude
    if lat is None or lon is None:
        return None
    return {
        "lat": round(float(lat), 4), "lon": round(float(lon), 4),
        "north_offset_deg": float(geo.north_offset_deg),
    }


def build_metadata(model_dir: str, geo: dict[str, float] | None = None) -> dict[str, Any] | None:
    """Blocking: the `/v1/site/model` body, or None when nothing usable is
    configured (no/invalid `site_app.json`, or no `<version>.usdz`). `geo`
    (see `resolve_geo`) is added as-is when given."""
    data = _read_meta(model_dir)
    if data is None:
        return None
    version: str = data["version"]
    box = data.get("bounds_m") or data.get("bbox_m")
    lo = _nums(box.get("min"), 3) if isinstance(box, dict) else None
    hi = _nums(box.get("max"), 3) if isinstance(box, dict) else None
    if lo is None or hi is None:
        return None
    files: list[dict[str, Any]] = []
    generated = 0.0
    for ext in FORMATS:
        path = Path(model_dir) / f"{version}.{ext}"
        try:
            st = path.stat()
        except OSError:
            continue
        if not path.is_file():
            continue
        try:
            digest = _sha256(path, st)
        except OSError:
            continue
        if ext == "usdz":
            generated = st.st_mtime
        files.append({
            "format": ext, "style": "clean",
            "url": f"/v1/site/model/{version}.{ext}",
            "bytes": st.st_size, "sha256": digest,
        })
    if not any(f["format"] == "usdz" for f in files):
        return None
    cameras: list[dict[str, Any]] = []
    for cam in data.get("cameras") or []:
        if not isinstance(cam, dict) or not isinstance(cam.get("name"), str):
            continue
        pos, direction = _nums(cam.get("position_m"), 3), _nums(cam.get("direction"), 3)
        if pos is None or direction is None:
            continue
        cameras.append({"name": cam["name"], "position_m": pos, "direction": direction})
    src = data.get("source_commit")
    pack = site_pack.load()
    body: dict[str, Any] = {
        "version": version,
        "source_commit": src if isinstance(src, str) else None,
        "generated": generated,
        "pack_version": pack.pack_version if pack is not None else None,
        "frame": {"units": "m", "up": "Y", "north": "-Z", "feet_to_model": FEET_TO_MODEL},
        "bounds_m": {"min": lo, "max": hi},
        "cameras": cameras,
        "files": files,
    }
    if geo is not None:
        body["geo"] = geo
    return body


def capabilities_block(app: Any) -> dict[str, Any] | None:
    """`site` block of `/v1/capabilities`; None (block omitted) when neither
    the model nor the live objects are configured."""
    settings = app.state.settings
    model_dir = settings.site_model.model_dir
    version = current_version(model_dir) if model_dir else None
    model_ok = False
    if version is not None:
        usdz = Path(model_dir) / f"{version}.usdz"
        model_ok = usdz.is_file() and os.access(usdz, os.R_OK)
    pack_configured = bool(settings.site_model.enabled and settings.site_model.pack_path)
    if not model_dir and not pack_configured:
        return None
    return {
        "model": model_ok,
        "objects_live": bool(
            pack_configured and site_pack.load() is not None
            and getattr(app.state, "object_tracker", None) is not None
        ),
        "model_version": version if model_ok else None,
    }


def _unavailable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail=error_detail("site_model_unavailable", "no site model is available"),
    )


@router.get("/model", response_model=SiteModelResponse)
async def site_model(request: Request) -> Response:
    settings = request.app.state.settings
    body = await run_in_threadpool(
        build_metadata, settings.site_model.model_dir, resolve_geo(settings)
    )
    if body is None:
        raise _unavailable()
    # The body also carries `files`, `pack_version` and `geo`, which can change
    # without `version` changing, so the validator is a hash of the whole body.
    etag = '"' + hashlib.sha256(
        json.dumps(body, sort_keys=True).encode()
    ).hexdigest()[:16] + '"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return JSONResponse(body, headers=headers)


@router.get("/model/{filename}")
async def site_model_file(filename: str, request: Request) -> Response:
    model_dir = request.app.state.settings.site_model.model_dir
    version = current_version(model_dir)
    if version is None:
        raise _unavailable()
    m = _FILENAME_RE.match(filename)
    if m is None or m.group(1) != version or m.group(2) not in FORMATS:
        raise HTTPException(
            status_code=404, detail=error_detail("not_found", "no such model file"),
        )
    path = Path(model_dir) / f"{version}.{m.group(2)}"
    if not path.is_file():
        raise HTTPException(
            status_code=404, detail=error_detail("not_found", "no such model file"),
        )
    etag = f'"{version}"'
    headers = {"ETag": etag, "Cache-Control": IMMUTABLE}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return FileResponse(path, media_type=FORMATS[m.group(2)], headers=headers)


@router.get("/objects/live", response_model=SiteLiveResponse)
async def site_objects_live(request: Request) -> dict[str, Any]:
    """The tracker's live objects in site feet. One synchronous pass over
    in-memory state (the tracker only changes between awaits on this loop),
    no database, no file reads."""
    pack = site_pack.load()
    if pack is None:
        raise HTTPException(
            status_code=503,
            detail=error_detail("site_pack_unavailable", "no site pack is loaded"),
        )
    now = time.time()
    objects: list[dict[str, Any]] = []
    tracker = live_objects.running(request.app, now)
    if tracker is not None:
        for o in tracker.objects:
            live = o.live_members()
            if not live or o.site_ft is None or now - o.last_seen > live_objects.FRESH_S:
                continue
            heading, speed = live_objects.motion(o)
            radius = live_objects.radius_ft(o)
            objects.append({
                "id": o.id, "label": o.label,
                "x_ft": round(o.site_ft[0], 2), "y_ft": round(o.site_ft[1], 2),
                "z_ft": round(o.z_ft, 2) if o.z_ft is not None else None,
                "heading_deg": round(heading, 1) if heading is not None else None,
                "speed_fps": round(speed, 1) if speed is not None else None,
                "stationary": all(m.pos.stationary for m in live),
                "since": o.start, "last_seen": o.last_seen,
                "age_s": round(max(0.0, now - o.last_seen), 2),
                "cameras": sorted({m.camera for m in live}),
                "radius_ft": round(radius, 1) if radius is not None else None,
                "placed_by": "pack",
            })
    lost = [
        {
            **d,
            "x_ft": round(d["x_ft"], 2), "y_ft": round(d["y_ft"], 2),
            "z_ft": round(d["z_ft"], 2) if d["z_ft"] is not None else None,
        }
        for d in live_objects.lost_objects(request.app, now)
    ]
    subscriber = getattr(request.app.state, "push_subscriber", None)
    return {
        "t": now, "pack_version": pack.pack_version,
        "stale": bool(subscriber is not None and subscriber.is_stale(now=now)),
        "objects": objects, "lost": lost,
    }
