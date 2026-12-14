"""Site pack: accurate ground positions for detections, from a prebuilt model.

An optional "site pack" is a single JSON file produced by a separate,
private modelling tool. It carries calibrated camera poses plus a compact
solid model of the site (terrain, raised pads, oriented boxes for walls and
objects). With a pack configured (`site_model:`), a detection's foot point
is placed by marching a ray from the lens through the model instead of
intersecting a flat ground plane.

Pure stdlib (no numpy). Pack format version 3, units feet, site frame
x-east / y-north / z-up:

* ``cameras[name]``: x, y, z, azimuth, tilt, roll, hfov, fisheye, width,
  height, calibrated.
* ``columns``: a grid of cells, each holding sorted solid intervals
  (hundredths of a foot), some with bilinear terrain corner heights.
* ``solids``: oriented boxes plus a per-cell list of the boxes touching it.

A ray starts at the lens and steps ``STEP`` ft at a time up to
``MAX_RANGE``. The nearest block wins; a block that came down onto the top
of a walkable interval or box is a landing, anything else a wall or object.
`place()` then decides ok / why in a fixed order: feet below the frame, too
far or off the model, lands on a wall or object, feet hidden behind
something.
"""

from __future__ import annotations

import array
import base64
import hashlib
import json
import logging
import math
import os
import sys
import threading
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

STEP = 0.25  # ft along the ray
MAX_RANGE = 150.0  # ft marched
FAR = 120.0  # ft; anything further is "too far or off the model"
HIDE_DROP = 0.03  # fraction of the frame height for the second ray
HIDE_RATIO = 0.8
START_CLEAR = 0.3  # ft; ignore blocks nearer than this to the lens

Vec = tuple[float, float, float]
Hit = tuple[float, float, float, float, bool]  # x, y, z, range, landed on walkable top


@dataclass(frozen=True)
class Placement:
    """Where a foot point lands on the site. `ok` is False when it cannot
    be trusted; `why` then says so. Coordinates are site feet; `range_ft`
    is the horizontal distance from the camera."""

    ok: bool
    x_ft: float | None
    y_ft: float | None
    z_ft: float | None
    range_ft: float | None
    why: str


@dataclass
class _Columns:
    counts: array.array[int]
    start: array.array[int]
    iv: array.array[int]
    flags: array.array[int]
    tc: array.array[int]
    tcidx: array.array[int]
    x0: float
    y0: float
    c: float
    nx: int
    ny: int
    u: float


@dataclass
class _Solids:
    counts: array.array[int]
    start: array.array[int]
    ids: array.array[int]
    boxes: array.array[float]


@dataclass
class _Pose:
    pos: Vec
    fwd: Vec
    right: Vec
    up: Vec
    image: tuple[float, float]
    fisheye: float
    f_px: float


#: Kinds of named place a pack may carry. Anything else is skipped on load so
#: a newer pack never breaks an older sidecar.
PLACE_KINDS = ("parking", "door")


@dataclass(frozen=True)
class Place:
    """A named spot on the site that a standing item snaps to: a parking bay
    or a door. Site feet; `heading_deg` is clockwise from site north (x east,
    y north, so the unit vector along it is (sin h, cos h)). The footprint is
    a rectangle centred on (x_ft, y_ft): `length_ft` runs ALONG the heading
    (a car parked heading 90 lies east-west), `width_ft` ACROSS it. Size and
    heading are optional (a door may carry neither): a missing size is zero,
    a missing heading is 0. `radius_ft` is a margin around the footprint, not
    a radius around the centre."""

    id: str
    kind: str
    x_ft: float
    y_ft: float
    z_ft: float
    heading_deg: float | None
    length_ft: float | None
    width_ft: float | None
    radius_ft: float

    def footprint_distance(self, x_ft: float, y_ft: float) -> float:
        """0 inside the footprint rectangle, else the straight distance to
        its nearest edge (feet)."""
        h = math.radians(self.heading_deg or 0.0)
        dx, dy = x_ft - self.x_ft, y_ft - self.y_ft
        along = dx * math.sin(h) + dy * math.cos(h)
        across = dx * math.cos(h) - dy * math.sin(h)
        out_a = max(0.0, abs(along) - (self.length_ft or 0.0) / 2)
        out_c = max(0.0, abs(across) - (self.width_ft or 0.0) / 2)
        return math.hypot(out_a, out_c)


@dataclass
class Pack:
    cameras: dict[str, dict[str, Any]]
    col: _Columns
    sol: _Solids
    version: int
    generated: str | None
    mtime: float
    path: str
    poses: dict[str, _Pose] = field(default_factory=dict)
    #: Optional `model_version` string the pack was built against (the site
    #: model's version), and a short content hash of the pack file itself.
    model_version: str | None = None
    content_id: str = ""
    #: The optional top-level `places` list; empty when absent.
    places: tuple[Place, ...] = ()

    def places_near(self, x_ft: float, y_ft: float, kind: str) -> list[Place]:
        """Places of `kind` whose footprint reaches (x, y) within the place's
        own `radius_ft` margin, nearest footprint first (ties: nearer centre)."""
        hits = [
            (p.footprint_distance(x_ft, y_ft), math.hypot(p.x_ft - x_ft, p.y_ft - y_ft), p)
            for p in self.places
            if p.kind == kind
        ]
        return [p for d, c, p in sorted(hits, key=lambda h: (h[0], h[1])) if d <= p.radius_ft]

    def nearest_place(self, x_ft: float, y_ft: float, kind: str) -> Place | None:
        """The place of `kind` whose footprint is nearest (0 inside it) and
        within its `radius_ft` margin, else None."""
        near = self.places_near(x_ft, y_ft, kind)
        return near[0] if near else None

    @property
    def pack_version(self) -> str | None:
        """What `/v1/site/*` reports as `pack_version`: the pack's own
        `model_version` when it declares one, else a content hash."""
        return self.model_version or self.content_id or None

    def calibrated(self, camera: str) -> bool:
        cam = self.cameras.get(camera)
        return bool(cam and cam.get("calibrated") is True)


# --------------------------------------------------------------------------
# loading
# --------------------------------------------------------------------------


def _arr(code: str, text: str) -> array.array[Any]:
    a: array.array[Any] = array.array(code)
    a.frombytes(base64.b64decode(text))
    if code in "hf" and sys.byteorder == "big":
        a.byteswap()
    return a


def _prefix(counts: array.array[int]) -> array.array[int]:
    start = array.array("i", [0]) * len(counts)
    acc = 0
    for i, n in enumerate(counts):
        start[i] = acc
        acc += n
    return start


def _num(value: Any) -> float | None:
    """A finite number (not a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _parse_place(raw: Any) -> Place | None:
    """One `places` entry; ValueError when malformed, None for an unknown kind."""
    if not isinstance(raw, dict):
        raise ValueError("not an object")
    pid, kind = raw.get("id"), raw.get("kind")
    if not isinstance(pid, str) or not pid:
        raise ValueError("missing id")
    if not isinstance(kind, str):
        raise ValueError("missing kind")
    if kind not in PLACE_KINDS:
        return None
    x, y, radius = _num(raw.get("x_ft")), _num(raw.get("y_ft")), _num(raw.get("radius_ft"))
    if x is None or y is None or radius is None or radius <= 0:
        raise ValueError("x_ft, y_ft and a positive radius_ft are required")
    optional: dict[str, float | None] = {}
    for key in ("z_ft", "heading_deg", "length_ft", "width_ft"):
        if raw.get(key) is None:
            optional[key] = None
            continue
        v = _num(raw[key])
        if v is None:
            raise ValueError(f"{key} is not a number")
        optional[key] = v
    return Place(
        id=pid, kind=kind, x_ft=x, y_ft=y, z_ft=optional["z_ft"] or 0.0,
        heading_deg=optional["heading_deg"], length_ft=optional["length_ft"],
        width_ft=optional["width_ft"], radius_ft=radius,
    )


def _parse_places(raw: Any, path: str) -> tuple[Place, ...]:
    """The pack's optional `places` list. A malformed entry is skipped and
    the whole load logs a single warning naming how many; it never fails the
    pack. Unknown kinds are skipped silently (forward compatibility)."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        logger.warning("site pack: ignoring places (not a list) in %s", path or "pack")
        return ()
    out: list[Place] = []
    bad: list[str] = []
    for i, entry in enumerate(raw):
        try:
            place = _parse_place(entry)
        except ValueError as exc:
            bad.append(f"#{i} ({exc})")
            continue
        if place is not None:
            out.append(place)
    if bad:
        logger.warning(
            "site pack: skipped %d malformed places entr%s in %s: %s",
            len(bad), "y" if len(bad) == 1 else "ies", path or "pack", "; ".join(bad[:5]),
        )
    return tuple(out)


def parse(data: dict[str, Any], *, path: str = "", mtime: float = 0.0) -> Pack:
    """Validate a decoded pack document; raises ValueError/KeyError/TypeError."""
    if data.get("version") != 3 or data.get("units") != "ft":
        raise ValueError("unsupported site pack (need version 3, units ft)")
    c, sd = data["columns"], data["solids"]
    counts = _arr("h", c["counts"])
    iv = _arr("h", c["iv"])
    flags = _arr("B", c["flags"])
    tc = _arr("h", c["tc"])
    n = sum(counts)
    if (
        len(counts) != c["nx"] * c["ny"]
        or len(iv) != 2 * n
        or len(flags) != n
        or len(tc) != 4 * sum(1 for f in flags if f & 2)
    ):
        raise ValueError("column arrays do not match the grid")
    tcidx = array.array("i", [-1]) * n
    k = 0
    for m, f in enumerate(flags):
        if f & 2:
            tcidx[m] = k
            k += 1
    col = _Columns(
        counts=counts, start=_prefix(counts), iv=iv, flags=flags, tc=tc, tcidx=tcidx,
        x0=float(c["origin_x"]), y0=float(c["origin_y"]), c=float(c["cell_ft"]),
        nx=int(c["nx"]), ny=int(c["ny"]), u=float(c["z_unit_ft"]),
    )
    bcounts, bids, boxes = _arr("h", sd["counts"]), _arr("h", sd["ids"]), _arr("f", sd["boxes"])
    if len(bcounts) != len(counts) or len(boxes) != 8 * sd["n"] or len(bids) != sum(bcounts):
        raise ValueError("solids arrays do not match the grid")
    sol = _Solids(counts=bcounts, start=_prefix(bcounts), ids=bids, boxes=boxes)
    cameras = data["cameras"]
    if not isinstance(cameras, dict):
        raise ValueError("cameras must be an object")
    gen = data.get("generated")
    mv = data.get("model_version")
    return Pack(
        model_version=mv if isinstance(mv, str) and mv else None,
        cameras=cameras, col=col, sol=sol, version=int(data["version"]),
        generated=str(gen) if gen is not None else None, mtime=mtime, path=path,
        places=_parse_places(data.get("places"), path),
    )


def load_file(path: str) -> Pack:
    """Read and validate a pack file (uncached)."""
    mtime = os.stat(path).st_mtime
    with open(path, "rb") as fh:
        raw = fh.read()
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("site pack must be a JSON object")
    pack = parse(data, path=path, mtime=mtime)
    pack.content_id = hashlib.sha256(raw).hexdigest()[:10]
    return pack


# --------------------------------------------------------------------------
# geometry
# --------------------------------------------------------------------------


def _pose(cam: dict[str, Any]) -> _Pose:
    az, tilt = math.radians(cam["azimuth"]), math.radians(cam["tilt"])
    fwd = (math.sin(az) * math.cos(tilt), math.cos(az) * math.cos(tilt), -math.sin(tilt))
    right = (math.cos(az), -math.sin(az), 0.0)
    up = (
        right[1] * fwd[2] - right[2] * fwd[1],
        right[2] * fwd[0] - right[0] * fwd[2],
        right[0] * fwd[1] - right[1] * fwd[0],
    )
    roll = math.radians(cam.get("roll", 0.0))
    cr, sr = math.cos(roll), math.sin(roll)
    right, up = (
        (cr * right[0] + sr * up[0], cr * right[1] + sr * up[1], cr * right[2] + sr * up[2]),
        (-sr * right[0] + cr * up[0], -sr * right[1] + cr * up[1], -sr * right[2] + cr * up[2]),
    )
    w, h = cam["width"], cam["height"]
    fisheye = cam.get("fisheye", 0.0)
    lam = max(1.0 - fisheye, 1e-3)
    f_px = (w / 2) * lam / math.tan(lam * math.radians(cam["hfov"]) / 2)
    return _Pose(
        pos=(cam["x"], cam["y"], cam["z"]), fwd=fwd, right=right, up=up,
        image=(float(w), float(h)), fisheye=fisheye, f_px=f_px,
    )


def _ray(p: _Pose, x_norm: float, y_norm: float) -> Vec:
    """Unit world-frame ray through a point given as 0..1 across the frame."""
    w, h = p.image
    px, py = x_norm * w - w / 2, y_norm * h - h / 2
    lam = max(1.0 - p.fisheye, 1e-3)
    r = math.hypot(px, py)
    theta = math.atan(lam * r / p.f_px) / lam
    s = math.sin(theta) / max(r, 1e-12) if r > 1e-12 else 0.0
    dx, dy, dz = px * s, -py * s, math.cos(theta)  # right, up, forward
    R, U, F = p.right, p.up, p.fwd
    return (
        dx * R[0] + dy * U[0] + dz * F[0],
        dx * R[1] + dy * U[1] + dz * F[1],
        dx * R[2] + dy * U[2] + dz * F[2],
    )


def _top(col: _Columns, m: int, k: int, x: float, y: float) -> float:
    """Top of interval m (in cell k) at a point, in feet."""
    f = col.tcidx[m]
    if f < 0:
        return col.iv[2 * m + 1] * col.u
    c, nx = col.c, col.nx
    u = (x - col.x0 - (k % nx) * c) / c
    v = (y - col.y0 - (k // nx) * c) / c
    t = col.tc
    return col.u * (
        (1 - u) * (1 - v) * t[4 * f] + u * (1 - v) * t[4 * f + 1]
        + (1 - u) * v * t[4 * f + 2] + u * v * t[4 * f + 3]
    )


def _ij(col: _Columns, x: float, y: float) -> tuple[int, int] | None:
    i, j = int((x - col.x0) // col.c), int((y - col.y0) // col.c)
    return (i, j) if 0 <= i < col.nx and 0 <= j < col.ny else None


def _box(sol: _Solids, b: int, o: Vec, d: Vec) -> tuple[float, float, bool] | None:
    """Slab test of a ray against box b in its own frame: (t_enter, t_exit, through the top)."""
    cx, cy, hx, hy, ang, zl, zh, _ = sol.boxes[8 * b : 8 * b + 8]
    ca, sa = math.cos(ang), math.sin(ang)
    px, py = o[0] - cx, o[1] - cy
    org = (px * ca + py * sa, -px * sa + py * ca, o[2])
    dr = (d[0] * ca + d[1] * sa, -d[0] * sa + d[1] * ca, d[2])
    lo, hi = (-hx, -hy, zl), (hx, hy, zh)
    t0, t1, top = -1e30, 1e30, False
    for a in range(3):
        if abs(dr[a]) < 1e-12:
            if org[a] < lo[a] or org[a] > hi[a]:
                return None
            continue
        ta, tb = (lo[a] - org[a]) / dr[a], (hi[a] - org[a]) / dr[a]
        if ta > tb:
            ta, tb = tb, ta
        if ta > t0:
            t0, top = ta, a == 2 and dr[2] < 0
        t1 = min(t1, tb)
        if t0 > t1:
            return None
    return t0, t1, top


def _march(pack: Pack, o: Vec, d: Vec) -> Hit | None:
    """First block along a ray: (x, y, z, range, landed) or None."""
    col, sol = pack.col, pack.sol
    done: set[int] = set()
    best: tuple[float, bool, bool] | None = None  # thin-box hit: (t, top face, walkable)
    t = START_CLEAR
    pt: float | None = None
    pz = 0.0
    pxy: tuple[int, int] | None = None
    hit: Hit | None = None
    x, y, z = o[0] + t * d[0], o[1] + t * d[1], o[2] + t * d[2]
    ij = _ij(col, x, y)
    inside = False
    if ij is not None:
        k = ij[1] * col.nx + ij[0]
        for m in range(col.start[k], col.start[k] + col.counts[k]):
            if col.iv[2 * m] * col.u <= z <= _top(col, m, k, x, y):
                inside = True
    while t <= MAX_RANGE:
        x, y, z = o[0] + t * d[0], o[1] + t * d[1], o[2] + t * d[2]
        ij = _ij(col, x, y)
        cells: list[tuple[int, int]] = []
        px0, py0 = x, y
        k0 = 0
        if ij is not None:
            cells = [ij]
            if pxy is not None and pxy != ij:
                cells += [
                    c for c in ((pxy[0], ij[1]), (ij[0], pxy[1]), pxy)
                    if 0 <= c[0] < col.nx and 0 <= c[1] < col.ny
                ]
            if pt is not None:
                px0, py0 = o[0] + pt * d[0], o[1] + pt * d[1]
            k0 = ij[1] * col.nx + ij[0]
            # thin boxes, exactly, in every cell the step passed through
            for i, j in cells:
                kk = j * col.nx + i
                for q in range(sol.start[kk], sol.start[kk] + sol.counts[kk]):
                    b = sol.ids[q]
                    if b in done:
                        continue
                    done.add(b)
                    r = _box(sol, b, o, d)
                    if r is None or r[1] < START_CLEAR:
                        continue
                    if r[0] < START_CLEAR:
                        continue  # the lens is inside this box: ignore it
                    if r[0] <= MAX_RANGE and (best is None or r[0] < best[0]):
                        best = (r[0], r[2], sol.boxes[8 * b + 7] > 0.5)
        if best is not None and t > best[0] + STEP:
            break
        # solid-interval columns, in the cell the sample is in and the ones the step passed through
        if ij is not None:
            cands: list[tuple[float, int, bool, float, float, float]] = []
            for i, j in cells:
                kk = j * col.nx + i
                for m in range(col.start[kk], col.start[kk] + col.counts[kk]):
                    lo, h = col.iv[2 * m] * col.u, _top(col, m, kk, x, y)
                    if pt is not None and pz > (hp := _top(col, m, kk, px0, py0)) and z <= h:
                        g0, g1 = pz - hp, z - h  # down through the top between the two samples
                        tt = pt + g0 / (g0 - g1) * (t - pt)
                        cx, cy = o[0] + tt * d[0], o[1] + tt * d[1]
                        if _ij(col, cx, cy) == (i, j) or (i, j) == ij:
                            cands.append((tt, m, bool(col.flags[m] & 1), cx, cy, o[2] + tt * d[2]))
                    elif (i, j) == ij and (lo <= z <= h or (pxy == ij and pz < lo <= z)):
                        cands.append((t, m, False, x, y, z))  # entered from the side or underneath
            if inside:
                if not any(
                    col.iv[2 * m] * col.u <= z <= _top(col, m, k0, x, y)
                    for m in range(col.start[k0], col.start[k0] + col.counts[k0])
                ):
                    inside = False
            elif cands:
                tt, _m, landed, hx, hy, hz = min(cands, key=lambda c: c[0])
                hit = (hx, hy, hz, tt, landed)
                break
        pt, pz, pxy = t, z, ij
        t += STEP
    if best is not None and (hit is None or best[0] < hit[3]):
        tb = best[0]
        return o[0] + tb * d[0], o[1] + tb * d[1], o[2] + tb * d[2], tb, bool(best[1] and best[2])
    return hit


def _place(pack: Pack, camera: str, x_norm: float, y_norm: float) -> Placement:
    cam = pack.cameras[camera]
    p = pack.poses.get(camera)
    if p is None:
        p = pack.poses.setdefault(camera, _pose(cam))
    hit = _march(pack, p.pos, _ray(p, x_norm, y_norm))
    x = y = z = rng = None
    if hit is not None:
        x, y, z = hit[0], hit[1], hit[2]
        # Range is horizontal distance from the camera (the marched ray
        # length is hit[3]; callers want ground distance).
        rng = math.hypot(hit[0] - p.pos[0], hit[1] - p.pos[1])
    if y_norm >= 0.985:
        why = "feet below the frame"
    elif hit is None or hit[3] > FAR:
        why = "too far or off the model"
    elif not hit[4]:
        why = "lands on a wall or object"
    else:
        low = _march(pack, p.pos, _ray(p, x_norm, y_norm + HIDE_DROP))
        if low is not None and low[3] < HIDE_RATIO * hit[3]:
            why = "feet hidden behind something"
        else:
            return Placement(True, x, y, z, rng, "")
    return Placement(False, x, y, z, rng, why)


# --------------------------------------------------------------------------
# cached state: configuration, mtime reload, logging once
# --------------------------------------------------------------------------

_lock = threading.Lock()
_enabled = False
_path = ""
_pack: Pack | None = None
_error: str | None = None
_mtime: float | None = None
_logged: set[tuple[str, str]] = set()


def configure(enabled: bool, pack_path: str) -> None:
    """Set from `settings.site_model` at app start. Disabled or an empty path
    means no pack (behaviour exactly as without the feature)."""
    global _enabled, _path, _pack, _error, _mtime
    with _lock:
        _enabled, _path = bool(enabled), pack_path or ""
        _pack, _error, _mtime = None, None, None
        _logged.clear()
        _fit_cache.clear()


def reset_for_tests() -> None:
    configure(False, "")


def _log_once(kind: str, msg: str) -> None:
    key = (kind, msg)
    if key not in _logged:
        _logged.add(key)
        logger.warning("site pack: %s", msg)


def load() -> Pack | None:
    """The configured pack, cached; reloaded when the file's mtime changes.
    None when disabled, missing, invalid or unsupported (logged once)."""
    global _pack, _error, _mtime
    if not _enabled or not _path:
        return None
    with _lock:
        try:
            mtime = os.stat(_path).st_mtime
        except OSError as exc:
            if _pack is not None or _mtime is not None or _error is None:
                _pack, _mtime = None, None
            _error = f"cannot read {_path}: {exc.strerror or exc}"
            _log_once("read", _error)
            return None
        if mtime == _mtime:
            return _pack
        _mtime = mtime
        try:
            _pack = load_file(_path)
            _error = None
            logger.info("site pack: loaded %s (%d cameras)", _path, len(_pack.cameras))
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            _pack = None
            _error = f"invalid pack {_path}: {exc}"
            _log_once("invalid", f"{_error} (mtime {mtime})")
        return _pack


def has_camera(camera: str) -> bool:
    pack = load()
    return pack is not None and camera in pack.cameras


def is_calibrated(camera: str) -> bool:
    pack = load()
    return pack is not None and pack.calibrated(camera)


def nearest_place(x_ft: float, y_ft: float, kind: str) -> Place | None:
    """`Pack.nearest_place` on the configured pack; None without one."""
    pack = load()
    return pack.nearest_place(x_ft, y_ft, kind) if pack is not None else None


def place(camera: str, x_norm: float, y_norm: float) -> Placement | None:
    """Foot point (0..1 across the frame) of a detection by `camera`, placed
    on the site. None when there is no pack or the camera is not in it."""
    pack = load()
    if pack is None or camera not in pack.cameras:
        return None
    return _place(pack, camera, x_norm, y_norm)


# --------------------------------------------------------------------------
# site -> floorplan mapping
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class SimilarityFit:
    """site feet (x east, y north) -> map feet (x right, y down):
    X + iY = a * (x - i*y) + t, with complex a = scale * e^{i rotation}."""

    a: complex
    t: complex
    rms_ft: float
    n: int

    @property
    def scale(self) -> float:
        return abs(self.a)

    @property
    def rotation_deg(self) -> float:
        return math.degrees(math.atan2(self.a.imag, self.a.real))

    def apply(self, x_ft: float, y_ft: float) -> tuple[float, float]:
        w = self.a * complex(x_ft, -y_ft) + self.t
        return (w.real, w.imag)


def fit_similarity(
    pairs: list[tuple[tuple[float, float], tuple[float, float]]],
) -> SimilarityFit | None:
    """Least-squares rotation + uniform scale + translation from site feet
    to map feet (the y flip is built in). None with <2 pairs or degenerate."""
    if len(pairs) < 2:
        return None
    zs = [complex(s[0], -s[1]) for s, _ in pairs]
    ws = [complex(m[0], m[1]) for _, m in pairs]
    zm, wm = sum(zs) / len(zs), sum(ws) / len(ws)
    den = sum(abs(z - zm) ** 2 for z in zs)
    if den < 1e-9:
        return None
    a = sum((z - zm).conjugate() * (w - wm) for z, w in zip(zs, ws, strict=True)) / den
    if abs(a) < 1e-9:
        return None
    t = wm - a * zm
    res = sum(abs(w - (a * z + t)) ** 2 for z, w in zip(zs, ws, strict=True))
    return SimilarityFit(a=a, t=t, rms_ft=math.sqrt(res / len(zs)), n=len(zs))


_fit_cache: dict[Any, tuple[SimilarityFit | None, str | None]] = {}


def map_fit(
    layout_table: dict[str, Any], scale_ft: float, aspect: float,
) -> tuple[SimilarityFit | None, str | None]:
    """The site -> map fit for the loaded pack against the camera layout, or
    (None, reason). Cached on pack mtime + the shared cameras' layout/scale."""
    pack = load()
    if pack is None:
        return None, "no site pack loaded"
    if not scale_ft or scale_ft <= 0:
        return None, "map_scale_ft is not set"
    if not aspect or aspect <= 0:
        aspect = 1.0
    shared: list[tuple[str, float, float]] = []
    for name in sorted(pack.cameras):
        entry = layout_table.get(name)
        if not isinstance(entry, dict):
            continue
        try:
            shared.append((name, float(entry["x"]), float(entry["y"])))
        except (KeyError, TypeError, ValueError):
            continue
    key = (pack.path, pack.mtime, float(scale_ft), float(aspect), tuple(shared))
    cached = _fit_cache.get(key)
    if cached is not None:
        return cached
    if len(shared) < 2:
        result: tuple[SimilarityFit | None, str | None] = (
            None, f"need at least 2 cameras shared with the camera layout, have {len(shared)}",
        )
    else:
        pairs = [
            ((float(pack.cameras[n]["x"]), float(pack.cameras[n]["y"])),
             (x * scale_ft, y * scale_ft * aspect))
            for n, x, y in shared
        ]
        fit = fit_similarity(pairs)
        result = (fit, None) if fit is not None else (None, "shared cameras are degenerate")
    if len(_fit_cache) > 16:
        _fit_cache.clear()
    _fit_cache[key] = result
    return result


def status() -> dict[str, Any]:
    """Snapshot for a UI: whether a pack is loaded, and how well it fits the map."""
    from marcellus.push import ground, policy_settings

    pack = load()
    out: dict[str, Any] = {
        "enabled": _enabled,
        "loaded": pack is not None,
        "path": _path or None,
        "version": pack.version if pack else None,
        "generated": pack.generated if pack else None,
        "cameras": sorted(pack.cameras) if pack else [],
        "map_fit_rms_ft": None,
        "map_error": None,
        "error": _error,
    }
    if pack is not None:
        active = policy_settings.get_active()
        fit, why = map_fit(
            active.get("camera_layout") or {}, active.get("map_scale_ft") or 0.0,
            ground.map_aspect(active),
        )
        if fit is not None:
            out["map_fit_rms_ft"] = round(fit.rms_ft, 2)
        else:
            out["map_error"] = why
    return out
