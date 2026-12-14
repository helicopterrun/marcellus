"""Synthetic inputs for the site API tests and goldens (docs/site-api.md).

Everything here is made up: a fake model version, two fake cameras and a
few-byte stand-in for the model file. No real property data.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from marcellus.push.fusion import TrackPos
from marcellus.push.objects import ObjectTracker

VERSION = "0123abcdef"
USDZ_BYTES = b"FAKE-USDZ-0123456789abcdef"  # not a real archive
GLB_BYTES = b"FAKE-GLB"

SITE_APP: dict[str, Any] = {
    "version": VERSION,
    "source_commit": "abc1234",
    "model": "model.usdz",
    "frame": "synthetic frame description",
    "units": {"metersPerUnit": 1, "upAxis": "Y"},
    "bbox_m": {"min": [-10.0, 0.0, -10.0], "max": [10.0, 5.0, 10.0]},
    "meshes": 3,
    "triangles": 12,
    "cameras": [
        {"name": "cam-a", "position_m": [1.0, 3.0, 2.0], "direction": [0.0, -0.5, -1.0],
         "hfov_deg": 90.0, "calibrated": True},
        {"name": "cam-b", "position_m": [-2.0, 2.5, -4.0], "direction": [0.5, -0.25, 0.75]},
    ],
}


def write_model_dir(
    d: Path, *, glb: bool = False, mtime: float | None = None,
    meta: dict[str, Any] | None = None,
) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / "site_app.json").write_text(json.dumps(meta or SITE_APP))
    usdz = d / f"{VERSION}.usdz"
    usdz.write_bytes(USDZ_BYTES)
    if mtime is not None:
        os.utime(usdz, (mtime, mtime))
    if glb:
        (d / f"{VERSION}.glb").write_bytes(GLB_BYTES)
    return d


def tp(
    camera: str, track: str, x_ft: float, y_ft: float, *, range_ft: float,
    label: str = "person", stationary: bool = False, z_ft: float | None = 0.0,
) -> TrackPos:
    """A pack-placed track at site feet (map coords are irrelevant here)."""
    return TrackPos(
        camera=camera, track_id=track, label=label, x=0.0, y=0.0, forward_ft=range_ft,
        stationary=stationary, age_s=0.0, placed_by="site_pack", z_ft=z_ft,
        site_ft=(x_ft, y_ft),
    )


def drive(
    app: Any, tracker: ObjectTracker, t_end: float, *, seconds: float = 40.0,
    gone_after: float = 4.0,
) -> None:
    """Feed `tracker` on the 0.5 s grid up to `t_end`: a person walking east
    seen by two cameras (cam_a and cam_b, 1.5 ft apart in y), and a car seen
    by cam_a only for the first 10 s of the run, then dropped."""
    from marcellus.push import live_objects

    n = int(seconds / 0.5)
    t0 = t_end - seconds
    for i in range(n + 1):
        t = t0 + i * 0.5
        dt = t - t0
        pos = [
            tp("cam_a", "a1", 5.0 + 3.0 * dt, 2.0, range_ft=20.0),
            tp("cam_b", "b1", 5.0 + 3.0 * dt, 3.5, range_ft=30.0),
        ]
        if dt <= 10.0:
            pos.append(tp("cam_a", "a2", -8.0, -6.0, range_ft=15.0, label="car", z_ft=1.0))
        ended = tracker.update(t, pos)
        live_objects.record_lost(app, ended, t)
