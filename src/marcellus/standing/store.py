"""SQLite persistence for standing items (`standing_items`, db.SIDECAR_SCHEMA).

Plain functions over an open `sqlite3.Connection`, like `push/card_store.py`.
Every writer is one short transaction. Callers run these on a worker thread
(`db.with_sidecar`) and tolerate `database is locked` with `db.is_lock_error`.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable

from marcellus.standing.rules import Item

#: `gone` rows are kept this long for evaluation, then pruned.
GONE_KEEP_S = 30 * 86400.0

_COLS = (
    "id", "kind", "label", "state", "place_id", "x_ft", "y_ft", "z_ft", "radius_ft",
    "heading_deg", "length_ft", "width_ft", "since", "last_confirmed", "ended_at",
    "end_reason", "cameras", "sources", "brand", "unconfirmed_s",
)


def _row_to_item(row: sqlite3.Row) -> Item:
    try:
        cameras = [str(c) for c in json.loads(row["cameras"] or "[]")]
        raw = json.loads(row["sources"] or "{}")
        sources = {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
    except (ValueError, TypeError, AttributeError):
        cameras, sources = [], {}
    return Item(
        id=row["id"], kind=row["kind"], label=row["label"], state=row["state"],
        x_ft=row["x_ft"], y_ft=row["y_ft"], z_ft=row["z_ft"], radius_ft=row["radius_ft"],
        since=row["since"], last_confirmed=row["last_confirmed"], place_id=row["place_id"],
        heading_deg=row["heading_deg"], length_ft=row["length_ft"], width_ft=row["width_ft"],
        ended_at=row["ended_at"], end_reason=row["end_reason"],
        cameras=cameras, sources=sources, brand=row["brand"],
        unconfirmed_s=row["unconfirmed_s"] or 0.0,
    )


def load_live(conn: sqlite3.Connection) -> list[Item]:
    """Every item that is not `gone` (what a restart picks up again)."""
    rows = conn.execute("SELECT * FROM standing_items WHERE state != 'gone'").fetchall()
    return [_row_to_item(r) for r in rows]


def get(conn: sqlite3.Connection, item_id: str) -> Item | None:
    row = conn.execute("SELECT * FROM standing_items WHERE id = ?", (item_id,)).fetchone()
    return _row_to_item(row) if row is not None else None


def upsert_many(conn: sqlite3.Connection, items: Iterable[Item]) -> int:
    """Insert or replace each item in one transaction. Returns the count."""
    rows = [
        (
            i.id, i.kind, i.label, i.state, i.place_id, i.x_ft, i.y_ft, i.z_ft, i.radius_ft,
            i.heading_deg, i.length_ft, i.width_ft, i.since, i.last_confirmed, i.ended_at,
            i.end_reason, json.dumps(i.cameras), json.dumps(i.sources), i.brand, i.unconfirmed_s,
        )
        for i in items
    ]
    if not rows:
        return 0
    marks = ",".join("?" * len(_COLS))
    conn.executemany(
        f"INSERT OR REPLACE INTO standing_items ({','.join(_COLS)}) VALUES ({marks})", rows
    )
    conn.commit()
    return len(rows)


def prune_gone(conn: sqlite3.Connection, now: float) -> int:
    """Delete `gone` rows older than `GONE_KEEP_S`."""
    cur = conn.execute(
        "DELETE FROM standing_items WHERE state = 'gone' AND COALESCE(ended_at, 0) < ?",
        (now - GONE_KEEP_S,),
    )
    conn.commit()
    return cur.rowcount
