"""Builds a small synthetic site pack (v3) for tests: a made-up 60 x 60 ft yard.

Site frame: x east, y north, z up, feet; the grid spans -30..30 in both axes.

* flat ground at z = 0 (walkable);
* a sloped terrain patch (x 10..20, y -10..0) rising 0.1 ft per ft eastward,
  stored with bilinear corner heights;
* one wall: an oriented box 16 ft long, 0.5 ft thick, 4 ft high, not walkable;
* one elevated pad (x -22..-14, y 10..18) at 8..8.5 ft with open space under
  it, like a canopy;
* three made-up cameras: cam_a (south edge, looking north), cam_b (north
  edge, below the pad, looking south, slight fisheye and roll), cam_c.
"""

from __future__ import annotations

import array
import base64
import json
import math
from pathlib import Path
from typing import Any

NX = NY = 120
CELL = 0.5
ORIGIN = -30.0
UNIT = 0.01

WALL = (0.0, 0.0, 8.0, 0.25, 0.2, 0.0, 4.0, 0.0)  # cx, cy, hx, hy, angle, z_lo, z_hi, walkable

CAMERAS: dict[str, dict[str, Any]] = {
    "cam_a": {
        "x": 0.0, "y": -25.0, "z": 10.0, "azimuth": 0.0, "tilt": 25.0, "roll": 0.0,
        "hfov": 90.0, "fisheye": 0.0, "width": 1920, "height": 1080, "fit_px": 2.0,
        "calibrated": True,
    },
    "cam_b": {
        "x": -18.0, "y": 28.0, "z": 6.0, "azimuth": 180.0, "tilt": 10.0, "roll": 1.5,
        "hfov": 80.0, "fisheye": 0.2, "width": 1920, "height": 1080, "fit_px": 4.0,
        "calibrated": True,
    },
    "cam_c": {
        "x": 25.0, "y": -5.0, "z": 7.0, "azimuth": 270.0, "tilt": 20.0, "roll": 0.0,
        "hfov": 100.0, "fisheye": 0.0, "width": 1280, "height": 720, "fit_px": 9.0,
        "calibrated": False,
    },
}


def _terrain(x: float, y: float) -> float:
    """Terrain height (ft) of the sloped patch, else 0."""
    return 0.1 * (x - 10.0) if 10.0 <= x <= 20.0 and -10.0 <= y <= 0.0 else 0.0


def _b64(code: str, values: list[float] | list[int]) -> str:
    return base64.b64encode(array.array(code, values).tobytes()).decode()


def build_pack_dict(*, calibrated: dict[str, bool] | None = None) -> dict[str, Any]:
    counts: list[int] = []
    iv: list[int] = []
    flags: list[int] = []
    tc: list[int] = []
    box_cells: dict[int, list[int]] = {}
    cx, cy, hx, hy, ang = WALL[:5]
    corners = [
        (cx + sx * hx * math.cos(ang) - sy * hy * math.sin(ang),
         cy + sx * hx * math.sin(ang) + sy * hy * math.cos(ang))
        for sx in (-1, 1) for sy in (-1, 1)
    ]
    bx0, bx1 = min(p[0] for p in corners), max(p[0] for p in corners)
    by0, by1 = min(p[1] for p in corners), max(p[1] for p in corners)
    for j in range(NY):
        for i in range(NX):
            x0, y0 = ORIGIN + i * CELL, ORIGIN + j * CELL
            cell: list[tuple[int, int, int]] = []
            patch = x0 >= 10.0 and x0 + CELL <= 20.0 and y0 >= -10.0 and y0 + CELL <= 0.0
            if patch:
                hs = [round(_terrain(x0 + u * CELL, y0 + v * CELL) / UNIT)
                      for v in (0, 1) for u in (0, 1)]
                tc.extend(hs)
                cell.append((-2000, max(hs), 3))
            else:
                cell.append((-2000, 0, 1))
            if x0 >= -22.0 and x0 + CELL <= -14.0 and y0 >= 10.0 and y0 + CELL <= 18.0:
                cell.append((800, 850, 1))
            counts.append(len(cell))
            for lo, hi, f in cell:
                iv.extend((lo, hi))
                flags.append(f)
            if x0 + CELL > bx0 and x0 < bx1 and y0 + CELL > by0 and y0 < by1:
                box_cells.setdefault(j * NX + i, []).append(0)
    bcounts = [len(box_cells.get(k, [])) for k in range(NX * NY)]
    bids = [b for k in range(NX * NY) for b in box_cells.get(k, [])]
    cams = {n: dict(c) for n, c in CAMERAS.items()}
    for name, val in (calibrated or {}).items():
        cams[name]["calibrated"] = val
    return {
        "version": 3, "units": "ft", "generated": "2026-01-01T00:00:00Z",
        "source_commit": "synthetic", "cameras": cams,
        "columns": {
            "nx": NX, "ny": NY, "origin_x": ORIGIN, "origin_y": ORIGIN, "cell_ft": CELL,
            "z_unit_ft": UNIT, "counts": _b64("h", counts), "iv": _b64("h", iv),
            "flags": _b64("B", flags), "tc": _b64("h", tc),
        },
        "solids": {
            "n": 1, "boxes": _b64("f", list(WALL)), "counts": _b64("h", bcounts),
            "ids": _b64("h", bids),
        },
    }


def write_pack(path: Path, **kw: Any) -> Path:
    path.write_text(json.dumps(build_pack_dict(**kw)))
    return path
