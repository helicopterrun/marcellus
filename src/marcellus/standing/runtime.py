"""Wiring for standing-thing tracking: the I/O around `rules.reduce`.

`StandingTracker` owns the `State`, feeds it `frigate/events` frames (from the
MQTT subscriber), polls Frigate's open events, ticks the clock and writes the
resulting item changes to SQLite on a worker thread. `run()` is the background
loop, following the `push/live_objects.py` pattern: one try/except per step,
never raises out, cancelled and awaited at shutdown.

Nothing here runs unless `site_model.enabled`, `site_model.standing.enabled`
and a pack path are all set (`create` returns None otherwise): nothing is
subscribed, polled, created or written. `standing.serve` is parsed but not
used yet; no route exists in this change.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable
from typing import Any

import httpx

from marcellus import db, frigate_tls
from marcellus.config import Settings
from marcellus.push import live_objects, site_pack
from marcellus.standing import store
from marcellus.standing.rules import (
    VEHICLE_LABELS,
    Box,
    Effect,
    Env,
    FeedHealth,
    FrigateUpdate,
    Item,
    Location,
    OpenSnapshot,
    PlaceSnap,
    SnapshotEvent,
    State,
    Tick,
    Transition,
    Upsert,
    reduce,
)

logger = logging.getLogger(__name__)

#: Seconds between clock ticks (and flushes) of the background loop.
TICK_S = 5.0
#: Every Frigate request races this deadline.
HTTP_DEADLINE_S = 10.0
#: Database writes race this; a timed-out write is retried next tick.
DB_DEADLINE_S = 15.0
#: Open events asked of Frigate per poll (a safety cap, far above a busy minute).
POLL_LIMIT = 500
#: Re-ask Frigate for camera detect sizes no sooner than this.
SIZES_RETRY_S = 60.0
#: A distinct error is logged (with a traceback) once per this many seconds.
LOG_ONCE_S = 60.0
#: Loading stored items is retried after this long, doubling to `START_BACKOFF_MAX_S`.
START_BACKOFF_S = 5.0
START_BACKOFF_MAX_S = 60.0
#: `gone` rows are pruned once a day.
PRUNE_EVERY_S = 86400.0


def normalise_pixel_box(raw: Any, size: tuple[int, int] | None) -> Box | None:
    """A `frigate/events` box: pixels `[x_min, y_min, x_max, y_max]`, divided
    by the camera's detect size. None when malformed or the size is unknown."""
    if size is None or not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in raw)
    except (TypeError, ValueError):
        return None
    w, h = size
    return _checked_box(x0 / w, y0 / h, x1 / w, y1 / h)


def normalise_api_box(raw: Any) -> Box | None:
    """A `/api/events` `data.box`: already fractions, `[x, y, width, height]`."""
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        x, y, w, h = (float(v) for v in raw)
    except (TypeError, ValueError):
        return None
    return _checked_box(x, y, x + w, y + h)


def _checked_box(x0: float, y0: float, x1: float, y1: float) -> Box | None:
    if not (x1 > x0 and y1 > y0):
        return None
    if min(x0, y0) < -0.05 or max(x1, y1) > 1.05:
        return None  # not a fraction of the frame: wrong units, not a box
    return Box(x0, y0, x1, y1)


def make_locator(
    locate_pack: Callable[[], site_pack.Pack | None] = site_pack.load,
) -> Callable[[str, float, float], Location | None]:
    """Place a box foot on the site, then snap it to a named parking place
    when one is in reach. The radius comes from range, as in the live feed."""

    def locate(camera: str, x_norm: float, y_norm: float) -> Location | None:
        pack = locate_pack()
        if pack is None or camera not in pack.cameras:
            return None
        placed = site_pack.place(camera, x_norm, y_norm)
        if (
            placed is None or not placed.ok or placed.x_ft is None or placed.y_ft is None
            or placed.range_ft is None
        ):
            return None
        radius = live_objects.RADIUS_BASE_FT + live_objects.RADIUS_RANGE_FRAC * placed.range_ft
        spot = pack.nearest_place(placed.x_ft, placed.y_ft, "parking")
        if spot is not None:
            return Location(
                spot.x_ft, spot.y_ft, spot.z_ft, radius, spot.id,
                spot.heading_deg, spot.length_ft, spot.width_ft,
            )
        return Location(placed.x_ft, placed.y_ft, placed.z_ft or 0.0, radius)

    return locate


def make_snapper(
    load_pack: Callable[[], site_pack.Pack | None] = site_pack.load,
) -> Callable[[float, float], Location | None]:
    """Match an item's recorded site point to a parking place by footprint."""

    def snap(x_ft: float, y_ft: float) -> Location | None:
        pack = load_pack()
        spot = pack.nearest_place(x_ft, y_ft, "parking") if pack is not None else None
        if spot is None:
            return None
        return Location(
            spot.x_ft, spot.y_ft, spot.z_ft, 0.0, spot.id,
            spot.heading_deg, spot.length_ft, spot.width_ft,
        )

    return snap


class StandingTracker:
    def __init__(
        self,
        settings: Settings,
        *,
        db_path: str,
        clock: Callable[[], float] = time.time,
        locate: Callable[[str, float, float], Location | None] | None = None,
        snap: Callable[[float, float], Location | None] | None = None,
        mqtt_connected: Callable[[], bool] = lambda: False,
        frigate_online: Callable[[], bool] = lambda: True,
        new_id: Callable[[], str] | None = None,
    ) -> None:
        self.settings = settings
        self.params = settings.site_model.standing
        self.db_path = db_path
        self.clock = clock
        self.state = State()
        self.env = Env(
            params=self.params,
            locate=locate or make_locator(),
            new_id=new_id or self._mint_id,
            snap=snap or make_snapper(),
        )
        self._mqtt_connected = mqtt_connected
        self._frigate_online = frigate_online
        self._poll_ok = False
        self._sent_health: tuple[bool, bool] | None = None
        self._pending: dict[str, Item] = {}
        self.sizes: dict[str, tuple[int, int]] = {}
        self._sizes_tried = -1e18
        self._need_sizes = True
        self._next_poll = 0.0
        self._next_prune = 0.0
        self._client: httpx.AsyncClient | None = None
        self._last_logged: dict[str, float] = {}
        self.started = False
        self._start_next = 0.0
        self._start_backoff = START_BACKOFF_S

    # -- reducer plumbing --------------------------------------------------

    def _mint_id(self) -> str:
        while True:
            new = "s-" + secrets.token_hex(3)
            if new not in self.state.items:
                return new

    def _apply(self, event: Any) -> None:
        _, effects = reduce(self.state, event, self.env)
        self._handle(effects)

    def _handle(self, effects: list[Effect]) -> None:
        for fx in effects:
            if isinstance(fx, Upsert):
                self._pending[fx.item.id] = fx.item
            elif isinstance(fx, (Transition, PlaceSnap)):
                logger.info(fx.log_line())

    def _log_once(self, key: str, msg: str, *, exc: bool = True) -> None:
        now = self.clock()
        if now - self._last_logged.get(key, -1e18) < LOG_ONCE_S:
            return
        self._last_logged[key] = now
        logger.error(msg, exc_info=exc)

    # -- feeds ---------------------------------------------------------------

    def observe_frame(self, payload: dict[str, Any]) -> None:
        """One `frigate/events` message (called on the event loop, in order).
        Cheap and synchronous: parses, reduces, queues writes. Frames are
        dropped until the stored items have loaded: processing them earlier
        would mint duplicate items and miss re-attaching by event id."""
        if not self.started:
            return
        after = payload.get("after") or payload.get("before") or {}
        msg_type = payload.get("type")
        if not isinstance(after, dict) or msg_type not in ("new", "update", "end"):
            return
        label = str(after.get("label") or "")
        event_id, camera = after.get("id"), after.get("camera")
        if label not in VEHICLE_LABELS or not event_id or not camera:
            return
        size = self.sizes.get(str(camera))
        box = normalise_pixel_box(after.get("box"), size)
        if size is None and after.get("box") is not None:
            self._need_sizes = True
        self._apply(
            FrigateUpdate(
                t=self.clock(), event_id=str(event_id), camera=str(camera), label=label,
                stationary=bool(after.get("stationary")), box=box, ended=msg_type == "end",
            )
        )

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = frigate_tls.async_client(
                verify_tls=self.settings.frigate.verify_tls, timeout=HTTP_DEADLINE_S
            )
        return self._client

    async def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = f"{self.settings.frigate.base_url.rstrip('/')}{path}"

        async def go() -> Any:
            resp = await self._http().get(url, params=params)
            resp.raise_for_status()
            return resp.json()

        return await asyncio.wait_for(go(), HTTP_DEADLINE_S)

    async def refresh_sizes(self) -> None:
        """Camera detect sizes from Frigate's config (`cameras.<c>.detect`),
        once, and again only when a frame arrives for an unknown camera."""
        now = self.clock()
        if now - self._sizes_tried < SIZES_RETRY_S:
            return
        self._sizes_tried = now
        try:
            cfg = await self._get_json("/api/config")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            self._log_once("sizes", "standing: could not read camera detect sizes")
            return
        cams = cfg.get("cameras") if isinstance(cfg, dict) else None
        found: dict[str, tuple[int, int]] = {}
        for name, c in (cams or {}).items():
            d = c.get("detect") if isinstance(c, dict) else None
            try:
                w, h = int(d["width"]), int(d["height"])  # type: ignore[index]
            except (TypeError, KeyError, ValueError):
                continue
            if w > 0 and h > 0:
                found[str(name)] = (w, h)
        if found:
            self.sizes.update(found)
            self._need_sizes = False

    async def poll(self) -> None:
        """Ask Frigate for its open events and feed the snapshot in. A failed
        or timed-out poll only marks Frigate unreachable; the next tick tries
        again."""
        requested = self.clock()
        try:
            raw = await self._get_json(
                "/api/events", {"in_progress": 1, "limit": POLL_LIMIT}
            )
            if not isinstance(raw, list):
                raise ValueError("open events: not a list")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._poll_ok = False
            self._sync_health()
            self._log_once(f"poll:{type(exc).__name__}", "standing: poll of open events failed")
            return
        self._poll_ok = True
        self._sync_health()
        events: list[SnapshotEvent] = []
        for e in raw:
            if not isinstance(e, dict) or not e.get("id") or not e.get("camera"):
                continue
            data = e.get("data")
            start = e.get("start_time")
            events.append(
                SnapshotEvent(
                    event_id=str(e["id"]), camera=str(e["camera"]),
                    label=str(e.get("label") or ""),
                    box=normalise_api_box(data.get("box")) if isinstance(data, dict) else None,
                    start_time=float(start) if isinstance(start, (int, float)) else None,
                )
            )
        self._apply(
            OpenSnapshot(
                t=self.clock(), requested_at=requested, events=tuple(events),
                truncated=len(raw) >= POLL_LIMIT,
            )
        )

    def _sync_health(self) -> None:
        mqtt_up = bool(self._mqtt_connected())
        frigate_up = bool(self._poll_ok and self._frigate_online())
        now = (mqtt_up, frigate_up)
        if self._sent_health == now:
            return
        was_healthy = self._sent_health == (True, True)
        self._sent_health = now
        self._apply(FeedHealth(self.clock(), mqtt_up=mqtt_up, frigate_up=frigate_up))
        if all(now) and not was_healthy:
            self._next_poll = 0.0  # catch up straight away after a gap

    # -- persistence -------------------------------------------------------------

    async def start(self) -> None:
        """Load non-gone items so a restart picks them up again."""
        items = await asyncio.wait_for(
            db.with_sidecar(self.db_path, store.load_live), DB_DEADLINE_S
        )
        for item in items:
            self.state.items[item.id] = item
        self.started = True
        if items:
            logger.info("standing: loaded %d item(s) from the database", len(items))

    async def flush(self) -> None:
        if not self._pending:
            return
        batch = dict(self._pending)

        def write(conn: Any) -> int:
            try:
                return store.upsert_many(conn, batch.values())
            except Exception:
                db.rollback_quietly(conn)
                raise

        try:
            await asyncio.wait_for(db.with_sidecar(self.db_path, write), DB_DEADLINE_S)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if db.is_lock_error(exc):
                self._log_once("lock", "standing: database busy, will retry", exc=False)
            else:
                self._log_once(f"flush:{type(exc).__name__}", "standing: writing items failed")
            return
        for iid, item in batch.items():
            if self._pending.get(iid) is item:
                del self._pending[iid]

    async def prune(self) -> None:
        now = self.clock()
        if now < self._next_prune:
            return
        self._next_prune = now + PRUNE_EVERY_S
        try:
            n = await asyncio.wait_for(
                db.with_sidecar(self.db_path, lambda c: store.prune_gone(c, now)), DB_DEADLINE_S
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            self._next_prune = now + 3600.0
            self._log_once("prune", "standing: prune failed")
            return
        if n:
            logger.info("standing: pruned %d gone item(s) older than 30 days", n)

    # -- the loop ----------------------------------------------------------------

    async def _ensure_started(self) -> bool:
        """Load stored items, retrying with backoff; nothing else runs (and
        frames are dropped) until it has succeeded."""
        if self.started:
            return True
        now = self.clock()
        if now < self._start_next:
            return False
        try:
            await self.start()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._start_next = now + self._start_backoff
            self._start_backoff = min(self._start_backoff * 2, START_BACKOFF_MAX_S)
            if db.is_lock_error(exc):
                self._log_once("start", "standing: database busy at start, retrying", exc=False)
            else:
                self._log_once("start", "standing: could not load items, retrying")
            return False
        self._start_backoff = START_BACKOFF_S
        return True

    async def step(self) -> None:
        """One pass: health, (maybe) poll, clock tick, flush, prune. Each part
        is guarded on its own so one failure never skips the rest."""
        if not await self._ensure_started():
            return
        for name, part in (
            ("health", self._step_health), ("poll", self._step_poll),
            ("tick", self._step_tick), ("flush", self.flush), ("prune", self.prune),
        ):
            try:
                await part()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — a bad part must not end the loop
                self._log_once(f"step:{name}", f"standing: {name} step failed")

    async def _step_health(self) -> None:
        self._sync_health()

    async def _step_poll(self) -> None:
        if self._need_sizes:
            await self.refresh_sizes()
        now = self.clock()
        if now >= self._next_poll:
            self._next_poll = now + self.params.poll_s
            await self.poll()

    async def _step_tick(self) -> None:
        self._apply(Tick(self.clock()))

    async def run_loop(self) -> None:
        await run(self)

    async def aclose(self) -> None:
        try:
            await asyncio.wait_for(self.flush(), 5.0)
        except (Exception, asyncio.CancelledError):  # noqa: BLE001
            logger.warning("standing: final write did not finish")
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()


def create(settings: Settings, subscriber: Any) -> StandingTracker | None:
    """The tracker, or None unless standing tracking is switched on."""
    sm = settings.site_model
    if not (sm.enabled and sm.pack_path and sm.standing.enabled):
        return None
    return StandingTracker(
        settings,
        db_path=str(settings.sidecar.db_path),
        mqtt_connected=lambda: bool(subscriber.connected),
        frigate_online=lambda: bool(subscriber.frigate_online),
    )


async def run(tracker: StandingTracker) -> None:
    """Background loop (cf. `live_objects.run`): step every `TICK_S` (the
    first steps load stored items, retrying until they have). Never raises
    except on cancellation."""
    while True:
        try:
            await tracker.step()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            tracker._log_once("loop", "standing: step failed")
        await asyncio.sleep(TICK_S)
