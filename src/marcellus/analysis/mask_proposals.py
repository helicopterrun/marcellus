"""Motion-mask proposals from change grids (docs/motion-visibility-spec.md §7).

Read-only: this finds where a camera is busy with change nothing ever
explains, rules out anywhere a mask could blind Frigate to something that
matters, and estimates what a mask would save. Applying one is a later step.

A cell is a **candidate** when it is noisy (changed in more than
`change.noise_max_share` of a regime's frames over the trailing
`change.noise_window_d` days, from `change_rollup`) and it passes the guard.

The **guard** (§7.3, the rule that must never be wrong) marks a cell unmaskable
when any of these hold:

* a tracked object of a guarded label covered it `tuning.guard_min_events`
  times in the window, or once with a top score at or above that label's
  threshold. Guarded labels are person, car, motorcycle and bicycle, the
  camera's *own* `objects.track` (not the global default list, which on most
  installs includes birds and squirrels and would guard every patch of sky),
  and `tuning.extra_guard_labels`;
* it lies inside a configured zone, except a zone spanning the whole frame
  (those exist to scope labels, not to mark a place);
* it is within `tuning.guard_dilate_cells` of a cell guarded by the above.

Cells under an existing motion mask are skipped (the change grids see raw
pixels, so a masked tree still looks busy). Cameras with detection off get no
candidates: there is no object evidence to guard with.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from marcellus import zones
from marcellus.scrub import condensed, heatmap

CORE_GUARD_LABELS = ("person", "car", "motorcycle", "bicycle")
DEFAULT_THRESHOLD = 0.7
#: The noise level the proposals are judged at (§5.3 uses the request level;
#: masks target sustained change, so the middle level).
LEVEL = 2


@dataclass(frozen=True)
class CameraConfig:
    detect_enabled: bool
    explicit_track: tuple[str, ...]
    thresholds: dict[str, float]
    #: Zone polygons that mark a place (full-frame zones dropped).
    zones: tuple[tuple[str, tuple[tuple[float, float], ...]], ...]
    #: Existing motion masks: name -> polygon.
    masks: dict[str, tuple[tuple[float, float], ...]]


def _masks(raw: Any) -> dict[str, tuple[tuple[float, float], ...]]:
    """Frigate 0.18's named masks (`{name: {coordinates, enabled}}`), or the
    older string / list-of-strings form."""
    out: dict[str, tuple[tuple[float, float], ...]] = {}
    if isinstance(raw, dict):
        for name, entry in raw.items():
            if isinstance(entry, dict):
                if entry.get("enabled", True) is False:
                    continue
                pts = zones._parse_coords(entry.get("coordinates"))
            else:
                pts = zones._parse_coords(entry)
            if pts:
                out[str(name)] = tuple(pts)
    elif isinstance(raw, (list, tuple)):
        for i, entry in enumerate(raw):
            pts = zones._parse_coords(entry)
            if pts:
                out[f"mask_{i}"] = tuple(pts)
    elif isinstance(raw, str):
        pts = zones._parse_coords(raw)
        if pts:
            out["mask_0"] = tuple(pts)
    return out


def camera_config(config_path: str | Path, camera: str) -> CameraConfig | None:
    try:
        with Path(config_path).open() as f:
            cfg = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        return None
    cam = (cfg.get("cameras") or {}).get(camera)
    if not isinstance(cam, dict):
        return None
    detect = {**(cfg.get("detect") or {}), **(cam.get("detect") or {})}
    objects = cam.get("objects") or {}
    track = objects.get("track") or ()
    thresholds: dict[str, float] = {}
    for filters in ((cfg.get("objects") or {}).get("filters") or {}, objects.get("filters") or {}):
        for label, f in filters.items():
            thr = (f or {}).get("threshold")
            if isinstance(thr, (int, float)):
                thresholds[str(label)] = float(thr)
    cam_zones = [
        (z["name"], tuple(z["coords"]))
        for z in zones.load_camera_zones(config_path).get(camera, [])
        if not zones.is_full_frame(z["coords"])
    ]
    return CameraConfig(
        detect_enabled=detect.get("enabled", True) is not False,
        explicit_track=tuple(str(t) for t in track),
        thresholds=thresholds,
        zones=tuple(cam_zones),
        masks=_masks((cam.get("motion") or {}).get("mask")),
    )


def raster_polygon(poly: Iterable[tuple[float, float]], gw: int, gh: int) -> set[int]:
    """Grid cells whose centre lies inside the normalised polygon."""
    pts = list(poly)
    return {
        r * gw + c
        for r in range(gh)
        for c in range(gw)
        if zones.point_in_polygon((c + 0.5) / gw, (r + 0.5) / gh, pts)
    }


def _box_cells(x: float, y: float, w: float, h: float, gw: int, gh: int, out: set[int]) -> None:
    c0, r0 = max(0, int(x * gw)), max(0, int(y * gh))
    c1, r1 = min(gw - 1, int((x + w) * gw)), min(gh - 1, int((y + h) * gh))
    for r in range(r0, r1 + 1):
        for c in range(c0, c1 + 1):
            out.add(r * gw + c)


def _point_cell(x: float, y: float, gw: int, gh: int, out: set[int]) -> None:
    c = min(gw - 1, max(0, int(x * gw)))
    r = min(gh - 1, max(0, int(y * gh)))
    out.add(r * gw + c)


@dataclass(frozen=True)
class Footprint:
    label: str
    top_score: float
    cells: frozenset[int]


def object_footprints(
    conn: sqlite3.Connection, camera: str, since: float, gw: int, gh: int
) -> list[Footprint]:
    """Each tracked object's *positions*: the cells holding every `path_data`
    point and the centre and bottom-centre of every box Frigate stored for it.

    Not the whole boxes. A motion mask only stops motion inside it from
    starting detection; an object whose box clips a masked bush still moves in
    unmasked pixels. What must never be masked is where objects *are* -- the
    car-door case. Whole boxes, measured 2026-12-01, blanketed the entire frame
    on 9 of 10 detecting cameras within a month and so guarded everything; the
    guard's dilation (`tuning.guard_dilate_cells`) supplies the margin."""
    boxes: dict[str, list[list[float]]] = defaultdict(list)
    try:
        timeline = conn.execute(
            "SELECT source_id, data FROM timeline WHERE source = 'tracked_object' "
            "AND camera = ? AND timestamp >= ?",
            (camera, since),
        ).fetchall()
    except sqlite3.OperationalError:
        timeline = []  # no timeline table: event boxes and paths still count
    for sid, data in timeline:
        try:
            b = json.loads(data or "{}").get("box")
        except (TypeError, ValueError, AttributeError):
            continue
        if isinstance(b, list) and len(b) == 4:
            boxes[sid].append(b)
    out: list[Footprint] = []
    for eid, label, data in conn.execute(
        "SELECT id, label, data FROM event WHERE camera = ? AND start_time >= ?",
        (camera, since),
    ):
        try:
            d = json.loads(data or "{}")
        except (TypeError, ValueError):
            d = {}
        if not isinstance(d, dict):
            d = {}
        bs = list(boxes.get(eid, []))
        if isinstance(d.get("box"), list) and len(d["box"]) == 4:
            bs.append(d["box"])
        cells: set[int] = set()
        for b in bs:
            try:
                x, y, w, h = (float(v) for v in b)
            except (TypeError, ValueError):
                continue
            _point_cell(x + w / 2, y + h / 2, gw, gh, cells)
            _point_cell(x + w / 2, y + h, gw, gh, cells)
        for pt in d.get("path_data") or []:
            try:
                (px, py), _ = pt
                _point_cell(float(px), float(py), gw, gh, cells)
            except (TypeError, ValueError):
                continue
        if not cells:
            continue
        score = d.get("top_score") or d.get("score") or 0.0
        out.append(Footprint(str(label), float(score or 0.0), frozenset(cells)))
    return out


def _dilate(cells: set[int], k: int, gw: int, gh: int) -> set[int]:
    if k <= 0:
        return set(cells)
    out = set(cells)
    for i in cells:
        r, c = divmod(i, gw)
        for dr in range(-k, k + 1):
            for dc in range(-k, k + 1):
                rr, cc = r + dr, c + dc
                if 0 <= rr < gh and 0 <= cc < gw:
                    out.add(rr * gw + cc)
    return out


def guard(
    footprints: list[Footprint],
    cfg: CameraConfig,
    gw: int,
    gh: int,
    *,
    min_events: int,
    dilate: int,
    extra_labels: Iterable[str] = (),
) -> tuple[set[int], dict[str, int]]:
    """Guarded cells, and how many cells each reason guards (before dilation)."""
    labels = set(CORE_GUARD_LABELS) | set(cfg.explicit_track) | set(extra_labels)
    counts: dict[int, int] = defaultdict(int)
    strong: set[int] = set()
    for fp in footprints:
        if fp.label not in labels:
            continue
        for c in fp.cells:
            counts[c] += 1
        if fp.top_score >= cfg.thresholds.get(fp.label, DEFAULT_THRESHOLD):
            strong |= fp.cells
    by_objects = {c for c, n in counts.items() if n >= min_events} | strong
    by_zones: set[int] = set()
    for _, poly in cfg.zones:
        by_zones |= raster_polygon(poly, gw, gh)
    core = by_objects | by_zones
    return _dilate(core, dilate, gw, gh), {
        "objects": len(by_objects),
        "zones": len(by_zones),
    }


def components(cells: set[int], gw: int) -> list[set[int]]:
    """4-connected components, largest first."""
    left = set(cells)
    out: list[set[int]] = []
    while left:
        seed = left.pop()
        comp, stack = {seed}, [seed]
        while stack:
            i = stack.pop()
            r, c = divmod(i, gw)
            for j in (i - gw, i + gw, i - 1 if c > 0 else -1, i + 1 if c < gw - 1 else -1):
                if j in left:
                    left.discard(j)
                    comp.add(j)
                    stack.append(j)
        out.append(comp)
    return sorted(out, key=lambda s: (-len(s), min(s)))


def _rectangles(comp: set[int], gw: int) -> list[tuple[int, int, int, int]]:
    """Row runs merged downwards: (col0, row0, col1_exclusive, row1_exclusive)."""
    runs: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for i in sorted(comp):
        r, c = divmod(i, gw)
        if runs[r] and runs[r][-1][1] == c:
            runs[r][-1] = (runs[r][-1][0], c + 1)
        else:
            runs[r].append((c, c + 1))
    open_: dict[tuple[int, int], int] = {}
    rects: list[tuple[int, int, int, int]] = []
    for r in sorted(runs) + [max(runs) + 1]:
        row = set(runs.get(r, []))
        for span, r0 in list(open_.items()):
            if span not in row:
                rects.append((span[0], r0, span[1], r))
                del open_[span]
        for span in row:
            open_.setdefault(span, r)
    return rects


def outline(comp: set[int], gw: int, gh: int) -> list[list[tuple[float, float]]]:
    """Mask polygons (normalised) covering exactly `comp`.

    One traced outline when the component has a single boundary loop;
    otherwise (a hole, or cells touching only at a corner) one rectangle per
    merged row run, so a polygon never sweeps over a guarded hole.
    """
    edges: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    for i in comp:
        r, c = divmod(i, gw)
        if i - gw not in comp or r == 0:
            edges[(c, r)].append((c + 1, r))
        if c == gw - 1 or i + 1 not in comp:
            edges[(c + 1, r)].append((c + 1, r + 1))
        if r == gh - 1 or i + gw not in comp:
            edges[(c + 1, r + 1)].append((c, r + 1))
        if c == 0 or i - 1 not in comp:
            edges[(c, r + 1)].append((c, r))
    n_edges = sum(len(v) for v in edges.values())
    single = all(len(v) == 1 for v in edges.values())
    loop: list[tuple[int, int]] = []
    if single:
        start = min(edges)
        cur = start
        while True:
            loop.append(cur)
            cur = edges[cur][0]
            if cur == start:
                break
    if not single or len(loop) != n_edges:
        return [
            [(c0 / gw, r0 / gh), (c1 / gw, r0 / gh), (c1 / gw, r1 / gh), (c0 / gw, r1 / gh)]
            for c0, r0, c1, r1 in _rectangles(comp, gw)
        ]
    # Drop collinear vertices.
    pts = []
    n = len(loop)
    for k in range(n):
        (ax, ay), (bx, by), (cx, cy) = loop[k - 1], loop[k], loop[(k + 1) % n]
        if (bx - ax) * (cy - by) != (by - ay) * (cx - bx):
            pts.append((bx / gw, by / gh))
    return [pts]


def frigate_coords(poly: list[tuple[float, float]]) -> str:
    return ",".join(f"{round(x, 3):g},{round(y, 3):g}" for x, y in poly)


@dataclass
class Proposal:
    id: str
    cells: set[int]
    polygons: list[list[tuple[float, float]]]
    #: Share of the frame, and of the camera's per-regime change activity
    #: (cell-frames at >= LEVEL in the rollup window) these cells account for.
    area: float
    activity: dict[str, float]

    def coordinates(self) -> list[str]:
        return [frigate_coords(p) for p in self.polygons]


@dataclass
class CameraProposals:
    camera: str
    status: str  # "ok" | "detect_disabled" | "no_rollup" | "no_config" | "no_baseline"
    message: str = ""
    grid_w: int = 0
    grid_h: int = 0
    regimes: dict[str, tuple[int, list[float]]] = field(default_factory=dict)
    noisy: set[int] = field(default_factory=set)
    guarded: set[int] = field(default_factory=set)
    guard_reasons: dict[str, int] = field(default_factory=dict)
    masked: set[int] = field(default_factory=set)
    existing_masks: dict[str, tuple[tuple[float, float], ...]] = field(default_factory=dict)
    proposals: list[Proposal] = field(default_factory=list)
    footprints: int = 0


def propose(
    settings: Any,
    sidecar: sqlite3.Connection,
    frigate: sqlite3.Connection,
    camera: str,
    *,
    now: float | None = None,
) -> CameraProposals:
    now = now if now is not None else time.time()
    cfg = camera_config(settings.frigate.config_path, camera)
    if cfg is None:
        return CameraProposals(camera, "no_config", "Camera not found in Frigate's config.")
    tuning, change_cfg = settings.tuning, settings.change
    iv_row = sidecar.execute(
        "SELECT MIN(interval_s) AS iv FROM change_rollup WHERE camera = ?", (camera,)
    ).fetchone()
    noise = None
    if iv_row is not None and iv_row["iv"] is not None:
        noise = condensed.noise_map(
            sidecar, camera, iv_row["iv"], LEVEL, window_d=change_cfg.noise_window_d, now=now
        )
    if noise is None:
        return CameraProposals(
            camera, "no_rollup", "No change grids yet for this camera (see Change grids)."
        )
    gw, gh = noise.grid_w, noise.grid_h
    result = CameraProposals(
        camera, "ok", grid_w=gw, grid_h=gh, regimes=noise.regimes,
        existing_masks=cfg.masks,
    )
    for poly in cfg.masks.values():
        result.masked |= raster_polygon(poly, gw, gh)
    for regime in noise.regimes:
        result.noisy |= noise.noisy(regime, change_cfg.noise_max_share)
    if not cfg.detect_enabled:
        result.status = "detect_disabled"
        result.message = (
            "Detection is off for this camera, so there is no object evidence to guard "
            "with. Noise is shown; no masks are proposed."
        )
        return result
    if not any(
        frames >= condensed.MIN_NOISE_BASELINE_FRAMES for frames, _ in noise.regimes.values()
    ):
        result.status = "no_baseline"
        result.message = "Not enough change history yet to call any area noisy."
        return result
    footprints = object_footprints(frigate, camera, now - tuning.window_d * 86400, gw, gh)
    result.footprints = len(footprints)
    result.guarded, result.guard_reasons = guard(
        footprints, cfg, gw, gh,
        min_events=tuning.guard_min_events, dilate=tuning.guard_dilate_cells,
        extra_labels=tuning.extra_guard_labels,
    )
    candidates = result.noisy - result.guarded - result.masked
    n = gw * gh
    totals = {reg: sum(sh) for reg, (_, sh) in noise.regimes.items()}
    for k, comp in enumerate(
        c for c in components(candidates, gw) if len(c) >= tuning.min_component_cells
    ):
        activity = {
            reg: (sum(sh[i] for i in comp) / totals[reg]) if totals[reg] else 0.0
            for reg, (_, sh) in noise.regimes.items()
        }
        result.proposals.append(
            Proposal(
                id=f"marcellus_{k + 1}",
                cells=comp,
                polygons=outline(comp, gw, gh),
                area=len(comp) / n,
                activity=activity,
            )
        )
    return result


# --- preview (§7.5) ------------------------------------------------------------


def _heatmap_coverage(cells: set[int], gw: int, gh: int) -> set[int]:
    """Frigate 16x16 heatmap cells at least 90% covered by `cells`."""
    g = heatmap.GRID
    covered: dict[int, float] = defaultdict(float)
    for i in cells:
        r, c = divmod(i, gw)
        x0, x1, y0, y1 = c / gw, (c + 1) / gw, r / gh, (r + 1) / gh
        for hr in range(int(y0 * g), min(g, math.ceil(y1 * g))):
            for hc in range(int(x0 * g), min(g, math.ceil(x1 * g))):
                ox = min(x1, (hc + 1) / g) - max(x0, hc / g)
                oy = min(y1, (hr + 1) / g) - max(y0, hr / g)
                if ox > 0 and oy > 0:
                    covered[hr * g + hc] += ox * oy * g * g
    return {k for k, a in covered.items() if a >= 0.9}


def preview(
    settings: Any,
    sidecar: sqlite3.Connection,
    frigate: sqlite3.Connection,
    result: CameraProposals,
    *,
    now: float | None = None,
    frame_hours: float = 24.0,
    segment_days: float = 7.0,
) -> dict[str, Any]:
    """What masking every proposal would have changed, replayed from stored data:

    * `frames`: changed frames (level 2, 2+ cells) over the last `frame_hours`
      of change grids, before and after leaving the proposed cells out;
    * `segments`: Frigate motion segments over the last `segment_days` whose
      16x16 heatmap lies entirely under the proposals (they would have had no
      motion at all), as a share of segments with motion;
    * `footprints_touching`: per label, tracked objects whose footprint
      touches a proposal. Guarded labels can only appear here below the guard
      (one weak sighting); unguarded labels (a bird in the sky) are expected.
    """
    now = now if now is not None else time.time()
    cells: set[int] = set()
    for p in result.proposals:
        cells |= p.cells
    out: dict[str, Any] = {"cells": len(cells)}
    if not cells:
        return out
    iv_row = sidecar.execute(
        "SELECT MIN(interval_s) AS iv FROM change_sheets WHERE camera = ?", (result.camera,)
    ).fetchone()
    if iv_row is not None and iv_row["iv"] is not None:
        start, end = now - frame_hours * 3600, now
        cache_dir = Path(settings.scrub.cache_dir)
        before, _ = condensed.scan(
            sidecar, cache_dir, result.camera, iv_row["iv"], start, end, level=LEVEL, min_cells=2
        )
        after, _ = condensed.scan(
            sidecar, cache_dir, result.camera, iv_row["iv"], start, end, level=LEVEL,
            min_cells=2, exclude_cells=cells,
        )
        b = sum(f.kind == condensed.CHANGE for f in before.frames)
        a = sum(f.kind == condensed.CHANGE for f in after.frames)
        out["frames"] = {
            "hours": frame_hours, "total": len(before.frames), "changed_before": b,
            "changed_after": a,
        }
    if heatmap.has_heatmap_column(frigate):
        hm_cells = {str(i) for i in _heatmap_coverage(cells, result.grid_w, result.grid_h)}
        motion = freed = 0
        for seg in heatmap.read_segments(
            frigate, result.camera, now - segment_days * 86400, now
        ):
            if not seg.raw:
                continue
            try:
                keys = json.loads(seg.raw).keys()
            except (ValueError, AttributeError):
                continue
            if not keys:
                continue
            motion += 1
            if all(k in hm_cells for k in keys):
                freed += 1
        out["segments"] = {
            "days": segment_days, "with_motion": motion, "freed": freed,
            "masked_heatmap_cells": len(hm_cells),
        }
    footprints = object_footprints(
        frigate, result.camera, now - settings.tuning.window_d * 86400,
        result.grid_w, result.grid_h,
    )
    touching: dict[str, int] = defaultdict(int)
    for fp in footprints:
        if fp.cells & cells:
            touching[fp.label] += 1
    out["footprints_touching"] = dict(sorted(touching.items()))
    return out
