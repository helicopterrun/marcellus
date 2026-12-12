"""Shared synthetic-capture builders for site-pack tests (synthetic cameras only)."""

from __future__ import annotations

import functools
import math
from typing import Any

from marcellus.push import site_pack


@functools.cache
def norm_for(camera: str, x: float, y: float) -> tuple[float, float]:
    """Image point whose pack placement is nearest the site point (x, y)."""
    best, best_d = (0.5, 0.5), 1e9

    def scan(cx: float, cy: float, half: float, n: int) -> None:
        nonlocal best, best_d
        for i in range(n + 1):
            for j in range(n + 1):
                u = min(1.0, max(0.0, cx - half + 2 * half * i / n))
                v = min(1.0, max(0.0, cy - half + 2 * half * j / n))
                pl = site_pack.place(camera, u, v)
                if pl is None or not pl.ok or pl.x_ft is None or pl.y_ft is None:
                    continue
                d = math.hypot(pl.x_ft - x, pl.y_ft - y)
                if d < best_d:
                    best, best_d = (u, v), d

    scan(0.5, 0.5, 0.5, 16)
    for half, n in ((0.07, 8), (0.012, 8), (0.002, 6)):
        scan(best[0], best[1], half, n)
    assert best_d < 0.5, (camera, x, y, best_d)
    return best


def rows(
    camera: str, tid: str, label: str, pts: list[tuple[float, float, float]],
) -> list[dict[str, Any]]:
    """One capture row per update, each carrying the path so far."""
    rows = []
    for k in range(len(pts)):
        path = [[list(norm_for(camera, x, y)), t] for x, y, t in pts[: k + 1]]
        rows.append({
            "ts": pts[k][2], "topic": "frigate/events",
            "payload": {"after": {"id": tid, "camera": camera, "label": label, "path_data": path}},
        })
    return rows


def walk(
    x0: float, y0: float, dx: float, n: int, t_start: float,
) -> list[tuple[float, float, float]]:
    return [(x0 + dx * i, y0, t_start + i) for i in range(n)]
