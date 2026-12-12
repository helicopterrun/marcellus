"""`EncounterService`: the live MQTT hook, the reconciler ("belt"), and
`/healthz` status (docs/encounters.md "service.py").
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass

from marcellus import db
from marcellus.analysis.clock_offset import event_clock_shift
from marcellus.config import Settings
from marcellus.encounters import geometry_eval, notability, store, visit_class
from marcellus.encounters.adjacency import Adjacency
from marcellus.encounters.linker import Atom, LinkerConfig, apply, decide, normalise_labels
from marcellus.encounters.observations import Direction, load_direction
from marcellus.encounters.transitions import (
    learn,
    load_transitions,
    transition_config_from_settings,
)
from marcellus.push.models import ReviewEvent
from marcellus.zones import drop_disabled

logger = logging.getLogger(__name__)

#: Bound on the live-hook queue (see `EncounterService.observe_review`). Sized
#: generously above any plausible MQTT review burst -- the reconciler is the
#: safety net if it's ever exceeded, so dropping past this point is fine.
_QUEUE_MAXSIZE = 1000

#: A visit-class change is announced on MQTT only when the visit's newest
#: evidence is at most this old (seconds): live visits, never backfill.
_ANNOUNCE_MAX_AGE_S = 60.0

#: Grace period (seconds) before a member row with no matching `reviewsegment`
#: row is considered vanished. Frigate publishes the MQTT new/update message
#: (which the live hook links immediately) before it writes the `reviewsegment`
#: row -- that only happens when the segment closes -- so a just-linked, still
#: open atom legitimately has no reviewsegment row yet. Vanished-segment
#: cleanup therefore only ever considers CLOSED members (`end_time IS NOT
#: NULL`) whose end_time is older than this grace window; a NULL end_time is
#: never eligible for removal regardless of age.
_VANISH_GRACE_S = 300.0

#: Consecutive reconcile cycles that may skip because the sidecar DB's write
#: lock stayed busy past `busy_timeout`. A brief queue is routine and the next
#: cycle catches up; this many in a row (about 5 minutes) is a wedge, so the
#: cycle then raises and `status()` reports the error instead of staying "ok".
_LOCK_SKIP_LIMIT = 10


@dataclass(frozen=True)
class ReconcileStats:
    rows: int
    new: int
    updated: int
    sealed: int
    skipped: int = 0
    errors: int = 0
    removed: int = 0


def _linker_config(settings: Settings, conn: sqlite3.Connection | None) -> LinkerConfig:
    """Build the pure `LinkerConfig` a reconcile cycle/the live worker will
    use. `conn` loads `camera_transitions` (M3) once per cycle when
    `encounters.use_learned_gaps` is on -- the live path (`_link_review`)
    never queries per atom, it just reuses `self._cfg`, same pattern as
    `_refresh_adjacency`/`self.adjacency`. `conn` is None at construction
    time (no connection open yet); `reconcile` always passes one, so the
    live worker picks up learned transitions after the first cycle."""
    enc = settings.encounters
    transitions = None
    if enc.use_learned_gaps and conn is not None:
        transitions = load_transitions(conn)
    return LinkerConfig(
        gap_s=dict(enc.gap_s),
        max_duration_s=enc.max_duration_s,
        recent_cameras=enc.recent_cameras,
        min_copresence_s=enc.min_copresence_s,
        transitions=transitions,
        transition_slack=enc.transition_slack,
    )


def _review_data(raw: object) -> dict[str, object]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _freeze_pairs(pairs: list[list[str]]) -> tuple[tuple[str, ...], ...]:
    """Hashable/comparable snapshot of an `encounters.adjacency`/
    `not_adjacent` list, for change detection between reconcile cycles."""
    return tuple(tuple(pair) for pair in pairs)


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(x) for x in value)


class EncounterService:
    """Owns encounter linking: `observe_review` is the live per-message hook
    (wired as `PushEngine`'s `on_review`), `reconcile` is the periodic
    backfill/repair sweep run via `asyncio.to_thread`.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        adjacency: Adjacency,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.adjacency = adjacency
        self._now = now
        self._cfg = _linker_config(settings, None)
        self._stamper = notability.stamper_for(settings)
        # Cache of the adjacency/not_adjacent lists `self.adjacency` was last
        # built from, so `reconcile` only re-derives zones + rebuilds the
        # graph when a tuning override actually changed one of them, not on
        # every cycle.
        self._adjacency_cfg: tuple[tuple[tuple[str, ...], ...], tuple[tuple[str, ...], ...]] = (
            _freeze_pairs(settings.encounters.adjacency),
            _freeze_pairs(settings.encounters.not_adjacent),
        )
        self._last_reconcile: ReconcileStats | None = None
        self._last_reconcile_at: float | None = None
        self._last_error: str | None = None
        self._last_prune_at: float | None = None
        self._lock_skips = 0
        self._geometry_failed: dict[str, float] = {}
        # Live-hook decoupling (see `observe_review`/`run_worker`): sqlite
        # writes never happen on the caller's thread/loop, only inside the
        # worker (via `asyncio.to_thread`) or `reconcile`.
        self._queue: asyncio.Queue[ReviewEvent] = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
        self._queue_drop_logged = False
        #: `(topic, json_payload) -> sent?`, set by `server.py` to the push
        #: MQTT connection's `publish`. None = visit classes are not announced.
        self.publish_visit: Callable[[str, str], bool] | None = None

    def _conn(self) -> sqlite3.Connection:
        return db.open_sidecar(self.settings.sidecar.db_path)

    def _direction_for(self, atom: Atom) -> Direction | None:
        """Best-effort `Direction` for one atom's `event_ids`, opening its own
        short-lived Frigate RO connection -- the live hook (`_link_review`)
        has no Frigate connection open otherwise. Never raises: a missing/
        unreadable Frigate DB just means no direction this cycle, same as any
        other undeterminable case (`observations.load_direction`)."""
        try:
            frigate_conn = db.open_frigate_ro(self.settings.frigate.db_path)
        except Exception:  # noqa: BLE001 -- direction is best-effort, never fatal
            return None
        try:
            return load_direction(frigate_conn, atom.event_ids)
        except Exception:  # noqa: BLE001
            return None
        finally:
            frigate_conn.close()

    def _classify_visit(
        self,
        conn: sqlite3.Connection,
        encounter_id: str,
        *,
        frigate_conn: sqlite3.Connection | None = None,
        commit: bool = True,
    ) -> None:
        """Visit class for one encounter (`visit_class.py`), re-derived every
        time a member changes, and announced on MQTT when it changes
        (`_announce_visit`). Opens its own Frigate RO connection unless
        handed one. Never raises: a class is a side note, and must never
        block linking."""
        try:
            rig = visit_class.rig_from_settings(self.settings.encounters.visit_class)
            if rig is None:
                return
            own = frigate_conn is None
            fconn = db.open_frigate_ro(self.settings.frigate.db_path) if own else frigate_conn
            assert fconn is not None
            try:
                vc = visit_class.load(conn, fconn, encounter_id, rig)
            finally:
                if own:
                    fconn.close()
            before = visit_class.save(conn, encounter_id, vc)
            if commit:
                conn.commit()
            if vc is not None and vc.cls != before:
                enc = self.settings.encounters
                night = notability.is_night(self._now(), enc.latitude, enc.longitude)
                logger.info(
                    "encounters: visit %s class %s -> %s (%s, deepest %s ft past the line, %s)",
                    encounter_id,
                    before or "none",
                    vc.cls,
                    vc.reason,
                    vc.edge_ft,
                    "night" if night else "day",
                )
                self._announce_visit(rig, encounter_id, vc, before, night=night)
        except Exception:  # noqa: BLE001 -- record-only, never fatal
            logger.debug("encounters: visit class failed for %s", encounter_id, exc_info=True)

    def _announce_visit(
        self,
        rig: visit_class.Rig,
        encounter_id: str,
        vc: visit_class.VisitClass,
        before: str | None,
        *,
        night: bool,
    ) -> None:
        """Publish one class change to `<mqtt_topic>/<class>` through
        `publish_visit` (the push MQTT connection, wired in `server.py`).

        Only for a visit still in progress: the reconciler also classifies
        visits it backfills after downtime, and a light that comes on for
        somebody who left an hour ago is worse than no light. Best-effort,
        at most once per change: a broker that is down loses the message."""
        publish = self.publish_visit
        if publish is None or not rig.mqtt_topic:
            return
        now = self._now()
        if vc.latest_ts is None or now - vc.latest_ts > _ANNOUNCE_MAX_AGE_S:
            return
        payload = {
            "encounter_id": encounter_id,
            "class": vc.cls,
            "previous": before,
            "reason": vc.reason,
            "edge_ft": vc.edge_ft,
            "camera": rig.camera,
            "night": night,
            "ts": round(now, 3),
        }
        try:
            sent = publish(f"{rig.mqtt_topic}/{vc.cls}", json.dumps(payload))
        except Exception:  # noqa: BLE001 -- an announcement must never block linking
            logger.debug("encounters: visit announce failed for %s", encounter_id, exc_info=True)
            return
        if not sent:
            logger.warning(
                "encounters: visit %s class %s not announced (MQTT not connected)",
                encounter_id,
                vc.cls,
            )

    def _refresh_adjacency(self) -> None:
        """Rebuild `self.adjacency` when the effective `encounters.adjacency`/
        `not_adjacent` (tuning-overridable, live) lists differ from what it
        was last built from. Zone names only need loading from Frigate's
        config when that happens -- not on every reconcile cycle -- and the
        live worker (`_link_review`) picks up the rebuilt object for free
        since it reads `self.adjacency` on every call."""
        enc = self.settings.encounters
        current = (_freeze_pairs(enc.adjacency), _freeze_pairs(enc.not_adjacent))
        if current == self._adjacency_cfg:
            return
        from marcellus.encounters.adjacency import build_adjacency
        from marcellus.zones import load_camera_zones

        self.adjacency = build_adjacency(
            load_camera_zones(self.settings.frigate.config_path),
            extra=enc.adjacency,
            removed=enc.not_adjacent,
        )
        self._adjacency_cfg = current

    def _pin_split(
        self, conn: sqlite3.Connection, atom_id: str
    ) -> tuple[str | None, frozenset[str]]:
        decisions = store.decisions_for(conn, atom_id)
        pinned_to = next((d["encounter_id"] for d in decisions if d["action"] == "pin"), None)
        split_from = frozenset(d["encounter_id"] for d in decisions if d["action"] == "split")
        return pinned_to, split_from

    def observe_review(self, ev: ReviewEvent) -> None:
        """LIVE hook off `PushEngine.handle_event` -- never raises, never
        blocks. Only enqueues; `run_worker` (or, in tests, `process_pending`)
        does the actual sqlite linking work off the event loop.

        `PushEngine.handle_event` calls this synchronously, unawaited, right
        on the asyncio event loop that also serves MQTT and push delivery --
        opening a sqlite connection here would risk a `busy_timeout` wait
        (up to 3s) stalling that whole loop whenever the reconciler happens
        to be mid-write against the same WAL file.
        """
        try:
            self._queue.put_nowait(ev)
        except asyncio.QueueFull:
            if not self._queue_drop_logged:
                logger.warning(
                    "encounters: live-hook queue full (%d) -- dropping review "
                    "events until it drains; the reconciler will catch up",
                    self._queue.maxsize,
                )
                self._queue_drop_logged = True
        except Exception:  # noqa: BLE001 -- an encounters failure must never affect push
            logger.exception("encounters: observe_review failed to enqueue review %s", ev.review_id)

    def _link_review(self, ev: ReviewEvent) -> None:
        """The actual (sync, sqlite-touching) linking work for one live
        review message -- run via `asyncio.to_thread` from `run_worker`/
        `process_pending`, never directly on the event loop."""
        self.link_now(ev, classify=True)

    def link_now(self, ev: ReviewEvent, *, classify: bool = False) -> str | None:
        """Link one review inline and return the encounter id it landed in
        (None if it couldn't be linked at all).

        Same work as the queued path -- `_link_review` *is* this function --
        exposed as a return-valued call for the push pipeline, which needs
        the encounter id BEFORE it builds a payload (`push.encounter_threading`
        / `push.encounter_merge`). Run off the event loop by the caller
        (`asyncio.to_thread` under a timeout), never directly on it, for the
        same sqlite-blocking reason `observe_review` only enqueues.

        Idempotent with the worker: an atom already stored keeps its
        membership (`store.upsert_atom` only ever re-homes a sealed-donor or
        lone-founder atom), so whichever of the two paths runs second simply
        re-writes the same row and returns the same encounter id. Never
        raises -- an encounters failure must never affect push.

        `classify`: also derive the record-only visit class. Only the queued
        worker asks for it: the push path awaits this call under
        `push.encounter_link_timeout_s`, and the class's Frigate read must
        never be what makes a link miss that budget.
        """
        try:
            now = self._now()
            if ev.msg_type == "end":
                # Prefer Frigate's own end_time; fall back to wall clock only
                # if Frigate somehow sent none.
                end_time = ev.end_time if ev.end_time is not None else now
            else:
                end_time = None
            labels, qualifiers = normalise_labels(ev.labels)
            sub_labels = tuple(ev.sub_labels) + tuple(
                q for q in qualifiers if q not in ev.sub_labels
            )
            conn = self._conn()
            try:
                start_time = ev.start_time
                if start_time <= 0:
                    # Frigate occasionally sends `after.start_time` as 0/absent
                    # (prod has ~178 encounters seeded this way). A brand new
                    # atom with no true start_time can't be linked at all yet
                    # -- the reconciler will pick it up from Frigate's
                    # `reviewsegment` row, which does carry a real start_time.
                    # An atom we've already stored keeps its previously
                    # recorded start_time rather than regressing to 0.
                    existing_member = store.member_row(conn, ev.review_id)
                    if existing_member is None:
                        logger.debug(
                            "encounters: skipping live link for %s -- start_time <= 0 and "
                            "no stored member row yet; reconciler will backfill",
                            ev.review_id,
                        )
                        return None
                    start_time = float(existing_member["start_time"])

                atom = Atom(
                    atom_id=ev.review_id,
                    camera=ev.camera,
                    start_time=start_time,
                    end_time=end_time,
                    labels=labels,
                    zones=ev.zones,
                    event_ids=ev.track_ids,
                    sub_labels=sub_labels,
                    severity=ev.severity,
                )
                pinned_to, split_from = self._pin_split(conn, atom.atom_id)
                founder = store.founder_singleton(conn, atom.atom_id)
                exclude = split_from | ({founder} if founder is not None else frozenset())
                open_encounters = store.load_open(conn, now)
                decision = decide(
                    atom,
                    open_encounters,
                    self.adjacency,
                    self._cfg,
                    now=now,
                    pinned_to=pinned_to,
                    split_from=exclude,
                )
                direction = self._direction_for(atom)
                encounter_id = store.upsert_atom(
                    conn, atom, decision, now, direction=direction, stamper=self._stamper
                )
                if classify:
                    self._classify_visit(conn, encounter_id)
                return encounter_id
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 -- an encounters failure must never affect push
            logger.exception("encounters: linking failed for review %s", ev.review_id)
            return None

    async def run_worker(self) -> None:
        """Consume `observe_review`'s queue forever, one review at a time (in
        arrival order), doing the sqlite work via `asyncio.to_thread` so the
        event loop is never blocked on it. Started as its own task from the
        server lifespan; cancelled on shutdown."""
        while True:
            ev = await self._queue.get()
            try:
                await asyncio.to_thread(self._link_review, ev)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("encounters: link worker failed for review %s", ev.review_id)

    async def process_pending(self) -> None:
        """Drain whatever's currently queued, synchronously from the caller's
        point of view (each item still runs via `asyncio.to_thread`). Test
        helper -- `run_worker` is what actually services the queue in the
        running app."""
        while not self._queue.empty():
            ev = self._queue.get_nowait()
            await asyncio.to_thread(self._link_review, ev)

    def _atom_from_review_row(self, row: sqlite3.Row) -> Atom:
        camera = str(row["camera"])
        # The same shift the scrub reel applies (constant + segment clock),
        # so a linked encounter and the reel bar it opens agree.
        shift = event_clock_shift(self.settings, camera)
        data = _review_data(row["data"])
        start_time = shift.shift(float(row["start_time"]))
        end_time = shift.shift(float(row["end_time"])) if row["end_time"] is not None else None
        raw_sub_labels = _strings(data.get("sub_labels"))
        labels, qualifiers = normalise_labels(_strings(data.get("objects")))
        sub_labels = raw_sub_labels + tuple(q for q in qualifiers if q not in raw_sub_labels)
        return Atom(
            atom_id=str(row["id"]),
            camera=camera,
            start_time=start_time,
            end_time=end_time,
            labels=labels,
            zones=drop_disabled(_strings(data.get("zones"))),
            event_ids=_strings(data.get("detections")),
            sub_labels=sub_labels,
            severity=str(row["severity"]),
        )

    def reconcile(self) -> ReconcileStats:
        """BACKFILL/repair sweep over `reviewsegment` -- the "belt" catching
        anything the MQTT path missed or saw only partially. Sync; run via
        `asyncio.to_thread` from the server's loop."""
        self._refresh_adjacency()
        now = self._now()
        frigate_conn = db.open_frigate_ro(self.settings.frigate.db_path)
        sidecar_conn = self._conn()
        try:
            # Rebuild every reconcile (cheap) so gap_s/max_duration_s/
            # recent_cameras/min_copresence_s/use_learned_gaps/
            # transition_slack pick up a tuning override live, without
            # needing a restart to recreate the service. Loading
            # `camera_transitions` here (once per cycle) rather than in
            # `_link_review` keeps the live per-atom path free of any extra
            # DB query -- it just reuses `self._cfg` set here.
            self._cfg = _linker_config(self.settings, sidecar_conn)
            watermark = store.get_watermark(sidecar_conn)
            if watermark is None:
                since = now - self.settings.encounters.backfill_lookback_s
            else:
                since = watermark - self._cfg.max_duration_s

            frigate_read_failed = False
            try:
                rows = frigate_conn.execute(
                    "SELECT id, camera, start_time, end_time, severity, data "
                    "FROM reviewsegment WHERE start_time >= ? ORDER BY start_time",
                    (since,),
                ).fetchall()
            except sqlite3.Error:
                rows = []
                frigate_read_failed = True

            atoms = sorted(
                (self._atom_from_review_row(row) for row in rows), key=lambda a: a.start_time
            )

            # One transaction for the whole cycle: python's sqlite3 module
            # only auto-BEGINs ahead of INSERT/UPDATE/DELETE/REPLACE
            # statements, not ahead of SAVEPOINT -- without this explicit
            # BEGIN, each per-atom `RELEASE SAVEPOINT` below would itself be
            # the outer transaction and auto-commit to disk, defeating the
            # point of batching (verified empirically: a bare
            # SAVEPOINT/INSERT/RELEASE with no enclosing BEGIN is visible to
            # another connection immediately, before `conn.commit()` runs).
            #
            # IMMEDIATE, and before the first read below: a deferred BEGIN
            # reads a WAL snapshot, and if anything else commits before this
            # cycle's first write, that write fails at once with
            # SQLITE_BUSY_SNAPSHOT, ignoring `busy_timeout`, and so does every
            # later atom on the same stale snapshot. IMMEDIATE waits instead.
            try:
                sidecar_conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or self._lock_skips + 1 >= _LOCK_SKIP_LIMIT:
                    raise
                self._lock_skips += 1
                logger.warning(
                    "encounters: sidecar DB busy, skipping this reconcile cycle (%d in a row)",
                    self._lock_skips,
                )
                return ReconcileStats(rows=len(rows), new=0, updated=0, sealed=0)
            self._lock_skips = 0

            open_encounters = store.load_open(sidecar_conn, now)
            by_id = {e.encounter_id: e for e in open_encounters}
            new_count = 0
            updated_count = 0
            skipped_count = 0
            error_count = 0

            for atom in atoms:
                sidecar_conn.execute("SAVEPOINT atom")
                try:
                    existing = sidecar_conn.execute(
                        "SELECT encounter_id FROM encounter_members WHERE atom_id = ?",
                        (atom.atom_id,),
                    ).fetchone()
                    old_encounter_id = (
                        str(existing["encounter_id"]) if existing is not None else None
                    )

                    if (
                        existing is not None
                        and store.member_unchanged(sidecar_conn, atom)
                        and store.founder_singleton(sidecar_conn, atom.atom_id) is None
                    ):
                        skipped_count += 1
                        sidecar_conn.execute("RELEASE SAVEPOINT atom")
                        continue

                    pinned_to, split_from = self._pin_split(sidecar_conn, atom.atom_id)
                    founder = store.founder_singleton(sidecar_conn, atom.atom_id)
                    exclude = split_from | ({founder} if founder is not None else frozenset())
                    decision = decide(
                        atom,
                        list(by_id.values()),
                        self.adjacency,
                        self._cfg,
                        now=now,
                        pinned_to=pinned_to,
                        split_from=exclude,
                    )
                    try:
                        direction = load_direction(frigate_conn, atom.event_ids)
                    except Exception:  # noqa: BLE001 -- direction is best-effort
                        direction = None
                    encounter_id = store.upsert_atom(
                        sidecar_conn,
                        atom,
                        decision,
                        now,
                        commit=False,
                        direction=direction,
                        stamper=self._stamper,
                    )
                    self._classify_visit(
                        sidecar_conn, encounter_id, frigate_conn=frigate_conn, commit=False
                    )

                    # Keep the in-memory `by_id` view consistent with what the
                    # store just did, including a re-home: refresh the
                    # destination, and refresh (or drop, if it was deleted for
                    # having zero members left) the donor.
                    if old_encounter_id is not None and old_encounter_id != encounter_id:
                        donor = store.load_one(sidecar_conn, old_encounter_id, now)
                        if donor is not None:
                            by_id[old_encounter_id] = donor
                        else:
                            by_id.pop(old_encounter_id, None)

                    if encounter_id in by_id and old_encounter_id != encounter_id:
                        refreshed = store.load_one(sidecar_conn, encounter_id, now)
                        if refreshed is not None:
                            by_id[encounter_id] = refreshed
                    elif encounter_id in by_id:
                        apply(by_id[encounter_id], atom, now)
                    else:
                        refreshed = store.load_one(sidecar_conn, encounter_id, now)
                        if refreshed is not None:
                            by_id[encounter_id] = refreshed
                    if existing is None:
                        new_count += 1
                    else:
                        updated_count += 1
                except Exception:
                    logger.exception(
                        "encounters: reconcile failed for atom %s -- rolling back its "
                        "partial writes and continuing the cycle",
                        atom.atom_id,
                    )
                    sidecar_conn.execute("ROLLBACK TO SAVEPOINT atom")
                    sidecar_conn.execute("RELEASE SAVEPOINT atom")
                    error_count += 1
                else:
                    sidecar_conn.execute("RELEASE SAVEPOINT atom")

            removed_count = 0
            if not frigate_read_failed:
                seen_ids = {row["id"] for row in rows}
                # Only a CLOSED member past the grace window is eligible --
                # see `_VANISH_GRACE_S` docstring for why an open (NULL
                # end_time) member is never removed here.
                stale_rows = sidecar_conn.execute(
                    "SELECT atom_id FROM encounter_members WHERE start_time >= ? "
                    "AND end_time IS NOT NULL AND end_time < ?",
                    (since, now - _VANISH_GRACE_S),
                ).fetchall()
                for stale in stale_rows:
                    atom_id = stale["atom_id"]
                    if atom_id in seen_ids:
                        continue
                    donor_id = store.remove_member(
                        sidecar_conn, atom_id, now, stamper=self._stamper
                    )
                    if donor_id is not None:
                        by_id.pop(donor_id, None)
                    removed_count += 1

            sidecar_conn.commit()

            sealed = store.seal_stale(sidecar_conn, now, self._cfg)
            if atoms:
                store.set_watermark(sidecar_conn, max(a.start_time for a in atoms))

            self._maybe_learn_transitions(sidecar_conn, now)

            if now - (self._last_prune_at or 0.0) >= 3600.0:
                retention_days = self.settings.encounters.retention_days
                pruned = store.prune(sidecar_conn, now, retention_days)
                self._last_prune_at = now
                if pruned["encounters"] or pruned["members"] or pruned["decisions"]:
                    logger.info("encounters: pruned %s", pruned)

            stats = ReconcileStats(
                rows=len(rows),
                new=new_count,
                updated=updated_count,
                sealed=sealed,
                skipped=skipped_count,
                errors=error_count,
                removed=removed_count,
            )
            self._last_reconcile = stats
            self._last_reconcile_at = now
            self._last_error = None
            return stats
        except Exception as exc:
            self._last_error = str(exc)
            raise
        finally:
            frigate_conn.close()
            sidecar_conn.close()

    def evaluate_geometry(self) -> int:
        """Shadow-mode geometry step (`encounters/geometry_eval.py`): judge a
        batch of ended memberships against the site model and record the
        verdicts. Sync; run via `asyncio.to_thread` right after `reconcile`.
        Record-only and never raises -- a failure here must not touch linking."""
        if self.settings.encounters.geometry != "shadow":
            return 0
        try:
            conn = self._conn()
            try:
                return geometry_eval.evaluate_pending(
                    conn, self.settings, self._now(), failed=self._geometry_failed,
                )
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            logger.exception("encounters: geometry evaluation cycle failed")
            return 0

    def _maybe_learn_transitions(self, conn: sqlite3.Connection, now: float) -> None:
        """Camera topology (M2): run the learning scan at most every
        `transition_learn_interval_s`, throttled via `encounter_state`
        (`transitions_learned_at`) so a restart doesn't relearn immediately.
        Never raises into `reconcile` -- a learning failure must never block
        the linking cycle it rides along with."""
        enc = self.settings.encounters
        if not enc.transitions_enabled:
            return
        try:
            last = store.get_state_float(conn, "transitions_learned_at")
            if last is not None and now - last < enc.transition_learn_interval_s:
                return
            cfg = transition_config_from_settings(self.settings)
            start = time.monotonic()
            rows = learn(
                conn,
                adjacency=self.adjacency,
                cfg=cfg,
                window_s=enc.transition_learn_window_days * 86400.0,
                now=now,
            )
            elapsed_ms = (time.monotonic() - start) * 1000.0
            store.set_state_float(conn, "transitions_learned_at", now)
            logger.info(
                "encounters: transitions learned %d row(s) in %.1fms", rows, elapsed_ms
            )
        except Exception:  # noqa: BLE001 -- learning must never break reconcile
            logger.exception("encounters: transition learning failed")

    def status(self) -> dict[str, object]:
        """Status summary for `/healthz`."""
        state = "error" if self._last_error is not None else "ok"
        out: dict[str, object] = {"state": state}
        if self._last_reconcile is not None:
            out["last_reconcile"] = {
                "rows": self._last_reconcile.rows,
                "new": self._last_reconcile.new,
                "updated": self._last_reconcile.updated,
                "sealed": self._last_reconcile.sealed,
                "skipped": self._last_reconcile.skipped,
                "errors": self._last_reconcile.errors,
                "removed": self._last_reconcile.removed,
                "age_s": round(self._now() - (self._last_reconcile_at or self._now()), 1),
            }
        if self._last_error is not None:
            out["error"] = self._last_error
        return out
