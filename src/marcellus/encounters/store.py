"""Sidecar-sqlite CRUD for encounters (docs/encounters.md). Tables live in
`db.SIDECAR_SCHEMA` (`encounters`, `encounter_members`, `encounter_decisions`,
`encounter_state`, `encounter_geometry`). Every function here takes a plain `sqlite3.Connection`
and is synchronous, same convention as `push/store.py` -- callers from async
routes go through `db.with_sidecar`.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from marcellus.encounters.linker import Atom, LinkDecision, LinkerConfig, OpenEncounter
from marcellus.encounters.observations import Direction

if TYPE_CHECKING:
    from marcellus.encounters.notability import Stamper

_EMPTY_DIRECTION = Direction("", "", "", None, "")


def _loads_list(value: Any) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    return [str(x) for x in parsed] if isinstance(parsed, list) else []


def _row_to_open(conn: sqlite3.Connection, row: sqlite3.Row, now: float) -> OpenEncounter:
    member_rows = conn.execute(
        "SELECT atom_id, start_time, end_time FROM encounter_members "
        "WHERE encounter_id = ? ORDER BY start_time, joined_at",
        (row["id"],),
    ).fetchall()
    atom_ids = [m["atom_id"] for m in member_rows]
    # A member with end_time IS NULL is STILL ACTIVE -- its review segment
    # hasn't closed -- so it extends to `now`, not back to its own start
    # (linker._effective_end has the same rule and the same rationale).
    ends = [m["end_time"] if m["end_time"] is not None else now for m in member_rows]
    last_end = max(ends) if ends else row["start_time"]
    return OpenEncounter(
        encounter_id=row["id"],
        start_time=row["start_time"],
        last_end=last_end,
        cameras=_loads_list(row["cameras_json"]),
        labels=set(_loads_list(row["labels_json"])),
        identities=set(_loads_list(row["identities_json"])),
        zones=set(_loads_list(row["zones_json"])),
        atom_ids=atom_ids,
        peak_severity=row["peak_severity"],
    )


def load_open(conn: sqlite3.Connection, now: float) -> list[OpenEncounter]:
    """Every unsealed encounter, as the in-memory view `decide`/`apply` use."""
    rows = conn.execute(
        "SELECT id, start_time, cameras_json, labels_json, identities_json, "
        "zones_json, peak_severity FROM encounters WHERE sealed_at IS NULL"
    ).fetchall()
    return [_row_to_open(conn, row, now) for row in rows]


def load_one(conn: sqlite3.Connection, encounter_id: str, now: float) -> OpenEncounter | None:
    """Refresh one encounter's in-memory view after `upsert_atom` -- used by
    the reconciler to keep its working set current without a full reload."""
    row = conn.execute(
        "SELECT id, start_time, cameras_json, labels_json, identities_json, "
        "zones_json, peak_severity FROM encounters WHERE id = ?",
        (encounter_id,),
    ).fetchone()
    return _row_to_open(conn, row, now) if row is not None else None


def _member_row(conn: sqlite3.Connection, atom_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = conn.execute(
        "SELECT encounter_id, start_time, end_time, link_reason FROM encounter_members "
        "WHERE atom_id = ?",
        (atom_id,),
    ).fetchone()
    return row


def member_row(conn: sqlite3.Connection, atom_id: str) -> sqlite3.Row | None:
    """Public wrapper on `_member_row` for callers outside this module (e.g.
    `service._link_review`'s start_time <= 0 fallback)."""
    return _member_row(conn, atom_id)


def _encounter_sealed(conn: sqlite3.Connection, encounter_id: str) -> bool:
    row = conn.execute("SELECT sealed_at FROM encounters WHERE id = ?", (encounter_id,)).fetchone()
    return row is not None and row["sealed_at"] is not None


def _member_count(conn: sqlite3.Connection, encounter_id: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM encounter_members WHERE encounter_id = ?", (encounter_id,)
    ).fetchone()
    return int(row["n"])


def founder_singleton(conn: sqlite3.Connection, atom_id: str) -> str | None:
    """If `atom_id` is the sole member of an unsealed encounter it founded
    (its own membership row has `link_reason == "new"`), return that
    encounter's id -- else None.

    Callers exclude this id from the candidate set passed to `decide()`
    before re-deciding an already-stored atom: left in, the atom's own
    singleton encounter would win on `same_camera` (its only member IS the
    atom, so camera/labels always match) even when a real link (e.g.
    `companion`) exists elsewhere. Never recorded as a split decision --
    it's a per-call exclusion, not a permanent one.
    """
    row = conn.execute(
        "SELECT encounter_id, link_reason FROM encounter_members WHERE atom_id = ?", (atom_id,)
    ).fetchone()
    if row is None or row["link_reason"] != "new":
        return None
    encounter_id = str(row["encounter_id"])
    if _encounter_sealed(conn, encounter_id):
        return None
    if _member_count(conn, encounter_id) != 1:
        return None
    return encounter_id


def _donor_after_move(
    conn: sqlite3.Connection,
    encounter_id: str,
    now: float,
    stamper: Stamper | None = None,
) -> None:
    """After an atom leaves `encounter_id` for another encounter: recompute
    its aggregates from the members that remain, or delete it outright if
    none remain."""
    if _member_count(conn, encounter_id) == 0:
        conn.execute("DELETE FROM encounters WHERE id = ?", (encounter_id,))
        return
    recompute(conn, encounter_id, stamper=stamper)
    conn.execute("UPDATE encounters SET updated_at = ? WHERE id = ?", (now, encounter_id))


def _ensure_encounter(conn: sqlite3.Connection, encounter_id: str, atom: Atom, now: float) -> None:
    exists = conn.execute("SELECT 1 FROM encounters WHERE id = ?", (encounter_id,)).fetchone()
    if exists is not None:
        return
    conn.execute(
        "INSERT INTO encounters (id, start_time, end_time, sealed_at, cameras_json, "
        "labels_json, identities_json, zones_json, primary_event_id, peak_severity, "
        "atom_count, updated_at) VALUES (?, ?, NULL, NULL, '[]', '[]', '[]', '[]', NULL, "
        "'detection', 0, ?)",
        (encounter_id, atom.start_time, now),
    )


def member_unchanged(conn: sqlite3.Connection, atom: Atom) -> bool:
    """True if `atom`'s stored membership row already matches its current
    serialised values (camera, span, severity, labels/zones/event_ids/
    sub_labels) -- used by `service.reconcile` to skip a no-op decide/
    upsert for an atom Frigate hasn't actually changed."""
    row = conn.execute(
        "SELECT camera, start_time, end_time, severity, labels_json, zones_json, "
        "event_ids_json, sub_labels_json FROM encounter_members WHERE atom_id = ?",
        (atom.atom_id,),
    ).fetchone()
    if row is None:
        return False
    return bool(
        row["camera"] == atom.camera
        and row["start_time"] == atom.start_time
        and row["end_time"] == atom.end_time
        and row["severity"] == atom.severity
        and row["labels_json"] == json.dumps(list(atom.labels))
        and row["zones_json"] == json.dumps(list(atom.zones))
        and row["event_ids_json"] == json.dumps(list(atom.event_ids))
        and row["sub_labels_json"] == json.dumps(list(atom.sub_labels))
    )


def remove_member(
    conn: sqlite3.Connection, atom_id: str, now: float, *, stamper: Stamper | None = None
) -> str | None:
    """Drop `atom_id`'s membership row (its Frigate reviewsegment vanished)
    and clean up the encounter it leaves behind -- same donor cleanup as a
    re-home in `upsert_atom`. Returns the encounter id the atom left, or
    None if it had no membership row."""
    row = _member_row(conn, atom_id)
    if row is None:
        return None
    encounter_id = str(row["encounter_id"])
    conn.execute("DELETE FROM encounter_members WHERE atom_id = ?", (atom_id,))
    _donor_after_move(conn, encounter_id, now, stamper)
    return encounter_id


def prune(conn: sqlite3.Connection, now: float, retention_days: int) -> dict[str, int]:
    """Delete sealed encounters (and their members/decisions) whose
    `end_time` (or `sealed_at` when `end_time` is NULL) is older than
    `retention_days`. One transaction; unsealed and recent encounters are
    left untouched."""
    cutoff = now - (retention_days * 86400)
    rows = conn.execute(
        "SELECT id FROM encounters WHERE sealed_at IS NOT NULL "
        "AND COALESCE(end_time, sealed_at) < ?",
        (cutoff,),
    ).fetchall()
    ids = [r["id"] for r in rows]
    out = {"encounters": 0, "members": 0, "decisions": 0}
    # Geometry rows whose atom no longer has a member row (pruned or removed).
    orphans = conn.execute(
        "DELETE FROM encounter_geometry WHERE atom_id NOT IN "
        "(SELECT atom_id FROM encounter_members)"
    )
    if not ids:
        if orphans.rowcount:
            conn.commit()
        return out
    placeholders = ",".join("?" for _ in ids)
    atom_rows = conn.execute(
        f"SELECT atom_id FROM encounter_members WHERE encounter_id IN ({placeholders})", ids
    ).fetchall()
    atom_ids = [r["atom_id"] for r in atom_rows]

    members_cur = conn.execute(
        f"DELETE FROM encounter_members WHERE encounter_id IN ({placeholders})", ids
    )
    out["members"] = members_cur.rowcount if members_cur.rowcount is not None else 0

    if atom_ids:
        atom_placeholders = ",".join("?" for _ in atom_ids)
        decisions_cur = conn.execute(
            f"DELETE FROM encounter_decisions WHERE encounter_id IN ({placeholders}) "
            f"OR atom_id IN ({atom_placeholders})",
            [*ids, *atom_ids],
        )
    else:
        decisions_cur = conn.execute(
            f"DELETE FROM encounter_decisions WHERE encounter_id IN ({placeholders})", ids
        )
    out["decisions"] = decisions_cur.rowcount if decisions_cur.rowcount is not None else 0
    encounters_cur = conn.execute(f"DELETE FROM encounters WHERE id IN ({placeholders})", ids)
    out["encounters"] = encounters_cur.rowcount if encounters_cur.rowcount is not None else 0
    conn.execute(
        "DELETE FROM encounter_geometry WHERE atom_id NOT IN "
        "(SELECT atom_id FROM encounter_members)"
    )
    conn.commit()
    return out


def upsert_atom(
    conn: sqlite3.Connection,
    atom: Atom,
    decision: LinkDecision,
    now: float,
    *,
    commit: bool = True,
    direction: Direction | None = None,
    stamper: Stamper | None = None,
) -> str:
    """Insert or update one atom's membership row, then refresh its
    encounter's aggregates. Returns the encounter id the atom ends up in.

    Membership changes on update in two cases: (1) the atom's current
    encounter is sealed and `decision` names a different (live) encounter --
    a late-arriving update has to be re-homed because its old encounter is no
    longer a linking candidate; (2) the atom is the lone founder of its own
    (unsealed) encounter -- `link_reason == "new"`, one member -- and
    `decision` (re-decided with that singleton excluded from candidates,
    see `founder_singleton`) found a real link elsewhere. Only lone founders
    move this way; an atom already grouped with others never churns.

    `direction` is the caller's best-effort `observations.Direction` for this
    atom (computed from the Frigate RO connection, which this module never
    opens itself -- see `observations.load_direction`). Omitted/None writes
    the empty Direction, same as a genuinely undeterminable one; this upsert
    must never fail because direction derivation couldn't. Its `lead_label`
    is the exception: an update without one keeps the label already stored
    (a Frigate event's label never changes, so a later failed read must not
    erase a good one).

    `stamper` (see `notability.stamper_for`) restamps the encounter's
    tag/place/outcome from its members; omitted leaves them untouched.
    """
    # `commit=True` is the standalone-caller mode (live worker / push path,
    # both via `asyncio.to_thread` on independent connections). Python's
    # sqlite3 module does not BEGIN ahead of a bare SELECT, so without an
    # explicit transaction here two callers can both read `_member_row` as
    # None for the same brand-new atom_id, then both attempt the INSERT --
    # the second raises `UNIQUE constraint failed: encounter_members.atom_id`
    # and its caller (`service.link_now`) returns None, dropping the
    # encounter id from that push card. `BEGIN IMMEDIATE` takes the write
    # lock up front so the read-then-write is one serialised unit; with
    # `busy_timeout = 3000` (db.py) the second writer just waits for the
    # first to commit, then reads the now-committed row and takes the UPDATE
    # path instead of racing the INSERT.
    #
    # `commit=False` is the reconciler's mode: it already opened its own
    # `BEGIN` around the whole batch (see `run_reconciler`), so BEGINning
    # again here would error ("cannot start a transaction within a
    # transaction"). `conn.in_transaction` covers both that case and any
    # other caller that happens to already be mid-transaction.
    began_here = False
    if commit and not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
        began_here = True
    try:
        existing = _member_row(conn, atom.atom_id)
        labels_json = json.dumps(list(atom.labels))
        zones_json = json.dumps(list(atom.zones))
        event_ids_json = json.dumps(list(atom.event_ids))
        sub_labels_json = json.dumps(list(atom.sub_labels))
        dir_ = direction if direction is not None else _EMPTY_DIRECTION

        if existing is not None:
            current_encounter_id = str(existing["encounter_id"])
            # A human decision (split/pin) locks this atom's membership -- it is
            # never re-homed by a later decide()/reconcile pass, sealed donor or
            # not. `pin_atom`/`split_atom` are the only ways to move it after
            # that; see docs/encounters.md "Correcting encounters".
            human_locked = existing["link_reason"] in ("pinned", "split")
            sealed_rehome = (
                not human_locked
                and decision.encounter_id is not None
                and decision.encounter_id != current_encounter_id
                and _encounter_sealed(conn, current_encounter_id)
            )
            founder_rehome = (
                not human_locked
                and not sealed_rehome
                and decision.encounter_id is not None
                and decision.encounter_id != current_encounter_id
                and decision.reason != "new"
                and not _encounter_sealed(conn, current_encounter_id)
                and existing["link_reason"] == "new"
                and _member_count(conn, current_encounter_id) == 1
            )
            if sealed_rehome or founder_rehome:
                encounter_id = decision.encounter_id
                assert encounter_id is not None
                _ensure_encounter(conn, encounter_id, atom, now)
                existing_end_time = existing["end_time"]
                end_time = atom.end_time if atom.end_time is not None else existing_end_time
                conn.execute(
                    "UPDATE encounter_members SET encounter_id = ?, camera = ?, start_time = ?, "
                    "end_time = ?, severity = ?, labels_json = ?, zones_json = ?, "
                    "event_ids_json = ?, sub_labels_json = ?, link_reason = ?, confidence = ?, "
                    "joined_at = ?, first_zone = ?, last_zone = ?, direction = ?, "
                    "heading_deg = ?, dir_source = ?, lead_label = COALESCE(?, lead_label) "
                    "WHERE atom_id = ?",
                    (
                        encounter_id,
                        atom.camera,
                        atom.start_time,
                        end_time,
                        atom.severity,
                        labels_json,
                        zones_json,
                        event_ids_json,
                        sub_labels_json,
                        decision.reason,
                        decision.confidence,
                        now,
                        dir_.first_zone,
                        dir_.last_zone,
                        dir_.direction,
                        dir_.heading_deg,
                        dir_.source,
                        dir_.lead_label or None,
                        atom.atom_id,
                    ),
                )
                _donor_after_move(conn, current_encounter_id, now, stamper)
            else:
                encounter_id = current_encounter_id
                existing_end_time = existing["end_time"]
                end_time = atom.end_time if atom.end_time is not None else existing_end_time
                conn.execute(
                    "UPDATE encounter_members SET camera = ?, start_time = ?, end_time = ?, "
                    "severity = ?, labels_json = ?, zones_json = ?, event_ids_json = ?, "
                    "sub_labels_json = ?, first_zone = ?, last_zone = ?, direction = ?, "
                    "heading_deg = ?, dir_source = ?, lead_label = COALESCE(?, lead_label) "
                    "WHERE atom_id = ?",
                    (
                        atom.camera,
                        atom.start_time,
                        end_time,
                        atom.severity,
                        labels_json,
                        zones_json,
                        event_ids_json,
                        sub_labels_json,
                        dir_.first_zone,
                        dir_.last_zone,
                        dir_.direction,
                        dir_.heading_deg,
                        dir_.source,
                        dir_.lead_label or None,
                        atom.atom_id,
                    ),
                )
        else:
            # Defense in depth: `service._link_review` already refuses to link a
            # brand-new atom with start_time <= 0 (it waits for the reconciler,
            # which always sources start_time from Frigate's NOT NULL
            # reviewsegment column), but a member must never be *written* with
            # start_time <= 0 regardless of caller -- that's what produced the
            # ~465 zero-start rows `encounters repair` cleans up. See
            # docs/encounters.md "Repair".
            if atom.start_time <= 0:
                raise ValueError(
                    f"upsert_atom: refusing to insert new member {atom.atom_id!r} with "
                    f"start_time={atom.start_time} <= 0"
                )
            encounter_id = decision.encounter_id or uuid.uuid4().hex
            _ensure_encounter(conn, encounter_id, atom, now)
            conn.execute(
                "INSERT INTO encounter_members (atom_id, encounter_id, camera, start_time, "
                "end_time, severity, labels_json, zones_json, event_ids_json, sub_labels_json, "
                "link_reason, confidence, joined_at, first_zone, last_zone, direction, "
                "heading_deg, dir_source, lead_label) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    atom.atom_id,
                    encounter_id,
                    atom.camera,
                    atom.start_time,
                    atom.end_time,
                    atom.severity,
                    labels_json,
                    zones_json,
                    event_ids_json,
                    sub_labels_json,
                    decision.reason,
                    decision.confidence,
                    now,
                    dir_.first_zone,
                    dir_.last_zone,
                    dir_.direction,
                    dir_.heading_deg,
                    dir_.source,
                    dir_.lead_label or None,
                ),
            )

        recompute(conn, encounter_id, stamper=stamper)
        conn.execute("UPDATE encounters SET updated_at = ? WHERE id = ?", (now, encounter_id))
        if commit:
            conn.commit()
        return encounter_id
    except Exception:
        if began_here:
            conn.rollback()
        raise


def _stamp_input(m: sqlite3.Row) -> dict[str, Any]:
    """One member row in the shape `notability.stamp` reads."""
    return {
        "camera": m["camera"],
        "start_time": m["start_time"],
        "end_time": m["end_time"],
        "labels": _loads_list(m["labels_json"]),
        "zones": _loads_list(m["zones_json"]),
        "sub_labels": _loads_list(m["sub_labels_json"]),
    }


def stamp_inputs(conn: sqlite3.Connection, encounter_id: str) -> list[dict[str, Any]]:
    """The encounter's members as the stamper sees them (read-only; used by
    `encounters restamp --dry-run`)."""
    rows = conn.execute(
        "SELECT camera, start_time, end_time, labels_json, zones_json, sub_labels_json "
        "FROM encounter_members WHERE encounter_id = ? ORDER BY start_time, joined_at",
        (encounter_id,),
    ).fetchall()
    return [_stamp_input(r) for r in rows]


def recompute(
    conn: sqlite3.Connection, encounter_id: str, *, stamper: Stamper | None = None
) -> None:
    """Recompute one encounter's aggregate columns from its current members.

    With a `stamper`, also writes the notability stamp (`tag`, `place`,
    `outcome`, `tag_reason`) in the same UPDATE; without one those four
    columns are left exactly as they were. The stamp is therefore fixed at
    the moment the members last changed -- `seal_stale` never restamps."""
    members = conn.execute(
        "SELECT camera, start_time, end_time, severity, labels_json, zones_json, "
        "event_ids_json, sub_labels_json FROM encounter_members "
        "WHERE encounter_id = ? ORDER BY start_time, joined_at",
        (encounter_id,),
    ).fetchall()
    if not members:
        return

    cameras: list[str] = []
    labels: set[str] = set()
    identities: set[str] = set()
    zones: set[str] = set()
    positive_starts = [m["start_time"] for m in members if m["start_time"] > 0]
    start_time = min(positive_starts) if positive_starts else min(m["start_time"] for m in members)
    any_open = any(m["end_time"] is None for m in members)
    end_time = None if any_open else max(m["end_time"] for m in members)
    peak_severity = "alert" if any(m["severity"] == "alert" for m in members) else "detection"

    primary_event_id: str | None = None
    fallback_event_id: str | None = None
    for m in members:
        if m["camera"] not in cameras:
            cameras.append(m["camera"])
        labels |= set(_loads_list(m["labels_json"]))
        identities |= set(_loads_list(m["sub_labels_json"]))
        zones |= set(_loads_list(m["zones_json"]))
        event_ids = _loads_list(m["event_ids_json"])
        if event_ids:
            if fallback_event_id is None:
                fallback_event_id = event_ids[0]
            if primary_event_id is None and m["severity"] == "alert":
                primary_event_id = event_ids[0]
    if primary_event_id is None:
        primary_event_id = fallback_event_id

    set_sql = (
        "start_time = ?, end_time = ?, cameras_json = ?, labels_json = ?, "
        "identities_json = ?, zones_json = ?, primary_event_id = ?, peak_severity = ?, "
        "atom_count = ?"
    )
    params: list[Any] = [
        start_time,
        end_time,
        json.dumps(cameras),
        json.dumps(sorted(labels)),
        json.dumps(sorted(identities)),
        json.dumps(sorted(zones)),
        primary_event_id,
        peak_severity,
        len(members),
    ]
    if stamper is not None:
        stamp = stamper([_stamp_input(m) for m in members])
        set_sql += ", tag = ?, place = ?, outcome = ?, tag_reason = ?"
        params += [stamp.tag, stamp.place, stamp.outcome, stamp.reason]
    params.append(encounter_id)
    conn.execute(f"UPDATE encounters SET {set_sql} WHERE id = ?", params)


def seal_stale(conn: sqlite3.Connection, now: float, cfg: LinkerConfig) -> int:
    """Seal every open encounter that's gone quiet or hit the duration cap.

    "Quiet" = no member end/start seen for more than 1.5x the largest
    configured gap; a live encounter well past `max_duration_s` is sealed
    outright even if it's still active, matching the linker's own hard cap.

    A member with `end_time IS NULL` is still active, so it contributes
    `now` (not its own `start_time`) to `last_end` -- an encounter with a
    genuinely open member is therefore never "quiet" (its `now - last_end`
    is ~0) and is never sealed by that rule. It CAN still be sealed by the
    `max_duration_s` cap even while open, matching the linker's own hard
    reject on an atom whose start is more than `max_duration_s` past the
    encounter's start.
    """
    largest_gap = max(cfg.gap_s.values()) if cfg.gap_s else 60.0
    threshold = 1.5 * largest_gap
    rows = conn.execute(
        "SELECT e.id AS id, e.start_time AS start_time, "
        "MAX(COALESCE(m.end_time, ?)) AS last_end "
        "FROM encounters e JOIN encounter_members m ON m.encounter_id = e.id "
        "WHERE e.sealed_at IS NULL GROUP BY e.id",
        (now,),
    ).fetchall()
    sealed = 0
    for row in rows:
        last_end = row["last_end"]
        span = last_end - row["start_time"]
        if (now - last_end) > threshold or span >= cfg.max_duration_s:
            conn.execute(
                "UPDATE encounters SET sealed_at = ?, updated_at = ? WHERE id = ?",
                (now, now, row["id"]),
            )
            sealed += 1
    conn.commit()
    return sealed


def _recent_where(
    *,
    since: float | None,
    before: float | None,
    camera: str | Sequence[str] | None,
    severity: str | None,
    tag: str | None,
    labels: Sequence[str] | None,
    places: Sequence[str] | None,
    person_cluster: int | None,
) -> tuple[str, list[Any]]:
    """The shared WHERE clause (with leading ` WHERE `, or empty) + params
    for `list_recent` / `count_recent`."""
    clauses: list[str] = []
    params: list[Any] = []
    if since is not None:
        clauses.append("start_time >= ?")
        params.append(since)
    if before is not None:
        clauses.append("start_time < ?")
        params.append(before)
    camera_values = [camera] if isinstance(camera, str) else list(camera or [])
    camera_values = [c for c in camera_values if c]
    if camera_values:
        marks = ",".join("?" for _ in camera_values)
        clauses.append(
            f"EXISTS (SELECT 1 FROM json_each(encounters.cameras_json) WHERE value IN ({marks}))"
        )
        params.extend(camera_values)
    if severity:
        clauses.append("peak_severity = ?")
        params.append(severity)
    if tag == "notable":
        clauses.append("(tag = 'notable' OR tag IS NULL)")
    elif tag:
        clauses.append("tag = ?")
        params.append(tag)
    label_values = [v.lower() for v in (labels or []) if v]
    if label_values:
        marks = ",".join("?" for _ in label_values)
        clauses.append(
            "(EXISTS (SELECT 1 FROM json_each(encounters.labels_json) "
            f"WHERE lower(value) IN ({marks})) "
            "OR EXISTS (SELECT 1 FROM json_each(encounters.identities_json) "
            f"WHERE lower(value) IN ({marks})))"
        )
        params.extend(label_values)
        params.extend(label_values)
    place_values = [p for p in (places or []) if p]
    if place_values:
        marks = ",".join("?" for _ in place_values)
        clauses.append(f"place IN ({marks})")
        params.extend(place_values)
    if person_cluster is not None:
        clauses.append(
            "EXISTS (SELECT 1 FROM encounter_members m, json_each(m.event_ids_json) j "
            "JOIN face_enrichments fe ON fe.event_id = j.value "
            "WHERE m.encounter_id = encounters.id AND fe.cluster_id = ? "
            "AND fe.excluded_at IS NULL)"
        )
        params.append(person_cluster)
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), params


def list_recent(
    conn: sqlite3.Connection,
    *,
    since: float | None = None,
    before: float | None = None,
    limit: int = 200,
    camera: str | Sequence[str] | None = None,
    severity: str | None = None,
    tag: str | None = None,
    labels: Sequence[str] | None = None,
    places: Sequence[str] | None = None,
    person_cluster: int | None = None,
) -> list[dict[str, Any]]:
    """Newest first by `start_time` (ties broken by `id`, so a page is stable).

    Every filter is applied in SQL, so `limit` counts filtered rows. `since`
    is inclusive, `before` exclusive (`start_time < before`): a client pages
    by passing the last row's `start` as `before`. Either bound may be
    omitted -- the caller decides whether a default window applies.

    Filters combine with AND. `camera` is one name or any-of a sequence;
    `tag` is "notable" (which also matches never-stamped NULL rows) or
    "background"; `labels` matches case-insensitively against the labels or
    recognised identities; `places` matches the stamped place class;
    `person_cluster` keeps encounters with a live (non-excluded) face sighting
    of that cluster id on any member event.
    """
    where, params = _recent_where(
        since=since,
        before=before,
        camera=camera,
        severity=severity,
        tag=tag,
        labels=labels,
        places=places,
        person_cluster=person_cluster,
    )
    sql = "SELECT * FROM encounters" + where
    sql += " ORDER BY start_time DESC, id DESC LIMIT ?"
    params.append(limit)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def count_recent(
    conn: sqlite3.Connection,
    *,
    since: float | None = None,
    before: float | None = None,
    camera: str | Sequence[str] | None = None,
    severity: str | None = None,
    tag: str | None = None,
    labels: Sequence[str] | None = None,
    places: Sequence[str] | None = None,
    person_cluster: int | None = None,
) -> int:
    """How many rows `list_recent` would match with the same filters and no
    limit."""
    where, params = _recent_where(
        since=since,
        before=before,
        camera=camera,
        severity=severity,
        tag=tag,
        labels=labels,
        places=places,
        person_cluster=person_cluster,
    )
    row = conn.execute("SELECT COUNT(*) FROM encounters" + where, params).fetchone()
    return int(row[0])


def get(conn: sqlite3.Connection, encounter_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM encounters WHERE id = ?", (encounter_id,)).fetchone()
    return dict(row) if row is not None else None


def members(conn: sqlite3.Connection, encounter_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM encounter_members WHERE encounter_id = ? ORDER BY start_time, joined_at",
        (encounter_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def members_for(
    conn: sqlite3.Connection, encounter_ids: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """`members()` for many encounters in one query per 500 ids (no N+1)."""
    out: dict[str, list[dict[str, Any]]] = {eid: [] for eid in encounter_ids}
    ids = list(out)
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        placeholders = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"SELECT * FROM encounter_members WHERE encounter_id IN ({placeholders}) "
            "ORDER BY start_time, joined_at",
            chunk,
        ).fetchall()
        for r in rows:
            out[r["encounter_id"]].append(dict(r))
    return out


def decisions_for(conn: sqlite3.Connection, atom_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM encounter_decisions WHERE atom_id = ? ORDER BY created_at", (atom_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def add_decision(
    conn: sqlite3.Connection,
    atom_id: str,
    action: str,
    encounter_id: str,
    note: str | None,
    now: float,
) -> None:
    """Record one human decision, replacing any existing decision for the
    same atom+action+encounter (the table's PK)."""
    conn.execute(
        "INSERT INTO encounter_decisions (atom_id, action, encounter_id, created_at, note) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(atom_id, action, encounter_id) DO UPDATE SET "
        "created_at = excluded.created_at, note = excluded.note",
        (atom_id, action, encounter_id, f"{now:.6f}", note),
    )


def clear_decisions(conn: sqlite3.Connection, atom_id: str) -> None:
    conn.execute("DELETE FROM encounter_decisions WHERE atom_id = ?", (atom_id,))


def split_atom(
    conn: sqlite3.Connection,
    atom_id: str,
    now: float,
    *,
    commit: bool = True,
    stamper: Stamper | None = None,
) -> str:
    """Split `atom_id` out of its current encounter into a fresh one of its
    own, recording a `split` decision against the donor. The new encounter's
    single member gets `link_reason='split'` -- never treated as a lone
    founder (`founder_singleton` requires `link_reason == 'new'`), and never
    re-homed by `upsert_atom` (see the `human_locked` guard there)."""
    row = _member_row(conn, atom_id)
    if row is None:
        raise ValueError(f"no such atom: {atom_id}")
    donor_id = str(row["encounter_id"])
    add_decision(conn, atom_id, "split", donor_id, None, now)

    new_encounter_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO encounters (id, start_time, end_time, sealed_at, cameras_json, "
        "labels_json, identities_json, zones_json, primary_event_id, peak_severity, "
        "atom_count, updated_at) VALUES (?, ?, NULL, NULL, '[]', '[]', '[]', '[]', NULL, "
        "'detection', 0, ?)",
        (new_encounter_id, row["start_time"], now),
    )
    conn.execute(
        "UPDATE encounter_members SET encounter_id = ?, link_reason = 'split', "
        "confidence = 1.0, joined_at = ? WHERE atom_id = ?",
        (new_encounter_id, now, atom_id),
    )
    _donor_after_move(conn, donor_id, now, stamper)
    recompute(conn, new_encounter_id, stamper=stamper)
    conn.execute("UPDATE encounters SET updated_at = ? WHERE id = ?", (now, new_encounter_id))
    if commit:
        conn.commit()
    return new_encounter_id


def pin_atom(
    conn: sqlite3.Connection,
    atom_id: str,
    target_encounter_id: str,
    now: float,
    *,
    commit: bool = True,
    stamper: Stamper | None = None,
) -> str:
    """Pin `atom_id` into `target_encounter_id`, recording a `pin` decision
    and clearing any `split` decision that named this same target (a pin
    overrides an earlier split-away-from-here). The target may be sealed or
    unsealed; a sealed target stays sealed."""
    row = _member_row(conn, atom_id)
    if row is None:
        raise ValueError(f"no such atom: {atom_id}")
    if (
        conn.execute("SELECT 1 FROM encounters WHERE id = ?", (target_encounter_id,)).fetchone()
        is None
    ):
        raise ValueError(f"no such encounter: {target_encounter_id}")

    donor_id = str(row["encounter_id"])
    add_decision(conn, atom_id, "pin", target_encounter_id, None, now)
    conn.execute(
        "DELETE FROM encounter_decisions WHERE atom_id = ? AND action = 'split' "
        "AND encounter_id = ?",
        (atom_id, target_encounter_id),
    )

    conn.execute(
        "UPDATE encounter_members SET encounter_id = ?, link_reason = 'pinned', "
        "confidence = 1.0, joined_at = ? WHERE atom_id = ?",
        (target_encounter_id, now, atom_id),
    )
    if donor_id != target_encounter_id:
        _donor_after_move(conn, donor_id, now, stamper)
    recompute(conn, target_encounter_id, stamper=stamper)
    conn.execute("UPDATE encounters SET updated_at = ? WHERE id = ?", (now, target_encounter_id))
    if commit:
        conn.commit()
    return target_encounter_id


def merge_encounters(
    conn: sqlite3.Connection,
    source_id: str,
    target_id: str,
    now: float,
    *,
    commit: bool = True,
    stamper: Stamper | None = None,
) -> int:
    """Pin every member of `source_id` into `target_id` (recording a pin
    decision per atom). `source_id` is deleted once empty. Returns the
    number of atoms moved."""
    if conn.execute("SELECT 1 FROM encounters WHERE id = ?", (target_id,)).fetchone() is None:
        raise ValueError(f"no such encounter: {target_id}")
    if source_id == target_id:
        raise ValueError("source and target must differ")
    member_rows = conn.execute(
        "SELECT atom_id FROM encounter_members WHERE encounter_id = ?", (source_id,)
    ).fetchall()
    atom_ids = [str(r["atom_id"]) for r in member_rows]
    for atom_id in atom_ids:
        pin_atom(conn, atom_id, target_id, now, commit=False, stamper=stamper)
    if commit:
        conn.commit()
    return len(atom_ids)


def undo_decisions(
    conn: sqlite3.Connection, atom_id: str, now: float, *, commit: bool = True
) -> None:
    """Clear every decision recorded for `atom_id`. Membership is left as-is
    -- this only lifts the constraint on *future* re-links; a later
    decide()/reconcile pass is free to move the atom again (unless its
    membership row still says 'pinned'/'split', which `undo_decisions` does
    not change -- see docs/encounters.md)."""
    clear_decisions(conn, atom_id)
    if commit:
        conn.commit()


def list_observations(
    conn: sqlite3.Connection,
    *,
    start: float,
    end: float,
    cameras: list[str] | None = None,
    labels: list[str] | None = None,
    limit: int = 500,
) -> list[dict[str, Any]]:
    """Membership rows (docs/encounters.md "Observations") whose span
    overlaps [start, end], newest first. An open member (`end_time IS NULL`)
    always overlaps a window ending in the future, same "still active"
    treatment as `_row_to_open`. `labels` matches if ANY requested label is
    in the row's `labels_json` (python-side, since it's a JSON column)."""
    sql = (
        "SELECT * FROM encounter_members WHERE start_time <= ? "
        "AND (end_time IS NULL OR end_time >= ?)"
    )
    params: list[Any] = [end, start]
    if cameras:
        placeholders = ",".join("?" for _ in cameras)
        sql += f" AND camera IN ({placeholders})"
        params.extend(cameras)
    sql += " ORDER BY start_time DESC LIMIT ?"
    params.append(max(limit * 4, limit))  # over-fetch a bit to survive label filtering
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    if labels:
        wanted = set(labels)
        rows = [r for r in rows if wanted & set(_loads_list(r["labels_json"]))]
    return rows[:limit]


def observation(conn: sqlite3.Connection, atom_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM encounter_members WHERE atom_id = ?", (atom_id,)).fetchone()
    return dict(row) if row is not None else None


def observation_neighbours(
    conn: sqlite3.Connection, atom_id: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(prev, next) sibling membership rows in the same encounter, ordered by
    start_time -- None on either side when `atom_id` is first/last (or the
    only member)."""
    row = observation(conn, atom_id)
    if row is None:
        return None, None
    siblings = members(conn, row["encounter_id"])
    idx = next((i for i, m in enumerate(siblings) if m["atom_id"] == atom_id), None)
    if idx is None:
        return None, None
    prev = siblings[idx - 1] if idx > 0 else None
    nxt = siblings[idx + 1] if idx + 1 < len(siblings) else None
    return prev, nxt


def members_missing_direction(
    conn: sqlite3.Connection, limit: int | None = None
) -> list[dict[str, Any]]:
    """Membership rows with no direction yet computed (`dir_source == ''`) --
    the backfill CLI's rewalk set (`marcellus encounters backfill-direction`).
    Oldest first, so a limited run makes steady progress across restarts."""
    sql = "SELECT * FROM encounter_members WHERE dir_source = '' ORDER BY start_time"
    params: list[Any] = []
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def set_direction(
    conn: sqlite3.Connection, atom_id: str, direction: Direction, *, commit: bool = True
) -> None:
    """Rewrite just the direction columns for one membership row (backfill
    CLI) -- everything else about the row is left untouched. A lead label
    already on the row survives a rewalk that found none (`COALESCE`)."""
    conn.execute(
        "UPDATE encounter_members SET first_zone = ?, last_zone = ?, direction = ?, "
        "heading_deg = ?, dir_source = ?, lead_label = COALESCE(?, lead_label) "
        "WHERE atom_id = ?",
        (
            direction.first_zone,
            direction.last_zone,
            direction.direction,
            direction.heading_deg,
            direction.source,
            direction.lead_label or None,
            atom_id,
        ),
    )
    if commit:
        conn.commit()


def get_watermark(conn: sqlite3.Connection) -> float | None:
    row = conn.execute("SELECT value FROM encounter_state WHERE key = 'watermark'").fetchone()
    return float(row["value"]) if row is not None else None


def get_state_float(conn: sqlite3.Connection, key: str) -> float | None:
    """Generic `encounter_state` float reader (e.g. `transitions_learned_at`,
    same table `get_watermark`/`set_watermark` use for `watermark`)."""
    row = conn.execute("SELECT value FROM encounter_state WHERE key = ?", (key,)).fetchone()
    return float(row["value"]) if row is not None else None


def set_state_float(
    conn: sqlite3.Connection, key: str, value: float, *, commit: bool = True
) -> None:
    conn.execute(
        "INSERT INTO encounter_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
    if commit:
        conn.commit()


def set_watermark(conn: sqlite3.Connection, value: float) -> None:
    conn.execute(
        "INSERT INTO encounter_state (key, value) VALUES ('watermark', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(value),),
    )
    conn.commit()


def members_in_window(
    conn: sqlite3.Connection, camera: str, start: float, end: float, *, limit: int = 20
) -> list[dict[str, Any]]:
    """Membership rows on `camera` whose `start_time` falls in `[start, end]`
    (M5, "Suggested continuations": the candidate search for one neighbour
    camera's predicted window), oldest first, capped at `limit`."""
    rows = conn.execute(
        "SELECT * FROM encounter_members WHERE camera = ? AND start_time >= ? "
        "AND start_time <= ? ORDER BY start_time LIMIT ?",
        (camera, start, end, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def cameras_with_learned_transition(conn: sqlite3.Connection, camera: str) -> set[str]:
    """Every `cam_b` with a `camera_transitions` row directed `camera -> cam_b`
    (M5's candidate neighbour set includes learned-only edges, not just
    adjacency-graph ones)."""
    rows = conn.execute(
        "SELECT DISTINCT cam_b FROM camera_transitions WHERE cam_a = ?", (camera,)
    ).fetchall()
    return {str(r["cam_b"]) for r in rows}


def has_pin_decision(conn: sqlite3.Connection, atom_id: str, encounter_id: str) -> bool:
    """True if `atom_id` carries a human `pin` decision naming `encounter_id`
    (M5's `bucket(pinned=...)` -- a pin can outrun `upsert_atom` re-homing
    the membership row itself)."""
    row = conn.execute(
        "SELECT 1 FROM encounter_decisions WHERE atom_id = ? AND action = 'pin' "
        "AND encounter_id = ?",
        (atom_id, encounter_id),
    ).fetchone()
    return row is not None


# --------------------------------------------------------------------------
# Geometry shadow mode (encounters/geometry.py): record-only verdict rows.
# --------------------------------------------------------------------------

GEOMETRY_MIN_AGE_S = 30.0
GEOMETRY_WINDOW_S = 86400.0


def upsert_geometry(
    conn: sqlite3.Connection,
    atom_id: str,
    encounter_id: str,
    link_reason: str,
    verdict: str,
    detail: dict[str, Any],
    evaluated_at: float,
    *,
    commit: bool = True,
) -> None:
    conn.execute(
        "INSERT INTO encounter_geometry "
        "(atom_id, encounter_id, link_reason, verdict, detail_json, evaluated_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(atom_id) DO UPDATE SET "
        "encounter_id = excluded.encounter_id, link_reason = excluded.link_reason, "
        "verdict = excluded.verdict, detail_json = excluded.detail_json, "
        "evaluated_at = excluded.evaluated_at",
        (atom_id, encounter_id, link_reason, verdict, json.dumps(detail, sort_keys=True),
         evaluated_at),
    )
    if commit:
        conn.commit()


def _geometry_dict(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    try:
        detail = json.loads(out.pop("detail_json") or "{}")
    except ValueError:
        detail = {}
    out["detail"] = detail if isinstance(detail, dict) else {}
    return out


def geometry_for_encounter(
    conn: sqlite3.Connection, encounter_id: str,
) -> dict[str, dict[str, Any]]:
    """`atom_id -> row` for the members currently in `encounter_id` whose row
    was evaluated for that same encounter (stale rows are not returned)."""
    rows = conn.execute(
        "SELECT g.* FROM encounter_geometry g JOIN encounter_members m "
        "ON m.atom_id = g.atom_id AND m.encounter_id = g.encounter_id "
        "WHERE g.encounter_id = ?",
        (encounter_id,),
    ).fetchall()
    return {r["atom_id"]: _geometry_dict(r) for r in rows}


def attach_geometry(conn: sqlite3.Connection, member_rows: list[dict[str, Any]]) -> None:
    """Set `row["geometry_row"]` on each member row that has a current verdict."""
    for eid in {str(m["encounter_id"]) for m in member_rows}:
        found = geometry_for_encounter(conn, eid)
        for m in member_rows:
            if m["encounter_id"] == eid and m["atom_id"] in found:
                m["geometry_row"] = found[m["atom_id"]]


def pending_geometry(
    conn: sqlite3.Connection, now: float, limit: int,
    *, min_age_s: float = GEOMETRY_MIN_AGE_S, window_s: float = GEOMETRY_WINDOW_S,
) -> list[dict[str, Any]]:
    """Member rows whose atom ended at least `min_age_s` ago, inside the last
    `window_s`, with no geometry row or one for a different encounter than the
    member's current one. Newest first."""
    rows = conn.execute(
        "SELECT m.* FROM encounter_members m "
        "LEFT JOIN encounter_geometry g ON g.atom_id = m.atom_id "
        "WHERE m.end_time IS NOT NULL AND m.end_time <= ? AND m.end_time >= ? "
        "AND (g.atom_id IS NULL OR g.encounter_id != m.encounter_id) "
        "ORDER BY m.end_time DESC, m.atom_id LIMIT ?",
        (now - min_age_s, now - window_s, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def geometry_summary(conn: sqlite3.Connection, since: float) -> list[dict[str, Any]]:
    """Counts per (link_reason, verdict) of current rows evaluated since `since`."""
    rows = conn.execute(
        "SELECT g.link_reason AS link_reason, g.verdict AS verdict, COUNT(*) AS n "
        "FROM encounter_geometry g JOIN encounter_members m "
        "ON m.atom_id = g.atom_id AND m.encounter_id = g.encounter_id "
        "WHERE g.evaluated_at >= ? GROUP BY g.link_reason, g.verdict "
        "ORDER BY g.link_reason, g.verdict",
        (since,),
    ).fetchall()
    return [dict(r) for r in rows]


def recent_geometry_flags(
    conn: sqlite3.Connection, since: float, limit: int = 50,
) -> list[dict[str, Any]]:
    """Newest `contradict_*` and `missed_link` rows (current ones only)."""
    rows = conn.execute(
        "SELECT g.* FROM encounter_geometry g JOIN encounter_members m "
        "ON m.atom_id = g.atom_id AND m.encounter_id = g.encounter_id "
        "WHERE g.evaluated_at >= ? AND (substr(g.verdict, 1, 11) = 'contradict_' "
        "OR g.verdict = 'missed_link') "
        "ORDER BY g.evaluated_at DESC, g.atom_id LIMIT ?",
        (since, limit),
    ).fetchall()
    return [_geometry_dict(r) for r in rows]
