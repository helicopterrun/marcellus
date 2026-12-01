"""`/tuning/masks`: motion-mask proposals, read-only (docs/motion-visibility-spec.md §7).

Per camera: where the change grids say it is always busy, where the guard says
a mask must never go, the proposed masks, and what they would have saved.
Nothing is written to Frigate from here; each proposal carries the YAML to
add by hand. Compute is `analysis/mask_proposals.py`.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from marcellus import db, zones
from marcellus.analysis import mask_proposals as mp
from marcellus.routes._cache import ttl_page_cache
from marcellus.scrub import change, grid
from marcellus.scrub.change_pass import read_blob

router = APIRouter(tags=["tuning-masks"])

#: How many of a camera's newest gridded sheets to search for a day and a
#: night frame to draw the overlay on.
_FRAME_SEARCH_SHEETS = 400


def _frames(sidecar: sqlite3.Connection, cache_dir: Path, camera: str) -> dict[str, str]:
    """Newest day and night frame as cell-image URLs (`/v1/.../cell/{i}`),
    picked by the night bit the change pass recorded for each frame."""
    found: dict[str, str] = {}
    rows = sidecar.execute(
        "SELECT c.start_ts, c.interval_s, c.count, c.path, "
        "(SELECT s.path FROM scrub_sheets s WHERE s.camera = c.camera AND s.start_ts = c.start_ts "
        " AND s.interval_s = c.interval_s ORDER BY s.count DESC LIMIT 1) AS sheet_path, "
        "(SELECT MAX(s.count) FROM scrub_sheets s WHERE s.camera = c.camera "
        " AND s.start_ts = c.start_ts AND s.interval_s = c.interval_s) AS sheet_count "
        "FROM change_sheets c WHERE c.camera = ? ORDER BY c.start_ts DESC LIMIT ?",
        (camera, _FRAME_SEARCH_SHEETS),
    ).fetchall()
    for row in rows:
        if row["sheet_path"] is None:
            continue
        try:
            data = read_blob(cache_dir / row["path"])
        except (OSError, EOFError):
            continue
        n = min(row["count"], row["sheet_count"])
        for i, (status, night, _score, _bits) in reversed(
            list(enumerate(change.iter_packed(data)))[:n]
        ):
            regime = "night" if night else "day"
            if regime in found or status != change.STATUS_OK:
                continue
            url = grid.sheet_url(
                camera, row["start_ts"], row["interval_s"], row["sheet_count"],
                ext=Path(row["sheet_path"]).suffix,
            )
            found[regime] = f"{url}/cell/{i}"
        if len(found) == 2:
            break
    return found


def _view(settings: Any, camera: str) -> dict[str, Any]:
    sidecar = db.open_sidecar(settings.sidecar.db_path)
    frigate = db.open_frigate_ro(settings.frigate.db_path)
    try:
        result = mp.propose(settings, sidecar, frigate, camera)
        preview = mp.preview(settings, sidecar, frigate, result) if result.proposals else {}
        frames = _frames(sidecar, Path(settings.scrub.cache_dir), camera)
    finally:
        sidecar.close()
        frigate.close()
    n = result.grid_w * result.grid_h
    shares = {reg: sh for reg, (_, sh) in result.regimes.items()}
    peak = max((max(sh) for sh in shares.values() if sh), default=0.0) or 1.0
    proposals = []
    for p in result.proposals:
        proposals.append({
            "id": p.id,
            "cells": len(p.cells),
            "area": p.area,
            "activity": p.activity,
            "polygons": p.polygons,
            "coordinates": p.coordinates(),
            "label": int(p.id.rsplit("_", 1)[-1]),
            "anchor": min(p.polygons[0], key=lambda xy: (xy[1], xy[0])),
        })
    return {
        "result": result,
        "n_cells": n,
        "shares": shares,
        "share_peak": peak,
        "guarded": sorted(result.guarded),
        "noisy": sorted(result.noisy),
        "existing": {k: list(v) for k, v in result.existing_masks.items()},
        "proposals": proposals,
        "preview": preview,
        "frames": frames,
    }


@router.get("/tuning/masks", response_class=HTMLResponse)
@ttl_page_cache(seconds=300)
def masks_view(request: Request, camera: str | None = None) -> Any:
    settings = request.app.state.settings
    templates = request.app.state.templates
    cameras: list[str] = []
    error: str | None = None
    view: dict[str, Any] | None = None
    status_code = 200
    if settings.change.enabled:
        try:
            conn = db.open_sidecar(settings.sidecar.db_path)
            try:
                have = {
                    r[0] for r in conn.execute("SELECT DISTINCT camera FROM change_rollup")
                }
            finally:
                conn.close()
            configured = zones.configured_camera_names(settings.frigate.config_path)
            cameras = sorted(have & configured if configured is not None else have)
            if cameras:
                camera = camera if camera in cameras else cameras[0]
                view = _view(settings, camera)
        except Exception as exc:  # noqa: BLE001 -- surface, don't 500, like /motion
            error = str(exc)
            status_code = 503
    return templates.TemplateResponse(
        request,
        "tuning_masks.html",
        {
            "enabled": settings.change.enabled,
            "cameras": cameras,
            "camera": camera or "",
            "view": view,
            "error": error,
            "noise_max_share": settings.change.noise_max_share,
            "tuning": settings.tuning,
            "counts": {},
        },
        status_code=status_code,
    )
