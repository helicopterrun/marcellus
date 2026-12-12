"""Geometry shadow-mode evaluator: record what the site model says about
memberships that have already ended. Record-only -- it writes only
`encounter_geometry` rows and never touches membership, links or push.

Run from `EncounterService.evaluate_geometry` (off the event loop, after each
reconcile). Cost per cycle: at most `BATCH` replays, each over
[max(earliest compared member, atom start - 600 s), atom end] capped at 1 h,
i.e. a capture window read plus 2 ticks/s of the object tracker.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from marcellus.config import Settings
from marcellus.encounters import geometry, store
from marcellus.encounters.geometry import GeoMember
from marcellus.push import site_pack
from marcellus.push import site_replay as site_replay_mod
from marcellus.push.site_replay import MAX_WINDOW_S, ReplayResult

logger = logging.getLogger(__name__)

#: Members judged per cycle.
BATCH = 20
#: Replay window reaches back at most this far before the atom's start.
LOOKBACK_S = 600.0
#: A member that errored is not retried for this long.
RETRY_AFTER_S = 600.0

ReplayFn = Callable[[float, float, list[Path]], ReplayResult]


def _geo_member(row: dict[str, Any]) -> GeoMember:
    try:
        labels = json.loads(row.get("labels_json") or "[]")
        event_ids = tuple(str(e) for e in json.loads(row.get("event_ids_json") or "[]"))
    except ValueError:
        labels, event_ids = [], ()
    label = row.get("lead_label") or (labels[0] if labels else "")
    return GeoMember(
        atom_id=str(row["atom_id"]), encounter_id=str(row["encounter_id"]),
        camera=str(row["camera"]), start=float(row["start_time"]),
        end=float(row["end_time"]) if row["end_time"] is not None else None,
        event_ids=event_ids, label=str(label or ""), link_reason=str(row["link_reason"]),
    )


def _others(
    conn: sqlite3.Connection, m: GeoMember, gap_s: float,
) -> list[GeoMember]:
    """Members of other encounters that were underway when A started: they
    began no later than A and ended no earlier than `gap_s` before A began."""
    rows = conn.execute(
        "SELECT m.* FROM encounter_members m JOIN encounters e ON e.id = m.encounter_id "
        "WHERE m.encounter_id != ? AND m.start_time <= ? "
        "AND COALESCE(m.end_time, m.start_time) >= ?",
        (m.encounter_id, m.start, m.start - gap_s),
    ).fetchall()
    return [_geo_member(dict(r)) for r in rows]


def evaluate_member(
    conn: sqlite3.Connection, row: dict[str, Any], settings: Settings,
    capture_paths: list[Path], now: float, replay_fn: ReplayFn,
) -> geometry.Verdict:
    """Judge one pending member row and upsert its verdict."""
    member = _geo_member(row)
    ordered = [
        _geo_member(r) for r in store.members(conn, member.encounter_id)
    ]
    idx = next((i for i, g in enumerate(ordered) if g.atom_id == member.atom_id), len(ordered))
    earlier = ordered[:idx]
    gap = max(settings.encounters.gap_s.values(), default=180.0)
    others = _others(conn, member, gap) if member.link_reason == geometry.FOUNDER_REASON else []
    end = member.end if member.end is not None and member.end > member.start else member.start + 1.0
    starts = [g.start for g in earlier + others]
    after = max(min(starts + [member.start]), member.start - LOOKBACK_S)
    after = max(after, end - MAX_WINDOW_S)
    result = replay_fn(after, end, capture_paths)
    verdict = geometry.judge(member, earlier, others, result)
    store.upsert_geometry(
        conn, member.atom_id, member.encounter_id, member.link_reason,
        verdict.verdict, verdict.detail, now,
    )
    return verdict


def evaluate_pending(
    conn: sqlite3.Connection, settings: Settings, now: float,
    *, failed: dict[str, float] | None = None, limit: int = BATCH,
    replay_fn: ReplayFn | None = None,
) -> int:
    """Evaluate up to `limit` pending members; return how many were recorded.
    A no-op unless `encounters.geometry == "shadow"` and a site pack is
    loaded. Errors are logged per member and never raised."""
    if settings.encounters.geometry != "shadow" or site_pack.load() is None:
        return 0
    from marcellus.routes.replay import _capture_paths

    fn = replay_fn or site_replay_mod.replay
    paths = _capture_paths(settings)
    failed = failed if failed is not None else {}
    done = 0
    for row in store.pending_geometry(conn, now, limit):
        atom_id = str(row["atom_id"])
        if now - failed.get(atom_id, -RETRY_AFTER_S) < RETRY_AFTER_S:
            continue
        try:
            evaluate_member(conn, row, settings, paths, now, fn)
            failed.pop(atom_id, None)
            done += 1
        except Exception:  # noqa: BLE001 -- shadow mode must never break anything
            failed[atom_id] = now
            logger.exception("encounters: geometry evaluation failed for atom %s", atom_id)
    return done
