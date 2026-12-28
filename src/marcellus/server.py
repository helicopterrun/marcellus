"""FastAPI app factory and uvicorn entry."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any, TypeVar

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from marcellus import __version__, db, fmt, frigate_api
from marcellus.auth import FrigateAuthMiddleware
from marcellus.compression import MediaSafeGZipMiddleware
from marcellus.config import Settings, load_settings
from marcellus.db import FrigateDBMissingError
from marcellus.errors import error_detail
from marcellus.faces.handles import handle_for
from marcellus.frigate_api import FrigateClient
from marcellus.guide import load_guide
from marcellus.loop_lag import LoopLagMonitor
from marcellus.push import delivery, delivery_wire
from marcellus.push import store as push_store
from marcellus.push.engine import PushEngine
from marcellus.push.log_context import PushContextFilter
from marcellus.push.mqtt import MqttReviewSubscriber, compute_backoff
from marcellus.push.transport import AutoTransport, LogTransport, PushTransport, RelayTransport
from marcellus.push.unifi_protect import ProtectRingSubscriber
from marcellus.routes import analysis as analysis_routes
from marcellus.routes import change as change_routes
from marcellus.routes import debug as debug_routes
from marcellus.routes import encounters as encounters_routes
from marcellus.routes import enrich as enrich_routes
from marcellus.routes import face_captures as face_capture_routes
from marcellus.routes import fps_budget as fps_budget_routes
from marcellus.routes import guide as guide_routes
from marcellus.routes import health as health_routes
from marcellus.routes import inbox as inbox_routes
from marcellus.routes import login_page as login_page_routes
from marcellus.routes import map_page as map_page_routes
from marcellus.routes import masks_page as masks_page_routes
from marcellus.routes import motion as motion_routes
from marcellus.routes import observations as observations_routes
from marcellus.routes import people as people_routes
from marcellus.routes import placement as placement_routes
from marcellus.routes import protect as protect_routes
from marcellus.routes import proxy as proxy_routes
from marcellus.routes import push as push_routes
from marcellus.routes import push_floorplan as push_floorplan_routes
from marcellus.routes import push_map as push_map_routes
from marcellus.routes import push_settings as push_settings_routes
from marcellus.routes import replay as replay_routes
from marcellus.routes import review_v1 as review_v1_routes
from marcellus.routes import score_histogram as score_histogram_routes
from marcellus.routes import scrub as scrub_routes
from marcellus.routes import search as search_routes
from marcellus.routes import settings_page as settings_page_routes
from marcellus.routes import site_model as site_model_routes
from marcellus.routes import site_objects as site_objects_routes
from marcellus.routes import sound as sound_routes
from marcellus.routes import sources as sources_routes
from marcellus.routes import status as status_routes
from marcellus.routes import timeline as timeline_routes
from marcellus.routes import topology as topology_routes
from marcellus.routes import toybox as toybox_routes
from marcellus.routes import triage as triage_routes
from marcellus.routes import tuning as tuning_routes
from marcellus.routes import tuning_page as tuning_page_routes
from marcellus.routes import wildlife as wildlife_routes
from marcellus.routes import zone_hits as zone_hits_routes
from marcellus.scrub.lock import ScrubCacheLock, ScrubLockHeld

_PACKAGE_ROOT = Path(__file__).parent
_TEMPLATES_DIR = _PACKAGE_ROOT / "templates"
_STATIC_DIR = _PACKAGE_ROOT / "static"


class _CachedStaticFiles(StaticFiles):
    """StaticFiles with immutable caching.

    Safe because every asset reference carries `?v={{ asset_v }}` — a deploy
    changes the URL, so the browser never has to revalidate the old one.
    """

    def file_response(self, *args: object, **kwargs: object) -> Response:
        response = super().file_response(*args, **kwargs)  # type: ignore[arg-type]
        # ES modules under js/mapedit/ import each other by bare relative path
        # (no ?v= stamp possible on `import` specifiers), so they revalidate
        # via ETag instead of caching immutably.
        scope = args[2] if len(args) > 2 else kwargs.get("scope")
        path = scope.get("path", "") if isinstance(scope, dict) else ""
        if "/js/mapedit/" in path:
            response.headers["Cache-Control"] = "no-cache"
        else:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


T = TypeVar("T")

logger = logging.getLogger(__name__)

# Rate-limit for the low-disk-space skip warning below -- a full disk would
# otherwise repeat the same log every tick (as often as every 20s) forever.
_LOW_SPACE_WARN_INTERVAL_S = 900.0


_last_disk_check_warn = 0.0


def _below_free_space_floor(cache_dir: Path, min_free_bytes: int) -> bool:
    """True if the cache filesystem has less than `min_free_bytes` free.

    `shutil.disk_usage` fails if `cache_dir` doesn't exist yet (e.g. very
    first boot before the generator has created it) -- treat that as "can't
    tell, don't block generation on it", matching `_cache_on_separate_filesystem`.
    An OSError past that point (e.g. the filesystem underneath got yanked)
    gets a rate-limited warning, since silently returning False here means
    the free-space floor is quietly not being enforced.
    """
    global _last_disk_check_warn
    if min_free_bytes <= 0:
        return False
    try:
        return shutil.disk_usage(cache_dir).free < min_free_bytes
    except OSError:
        now_mono = time.monotonic()
        if now_mono - _last_disk_check_warn >= _LOW_SPACE_WARN_INTERVAL_S:
            _last_disk_check_warn = now_mono
            logger.warning(
                "scrub: could not stat cache filesystem (%s) -- the free-space "
                "floor is not being enforced this tick",
                cache_dir,
            )
        return False


async def run_in_worker_loop(coro: Coroutine[Any, Any, T]) -> T:
    """Run `coro` to completion on a private event loop in a worker thread.

    The scrub generation cycle does a lot of synchronous sqlite/filesystem/CPU
    work between its awaits (measured on prod: 5-13 s of loop-blocking CPU in
    the Pass 3 retire step). Awaited on uvicorn's loop it starves every
    request for that long; on its own loop, only the cycle stalls. The
    coroutine must not touch objects bound to the main loop -- `generate_cycle`
    builds its own semaphore, sqlite connection and subprocesses, and shares
    only the plain-data `SourceProfile`, which only the (sequential) cycles use.

    Cancelling the awaiting task cancels the inner task on its own loop and
    waits for the thread to unwind, so shutdown stays prompt and no ffmpeg
    child is orphaned.
    """
    loop = asyncio.new_event_loop()
    task = loop.create_task(coro)

    def _run() -> T:
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(task)
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                asyncio.set_event_loop(None)
                loop.close()

    fut = asyncio.ensure_future(asyncio.to_thread(_run))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        if not fut.done():
            # We were cancelled from outside: stop the inner task on its own
            # loop, then wait for the thread to unwind before propagating.
            with contextlib.suppress(RuntimeError):  # loop already closed
                loop.call_soon_threadsafe(task.cancel)
            with contextlib.suppress(BaseException):
                await fut
        raise


async def _scrub_generation_loop(app: FastAPI) -> None:
    """Continuous trailing edge (docs spec §5.4 option (a)) -- NEVER hourly, per
    the spec's own blocking correction: an hourly cron reproduces the
    top-of-hour hole this cache exists to remove.

    The tick is `live_edge_interval_s`, and it is a *deadline*, not a sleep: the
    trailing-window pass runs at the top of every tick and backfill gets the time
    left over. It used to be the other way round -- a full cycle, then a fixed
    sleep -- so backfill's budget landed on top of a live-edge pass that had
    grown to ~65s and pushed the effective cadence to ~100s. Cadence is the floor
    on how stale the newest cell can be, so that came straight off the freshness
    the client is promised. Nothing here bounds *throughput*; the same segments
    are decoded either way, in smaller instalments.

    A tick that overruns is not slept off -- backfill is simply cut, and if the
    live pass alone overran, the next tick starts immediately. That is the
    correct priority: history can wait, the edge cannot.

    Retention pruning rides along on its own slower cadence: it used to be
    reachable only from the CLI, so an unattended deployment kept every sheet
    it ever generated.
    """
    from marcellus.scrub.generator import SourceProfile

    settings: Settings = app.state.settings
    # `generate_interval_s` remains the ceiling, so a deployment that has
    # deliberately slowed generation down keeps that setting meaningful.
    tick = min(settings.scrub.generate_interval_s, settings.scrub.live_edge_interval_s)
    next_prune = time.time() + settings.scrub.prune_interval_s
    # The live tap's readers (#219) live as long as this loop does.
    live_tap = None
    if settings.scrub.live_tap:
        from marcellus.scrub.generator import _work_root
        from marcellus.scrub.live_tap import LiveTap

        live_tap = LiveTap(settings.scrub, _work_root(settings.scrub.cache_dir))
        app.state.scrub_live_tap = live_tap
    # Measured GOP and aspect per camera, kept for the process lifetime.
    profile = SourceProfile(live_tap=live_tap)
    try:
        await _scrub_generation_ticks(app, settings, tick, next_prune, profile)
    finally:
        if live_tap is not None:
            app.state.scrub_live_tap = None
            await asyncio.to_thread(live_tap.close)


async def _scrub_generation_ticks(
    app: FastAPI, settings: Settings, tick: float, next_prune: float, profile: Any
) -> None:
    """The body of `_scrub_generation_loop`, one tick per iteration."""
    from marcellus.scrub.generator import generate_cycle, prune

    last_low_space_warn = 0.0
    app.state.scrub_low_disk = False
    while True:
        deadline = time.monotonic() + tick
        if _below_free_space_floor(settings.scrub.cache_dir, settings.scrub.min_free_bytes):
            app.state.scrub_low_disk = True
            # Below the floor: skip generation for this tick (it's what would
            # be filling the disk further) but do NOT touch scrub_last_cycle --
            # the status dashboard's staleness check (below) is what's supposed
            # to surface this condition, and updating it here would mask it.
            # Pruning still runs on its own cadence below regardless, since
            # that's what frees space back up.
            now_mono = time.monotonic()
            if now_mono - last_low_space_warn >= _LOW_SPACE_WARN_INTERVAL_S:
                last_low_space_warn = now_mono
                logger.warning(
                    "scrub: cache filesystem below free-space floor (%d bytes) -- "
                    "skipping generation this tick, pruning still runs",
                    settings.scrub.min_free_bytes,
                )
        else:
            app.state.scrub_low_disk = False
            try:
                await run_in_worker_loop(
                    generate_cycle(
                        settings, now=time.time(), profile=profile, backfill_deadline=deadline
                    )
                )
            except Exception:
                logger.exception("scrub: generation cycle failed")
            else:
                # Consumed by the status dashboard: "when did a cycle last finish".
                app.state.scrub_last_cycle = time.time()
        if time.time() >= next_prune:
            next_prune = time.time() + settings.scrub.prune_interval_s
            try:
                result = await asyncio.to_thread(prune, settings)
                if any(v for k, v in result.items() if k.endswith("_deleted")):
                    logger.info("scrub: retention prune %s", result)
            except Exception:
                logger.exception("scrub: retention prune failed")
        # Zero when the tick overran, which keeps the edge pass running
        # back-to-back on a cache that is still catching up.
        await asyncio.sleep(max(0.0, deadline - time.monotonic()))


def _cache_on_separate_filesystem(cache_dir: Path, recordings_path: Path) -> bool:
    """§8.3 hard requirement: refuse to enable scrub if its cache would land
    on the same filesystem as Frigate's recordings (which may be nearly
    full)."""
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        return os.stat(cache_dir).st_dev != os.stat(recordings_path).st_dev
    except OSError:
        # Can't tell (e.g. recordings_path doesn't exist in this environment,
        # such as under test) -- don't block startup on an inconclusive check.
        # `_check_scrub_inputs` has already said so loudly.
        return True


def _check_scrub_inputs(settings: Settings) -> None:
    """Log the misconfigurations that otherwise make the generator a silent no-op.

    Both of these produced zero output and zero log lines before: a
    `recordings_path` that doesn't resolve (the recordings volume simply isn't
    mounted where the sidecar looks) and a missing ffmpeg.
    """
    recordings = settings.frigate.recordings_path
    if not recordings.exists():
        logger.error(
            "scrub is enabled but frigate.recordings_path (%s) does not exist -- the "
            "generator will find no segments to sample. Check the recordings mount "
            "(docs/scrub-cache-and-proxy-spec.md §8.2).",
            recordings,
        )
    for binary in ("ffmpeg", "ffprobe"):
        if shutil.which(binary) is None:
            logger.error(
                "scrub is enabled but %s is not on PATH -- no frames can be extracted", binary
            )


def _build_push_transport(settings: Settings) -> PushTransport:
    """"auto" (default) uses the relay once it can authenticate, else logs
    only; "mock" never leaves the box; "relay" posts to `push.relay_base_url`
    (spec §4)."""
    mode = settings.push.transport
    if mode == "mock":
        return LogTransport()
    if mode == "relay" and not settings.push.relay_key:
        # A valid configuration now: the app brings a per-install relay
        # credential in its registration. Devices with neither a
        # credential nor this key are skipped (never sent unauthenticated).
        logger.warning(
            "push: transport is 'relay' and no relay_key configured; pushes "
            "are authenticated only for devices whose app supplied a relay "
            "credential"
        )
    relay = RelayTransport(
        settings.push.relay_base_url,
        timeout=settings.push.relay_timeout_s,
        relay_key=settings.push.relay_key,
        retry_attempts=settings.push.relay_retry_attempts,
        breaker_failures=settings.push.relay_breaker_failures,
        breaker_open_s=settings.push.relay_breaker_open_s,
    )
    if mode == "relay":
        return relay
    logger.info(
        "push: transport is 'auto' -- using the relay %s",
        "(relay_key configured)" if settings.push.relay_key
        else "for devices that supply a relay credential; others are logged only",
    )
    return AutoTransport(relay, LogTransport(), relay_key=settings.push.relay_key)


async def _push_subscriber_loop(app: FastAPI) -> None:
    """Keep the MQTT subscriber alive for the life of the process.

    `run_forever` already retries broker-connect failures internally: this
    outer retry exists for the class of bug it can't protect against -- an
    unhandled exception escaping `run_forever` itself (2026-08-11: one such
    bug took the whole subscriber down and it silently stayed down for 41
    hours, since this task previously just logged and returned).
    """
    subscriber: MqttReviewSubscriber = app.state.push_subscriber
    attempt = 0
    while True:
        try:
            await subscriber.run_forever()
            return  # run_forever only returns after subscriber.stop()
        except Exception:
            delay = compute_backoff(attempt, base=5.0, cap=300.0)
            attempt += 1
            logger.exception("push: mqtt subscriber loop crashed, restarting in %.0fs", delay)
            await asyncio.sleep(delay)


async def _protect_ring_loop(app: FastAPI) -> None:
    """Keep the UniFi Protect websocket subscriber alive, same outer-retry
    shape as `_push_subscriber_loop` -- `run_forever` already retries
    connect failures internally; this is only for an exception escaping it
    entirely."""
    subscriber: ProtectRingSubscriber = app.state.protect_subscriber
    attempt = 0
    while True:
        try:
            await subscriber.run_forever()
            return
        except Exception:
            delay = compute_backoff(attempt, base=5.0, cap=300.0)
            attempt += 1
            logger.exception(
                "unifi_protect: websocket subscriber loop crashed, restarting in %.0fs", delay
            )
            await asyncio.sleep(delay)


def _make_on_ring(app: FastAPI) -> Callable[[Any], Awaitable[None]]:
    from marcellus import db
    from marcellus.push import doorbell
    from marcellus.push.unifi_protect import RingEvent

    settings: Settings = app.state.settings

    async def _on_ring(ring: RingEvent) -> None:
        transport = app.state.push_transport

        # `doorbell.handle_ring` is itself a coroutine (it awaits the
        # transport), so -- unlike `db.with_sidecar`'s sync-callback-in-a-
        # -thread shape -- the connection is opened directly here and
        # committed/closed around the whole call.
        subscriber: ProtectRingSubscriber | None = getattr(app.state, "protect_subscriber", None)
        has_lcd = False
        animations: list[dict[str, str]] = []
        if subscriber is not None:
            cam_status = subscriber.cameras.get(ring.protect_camera_id)
            has_lcd = bool(cam_status and cam_status.has_lcd)
            animations = subscriber.animations

        # MQTT announcement first: it must not wait on the push's snapshot
        # prewarm (up to 5s), and a failure here must not block the push.
        try:
            msg = doorbell.ring_mqtt_message(
                protect_camera_id=ring.protect_camera_id,
                protect_event_id=ring.protect_event_id,
                cameras=settings.unifi_protect.cameras,
                topic_prefix=settings.unifi_protect.ring_mqtt_topic,
                ring_dedup_seconds=settings.unifi_protect.ring_dedup_seconds,
            )
            if msg is not None:
                push_sub = getattr(app.state, "push_subscriber", None)
                published = push_sub is not None and push_sub.publish(*msg)
                logger.info("unifi_protect: ring mqtt topic=%s published=%s", msg[0], published)
        except Exception:  # noqa: BLE001 -- never let the announcement block the push
            logger.exception("unifi_protect: ring mqtt announcement failed")

        conn = db.open_sidecar(str(settings.sidecar.db_path))
        try:
            outcome = await doorbell.handle_ring(
                protect_camera_id=ring.protect_camera_id,
                protect_event_id=ring.protect_event_id,
                cameras=settings.unifi_protect.cameras,
                conn=conn,
                transport=transport,
                frigate_base_url=settings.frigate.base_url,
                external_base_url=settings.push.external_base_url,
                situation_handle_ttl_s=settings.push.situation_handle_ttl_s,
                ring_dedup_seconds=settings.unifi_protect.ring_dedup_seconds,
                has_lcd=has_lcd,
                lcd_presets=settings.unifi_protect.lcd_presets,
                animations=animations,
                custom_reply_max_chars=settings.unifi_protect.custom_reply_max_chars,
                custom_reply_duration_s=settings.unifi_protect.custom_reply_duration_s,
                ring_snapshot=settings.unifi_protect.ring_snapshot,
                protect_snapshot_fetcher=(subscriber.fetch_snapshot if subscriber else None),
                http_client=frigate_api.get_async_client(app),
                frigate_verify_tls=settings.frigate.verify_tls,
            )
            conn.commit()
        finally:
            conn.close()
        logger.info("unifi_protect: ring camera=%s sent=%d", outcome.frigate_camera, outcome.sent)

    return _on_ring


async def _activity_sweep_loop(app: FastAPI) -> None:
    """End Live Activities whose situation has gone quiet.

    Resolution is the one transition nothing announces -- no message arrives
    to say "the object stopped being reported" -- so it needs a sweep. This
    only ever *ends* activities; it never refreshes one, so the rule that
    stage transitions are the only thing minting an LA push still holds.
    """
    engine: PushEngine = app.state.push_engine
    interval = app.state.settings.push.activity_sweep_interval_s
    while True:
        await asyncio.sleep(interval)
        try:
            await engine.sweep_activities()
        except asyncio.CancelledError:
            raise
        except Exception:
            # Runs again next interval; a busy lock is one line, not a traceback.
            db.log_db_failure(logger, "push: activity sweep failed")


_PROXY_WATCHDOG_INTERVAL_S = 10.0


async def _proxy_watchdog_loop(app: FastAPI) -> None:
    """Keep the media proxy's stream pool from wedging for good.

    Two jobs on a fixed cadence: close any upstream response that has been
    open past its maximum life (`proxy.reap_stale_upstreams`, a leak), and run
    the stalled-pool checks that recycle a stream client (`check_stream_pool`,
    `check_vod_stream_pool`) -- which used to run only inside `/healthz`, and
    nothing on the NVR polls that (2026-10-17: 64/64 connections wedged for
    40 minutes).
    """
    from marcellus.routes import proxy as proxy_routes
    from marcellus.routes.health import check_stream_pool, check_vod_stream_pool

    while True:
        await asyncio.sleep(_PROXY_WATCHDOG_INTERVAL_S)
        try:
            await proxy_routes.reap_stale_upstreams(app)
            now = time.time()
            check_stream_pool(app, now)
            check_vod_stream_pool(app, now)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("proxy watchdog: cycle failed")


async def _face_enrich_loop(app: FastAPI) -> None:
    """Drive faces/enrich.py's run_cycle on a fixed cadence.

    The cycle itself is sync (onnx inference, HTTP fetches, SQLite) and runs
    via asyncio.to_thread, so a slow event never blocks the event loop; the
    loop body is the same shape as `_activity_sweep_loop`. Sets
    `app.state.face_enrich_last_cycle` for /healthz staleness.
    """
    from marcellus.faces import enrich

    settings: Settings = app.state.settings
    while True:
        await asyncio.sleep(settings.face_enrich.interval_s)
        try:
            await asyncio.to_thread(enrich.run_cycle, settings)
            app.state.face_enrich_last_cycle = time.time()
        except asyncio.CancelledError:
            raise
        except enrich.EnrichUnavailable:
            logger.exception("face_enrich: dependencies missing; stopping the worker")
            return
        except Exception:
            logger.exception("face_enrich: cycle failed")


PLUS_PROBE_RETRY_S = (5.0, 60.0)
PLUS_PROBE_REFRESH_S = 300.0


async def _plus_probe_loop(
    app: FastAPI,
    *,
    retry_s: tuple[float, float] = PLUS_PROBE_RETRY_S,
    refresh_s: float = PLUS_PROBE_REFRESH_S,
) -> None:
    """Keep `app.state.plus_enabled` in step with Frigate's `plus.enabled`.

    A failed probe keeps the last known value and retries with backoff
    (`retry_s` = first delay, cap). That matters at boot: Marcellus often
    starts before Frigate's API answers, and a single probe that failed then
    left the Plus controls hidden ("Frigate+ isn't configured") until the
    next Marcellus restart. Once a probe succeeds it re-checks every
    `refresh_s`, so turning Plus on or off in Frigate shows up without one.
    """
    settings: Settings = app.state.settings

    def _probe() -> bool:
        with FrigateClient(
            settings.frigate.base_url, verify_tls=settings.frigate.verify_tls
        ) as fc:
            return fc.plus_enabled()

    first, cap = retry_s
    delay = first
    failing_logged = False
    while True:
        try:
            enabled = await asyncio.to_thread(_probe)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not failing_logged:
                logger.warning("plus probe: Frigate config unavailable, retrying: %s", exc)
                failing_logged = True
            await asyncio.sleep(delay)
            delay = min(delay * 2, cap)
            continue
        if enabled != getattr(app.state, "plus_enabled", None) or failing_logged:
            logger.info("plus probe: Frigate+ %s", "enabled" if enabled else "not enabled")
        app.state.plus_enabled = enabled
        failing_logged = False
        delay = first
        await asyncio.sleep(refresh_s)


async def _plus_outbox_loop(app: FastAPI) -> None:
    """Send due Frigate+ uploads (triage/outbox.py) every
    `triage.outbox_interval_s`. Each upload is one blocking HTTP call, so the
    pass runs in a thread. An idle pass is one indexed SELECT.
    """
    from marcellus.triage import outbox as plus_outbox

    settings: Settings = app.state.settings
    while True:
        await asyncio.sleep(settings.triage.outbox_interval_s)
        try:
            await asyncio.to_thread(plus_outbox.drain, settings)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("plus outbox: drain failed")


async def _encounters_loop(app: FastAPI) -> None:
    """Drive `EncounterService.reconcile` on a fixed cadence -- the "belt"
    catching anything the live `on_review` hook missed or saw only
    partially. Sync work (SQLite, no network) runs via `asyncio.to_thread`,
    same shape as `_face_enrich_loop`.
    """
    settings: Settings = app.state.settings
    service = app.state.encounters
    while True:
        await asyncio.sleep(settings.encounters.reconcile_interval_s)
        try:
            await asyncio.to_thread(service.reconcile)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("encounters: reconcile cycle failed")
        if settings.encounters.geometry == "shadow":
            # Record-only shadow step; evaluate_geometry logs and swallows its own errors.
            await asyncio.to_thread(service.evaluate_geometry)


async def _encounters_worker_loop(app: FastAPI) -> None:
    """Run `EncounterService.run_worker` -- the live-hook queue consumer.

    A separate task from `_encounters_loop` on purpose: this one drains
    `observe_review`'s queue continuously (not on a fixed cadence), doing
    each review's sqlite work via `asyncio.to_thread` so a WAL busy-timeout
    wait against the reconciler never blocks the event loop that also
    serves MQTT and push delivery.
    """
    service = app.state.encounters
    await service.run_worker()


async def _delivery_resound_sweep_loop(app: FastAPI) -> None:
    """The urgent-only re-sound timer (design doc §3): an `urgent` card
    still unhandled after `delivery_urgent_resound_s` gets exactly one more
    sound. Only ever adds a sound to a card that already exists and already
    sounded once -- it never creates or ends anything, so it's the same
    kind of "only tightens, never a keep-alive" sweep as
    `_activity_sweep_loop`.
    """
    engine: PushEngine = app.state.push_engine
    settings: Settings = app.state.settings
    interval = settings.push.delivery_resound_sweep_interval_s
    while True:
        await asyncio.sleep(interval)
        try:
            from marcellus import db
            from marcellus.push import policy_settings

            conn = db.open_sidecar(engine.db_path)
            try:
                devices = push_store.list_devices(conn)
                await delivery.sweep_urgent_resound(
                    conn,
                    engine.transport,
                    devices,
                    interval_s=settings.push.delivery_urgent_resound_s,
                    enabled=settings.push.delivery_urgent_resound_enabled,
                    max_resounds=settings.push.delivery_urgent_resound_max,
                    payload_for_resound=delivery_wire.resound_payload_for,
                    muted=bool(policy_settings.get_active().get("mute_sounds")),
                )
            finally:
                conn.close()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("push: delivery re-sound sweep failed")


@contextlib.asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings

    # Keeps `app.state.plus_enabled` current so the UI knows whether to
    # surface Plus controls. Runs in the background: startup never waits on it.
    probe_task = asyncio.create_task(_plus_probe_loop(app))

    # How late the loop wakes up -- /healthz `checks.loop_lag_max_ms`, and a
    # warning when something synchronous holds it (loop_lag.py).
    loop_lag = LoopLagMonitor()
    app.state.loop_lag = loop_lag
    loop_lag_task = asyncio.create_task(loop_lag.run())
    # Settle (and log, once) how /v1/highlights reads event scores on this
    # host's SQLite, so the startup log says which path is live.
    await asyncio.to_thread(scrub_routes.sql_scores_supported)

    if settings.face_capture.enabled:
        # Logged from the server too, not just from the timer job: a
        # misconfigured output_dir under ProtectSystem=strict makes the feature
        # a silent no-op and /faces/captures a permanent empty state, and the
        # server's log is where someone looks first. No task is created -- the
        # job runs in a separate process behind its own systemd timer.
        from marcellus.faces import crosscam as _crosscam

        _crosscam.check_inputs(settings)

    if settings.wildlife.enabled:
        # Same reasoning: the finder runs behind its own timer, and a missing
        # model file would otherwise only show up in that unit's journal.
        from marcellus.wildlife import finder as _wildlife

        _wildlife.check_inputs(settings)

    task: asyncio.Task[None] | None = None
    scrub_lock: ScrubCacheLock | None = None
    app.state.scrub_locked = False
    if settings.scrub.enabled:
        _check_scrub_inputs(settings)
        if not _cache_on_separate_filesystem(
            settings.scrub.cache_dir, settings.frigate.recordings_path
        ):
            logger.error(
                "scrub.cache_dir (%s) is on the same filesystem as "
                "frigate.recordings_path (%s) -- refusing to start the generator "
                "(docs spec §8.3)",
                settings.scrub.cache_dir,
                settings.frigate.recordings_path,
            )
        else:
            scrub_lock = ScrubCacheLock(settings.scrub.cache_dir)
            try:
                # A restarting predecessor process (systemd RestartSec=5) may
                # still be releasing the lock -- give it 30s to exit before
                # giving up, rather than refusing to start over a race.
                await asyncio.to_thread(scrub_lock.acquire, 30.0)
            except ScrubLockHeld as exc:
                logger.error("scrub: %s -- generation loop NOT started, HTTP keeps serving", exc)
                app.state.scrub_locked = True
                scrub_lock = None
            else:
                task = asyncio.create_task(_scrub_generation_loop(app))

    encounters_task: asyncio.Task[None] | None = None
    encounters_worker_task: asyncio.Task[None] | None = None
    if settings.encounters.enabled:
        from marcellus.encounters.adjacency import build_adjacency
        from marcellus.encounters.service import EncounterService
        from marcellus.zones import load_camera_zones

        adjacency = build_adjacency(
            load_camera_zones(settings.frigate.config_path),
            extra=settings.encounters.adjacency,
            removed=settings.encounters.not_adjacent,
        )
        app.state.encounters = EncounterService(settings, adjacency=adjacency)
        encounters_task = asyncio.create_task(_encounters_loop(app))
        encounters_worker_task = asyncio.create_task(_encounters_worker_loop(app))

    # External event sources (guide_content's external-sources.md): its own
    # switch, independent of push. A failure to start is logged and leaves
    # the feature off -- it must never take the sidecar down with it.
    if settings.external_sources.enabled:
        from marcellus.external.service import ExternalSourceService

        try:
            sources_service = ExternalSourceService(settings)
            await sources_service.start()
        except Exception:
            logger.exception("external_sources: failed to start; sightings unavailable")
        else:
            app.state.external_sources = sources_service

    push_task: asyncio.Task[None] | None = None
    sweep_task: asyncio.Task[None] | None = None
    delivery_sweep_task: asyncio.Task[None] | None = None
    protect_task: asyncio.Task[None] | None = None
    standing_tracker: Any = None
    if settings.push.enabled:
        from marcellus import db
        from marcellus.push import card_store, policy_settings

        _conn = db.open_sidecar(str(settings.sidecar.db_path))
        try:
            collapsed = card_store.migrate_drop_zone_from_card_keys(_conn)
            if collapsed:
                logger.info(
                    "push: collapsed %d zone-bearing card row(s) onto the "
                    "camera/subject-kind/track-id identity",
                    collapsed,
                )
        finally:
            _conn.close()

        # Load the user-editable routing/zone/LA policy (Elsinore Phase 4)
        # and apply it before the first card can ever be evaluated --
        # `ladder_policy.TABLE` must never be read in its own unmodified
        # default state on a deployment that has a settings file.
        policy_settings.startup(settings.push.push_settings_path)
        policy_settings.load_zone_display_names(settings.frigate.config_path)

        server_id = settings.push.server_id or f"s_{id(app):x}"
        transport = _build_push_transport(settings)
        app.state.push_transport = transport
        engine = PushEngine(
            db_path=str(settings.sidecar.db_path),
            transport=transport,
            server_id=server_id,
            situation_handle_ttl_s=settings.push.situation_handle_ttl_s,
            frigate_base_url=settings.frigate.base_url,
            frigate_verify_tls=settings.frigate.verify_tls,
            rate_limit_window_s=settings.push.rate_limit_window_s,
            thumbnail_max_edge=settings.push.thumbnail_max_edge,
            thumbnail_quality=settings.push.thumbnail_quality,
            thumbnail_timeout_s=settings.push.thumbnail_timeout_s,
            thumbnail_crop=settings.push.thumbnail_crop,
            dwell_source=settings.push.dwell_source,
            activity_resolution_s=settings.push.activity_resolution_s,
            card_resolution_s=settings.push.card_resolution_s,
            activity_dismissal_tail_s=settings.push.activity_dismissal_tail_s,
            activity_reap_after_s=settings.push.activity_reap_after_s,
            push_config=settings.push,
            # Notification wording: "at night" uses the house's location.
            latitude=settings.encounters.latitude,
            longitude=settings.encounters.longitude,
            on_review=(
                app.state.encounters.observe_review
                if getattr(app.state, "encounters", None) is not None
                else None
            ),
            # Encounter-aware push: the synchronous link the delivery path
            # awaits (bounded by `push.encounter_link_timeout_s`) so a
            # card can carry its encounter id. The queued `on_review` hook
            # above is unchanged and still runs for every review.
            encounter_link=(
                app.state.encounters.link_now
                if getattr(app.state, "encounters", None) is not None
                else None
            ),
        )
        app.state.push_engine = engine
        subscriber = MqttReviewSubscriber(
            settings.push, engine, frigate_base_url=settings.frigate.base_url
        )
        # Visit-class announcements (`encounters.visit_class.mqtt_topic`)
        # go out on this same broker connection.
        if getattr(app.state, "encounters", None) is not None:
            app.state.encounters.publish_visit = subscriber.publish
        app.state.push_subscriber = subscriber
        # Standing things (shadow mode): imported and wired only when switched
        # on, so a fault there cannot touch startup otherwise. Wired before the
        # subscriber task starts so its first connect subscribes to events.
        _sm = settings.site_model
        if _sm.enabled and _sm.pack_path and _sm.standing.enabled:
            from marcellus.standing import runtime as standing_runtime

            standing_tracker = standing_runtime.create(settings, subscriber)
            if standing_tracker is not None:
                subscriber.standing = standing_tracker
                app.state.standing = standing_tracker
        push_task = asyncio.create_task(_push_subscriber_loop(app))
        sweep_task = asyncio.create_task(_activity_sweep_loop(app))
        delivery_sweep_task = asyncio.create_task(_delivery_resound_sweep_loop(app))

        if settings.unifi_protect.enabled:
            protect_subscriber = ProtectRingSubscriber(settings.unifi_protect, _make_on_ring(app))
            app.state.protect_subscriber = protect_subscriber
            protect_task = asyncio.create_task(_protect_ring_loop(app))
            # The device-poll loop is owned by the subscriber itself (its
            # `stop()`/`aclose()` already cancel `_poll_task`), unlike the
            # ring websocket loop above which server.py wraps in its own
            # outer-retry task -- see `start_device_poll`'s docstring.
            protect_subscriber.start_device_poll()
    elif settings.unifi_protect.enabled:
        logger.warning(
            "unifi_protect.enabled is true but push.enabled is false -- doorbell "
            "rings need registered push devices, which requires push.enabled"
        )

    proxy_watchdog_task: asyncio.Task[None] | None = None
    if settings.proxy.enabled:
        proxy_watchdog_task = asyncio.create_task(_proxy_watchdog_loop(app))

    enrich_task: asyncio.Task[None] | None = None
    if settings.face_enrich.enabled:
        from marcellus.faces import enrich as _enrich

        try:
            _enrich.check_available()
        except _enrich.EnrichUnavailable:
            # Loud at startup, not a silent every-15s failure loop.
            logger.exception("face_enrich enabled but its dependencies are missing")
        else:
            enrich_task = asyncio.create_task(_face_enrich_loop(app))

    recording_watch_task: asyncio.Task[None] | None = None
    if settings.recording_watch.enabled:
        from marcellus.recording_watch import RecordingWatcher, recording_watch_loop

        app.state.recording_watcher = RecordingWatcher(
            settings, engine_getter=lambda: getattr(app.state, "push_engine", None)
        )
        recording_watch_task = asyncio.create_task(recording_watch_loop(app))

    # Always on: it only ever sends rows a person queued from /inbox or
    # /event, and costs one SELECT a tick when there are none.
    outbox_task = asyncio.create_task(_plus_outbox_loop(app))

    # Fused objects with stable ids (push/live_objects.py): only with a site
    # pack configured; each tick re-checks that a pack is actually loaded.
    live_objects_task: asyncio.Task[None] | None = None
    if settings.site_model.enabled and settings.site_model.pack_path:
        from marcellus.push import live_objects

        live_objects_task = asyncio.create_task(live_objects.run(app))

    standing_task: asyncio.Task[None] | None = None
    if standing_tracker is not None:
        standing_task = asyncio.create_task(standing_tracker.run_loop())
    elif settings.site_model.standing.enabled and settings.site_model.enabled:
        logger.warning(
            "site_model.standing.enabled needs push.enabled (the MQTT feed) and a "
            "site pack path; standing tracking is off"
        )

    try:
        yield
    finally:
        for pending in (
            standing_task,
            live_objects_task,
            task,
            probe_task,
            loop_lag_task,
            outbox_task,
            push_task,
            sweep_task,
            delivery_sweep_task,
            protect_task,
            enrich_task,
            encounters_task,
            encounters_worker_task,
            proxy_watchdog_task,
            recording_watch_task,
        ):
            if pending is not None:
                pending.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await pending
        if standing_tracker is not None:
            await standing_tracker.aclose()
        if scrub_lock is not None:
            scrub_lock.release()
        delivery.cancel_deferred()
        running_sources = getattr(app.state, "external_sources", None)
        if running_sources is not None:
            await running_sources.aclose()
        running_subscriber = getattr(app.state, "push_subscriber", None)
        if running_subscriber is not None:
            running_subscriber.stop()
        running_protect_subscriber = getattr(app.state, "protect_subscriber", None)
        if running_protect_subscriber is not None:
            await running_protect_subscriber.aclose()
        running_engine = getattr(app.state, "push_engine", None)
        if running_engine is not None:
            await running_engine.aclose()
        running_transport = getattr(app.state, "push_transport", None)
        if isinstance(running_transport, (RelayTransport, AutoTransport)):
            await running_transport.aclose()
        client = getattr(app.state, "http_client", None)
        if client is not None:
            await client.aclose()
        for attr in ("stream_http_client", "vod_stream_http_client"):
            stream_client = getattr(app.state, attr, None)
            if stream_client is not None:
                await stream_client.aclose()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    app = FastAPI(
        title="Marcellus",
        version=__version__,
        docs_url="/docs",
        redoc_url=None,
        lifespan=_lifespan,
    )
    app.state.settings = settings
    from marcellus.push import site_pack

    site_pack.configure(settings.site_model.enabled, settings.site_model.pack_path)
    app.state.templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
    # Cache-buster for /static assets: the newest mtime under static/.
    # Safari heuristically caches JS/CSS (no Cache-Control on StaticFiles),
    # so a deploy could leave phones running old JS against new HTML —
    # `?v=` makes every deploy a brand-new URL.
    _asset_v = 0
    for _p in _STATIC_DIR.rglob("*"):
        if _p.is_file():
            _asset_v = max(_asset_v, int(_p.stat().st_mtime))
    app.state.templates.env.globals["asset_v"] = _asset_v
    app.state.templates.env.globals.update(
        {
            "handle_for": handle_for,
            "fmt_ts": fmt.fmt_ts,
            "fmt_score": fmt.fmt_score,
            "fmt_duration": fmt.fmt_duration,
            "fmt_bytes": fmt.fmt_bytes,
            # Display names for stored triage labels (tp/fp/skip stay the
            # wire/DB values — the app and API depend on them).
            "triage_name": {"tp": "real", "fp": "false alarm", "skip": "skip"}.get,
        }
    )
    app.state.plus_enabled = False
    # User guide topics (guide_content/*.md): loaded in the factory, not the
    # lifespan, so a malformed topic fails `create_app()` — and tests — fast.
    app.state.guide = load_guide()
    # /healthz uses this as the grace window before a never-completed scrub
    # cycle counts as stale.
    app.state.started_at = time.time()

    @app.exception_handler(FrigateDBMissingError)
    async def _frigate_db_missing(request: Request, exc: FrigateDBMissingError) -> object:
        # A dev instance without Frigate's SQLite (this Mac): the triage and
        # analysis surfaces can't work, but they should say so instead of
        # 500ing. Pages get a friendly empty state; API callers get 503 JSON.
        # Never reached for /v1 or the proxy — those don't open the DB.
        wants_html = "text/html" in request.headers.get("accept", "")
        if request.method == "GET" and wants_html:
            page = "triage" if request.url.path.startswith(("/triage", "/event/")) else ""
            return app.state.templates.TemplateResponse(
                request,
                "frigate_db_missing.html",
                {"page": page, "db_path": settings.frigate.db_path},
            )
        return JSONResponse(
            status_code=503,
            content={"detail": error_detail("frigate_db_missing", str(exc))},
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> object:
        # Additive on top of FastAPI's default {"detail": [...]} body: keeps
        # the same {"error", "message"} envelope every other 4xx/5xx uses,
        # while still surfacing the full per-field error list for debugging.
        errors = exc.errors()
        first_message = str(errors[0]["msg"]) if errors else "invalid request"
        return JSONResponse(
            status_code=422,
            content={
                "detail": {
                    **error_detail("validation", first_message),
                    "errors": jsonable_encoder(errors),
                }
            },
        )

    app.mount("/static", _CachedStaticFiles(directory=str(_STATIC_DIR)), name="static")
    app.include_router(health_routes.router)
    app.include_router(status_routes.router)
    app.include_router(debug_routes.router)
    app.include_router(zone_hits_routes.router)
    app.include_router(triage_routes.router)
    app.include_router(inbox_routes.router)
    app.include_router(review_v1_routes.v1_router)
    app.include_router(encounters_routes.router)
    app.include_router(encounters_routes.v1_router)
    app.include_router(people_routes.v1_router)
    app.include_router(sources_routes.v1_router)
    app.include_router(observations_routes.v1_router)
    app.include_router(topology_routes.v1_router)
    app.include_router(timeline_routes.router)
    app.include_router(motion_routes.router)
    app.include_router(score_histogram_routes.router)
    app.include_router(fps_budget_routes.router)
    app.include_router(placement_routes.router)
    app.include_router(tuning_page_routes.router)
    app.include_router(masks_page_routes.router)
    app.include_router(analysis_routes.router)
    app.include_router(face_capture_routes.router)
    app.include_router(wildlife_routes.router)
    app.include_router(sound_routes.router)
    app.include_router(enrich_routes.router)
    app.include_router(toybox_routes.router)
    app.include_router(change_routes.router)
    app.include_router(scrub_routes.router)
    app.include_router(search_routes.router)
    app.include_router(push_routes.router)
    app.include_router(protect_routes.router)
    app.include_router(protect_routes.doorbell_router)
    app.include_router(push_settings_routes.router)
    app.include_router(tuning_routes.router)
    app.include_router(push_floorplan_routes.router)
    app.include_router(push_map_routes.router)
    app.include_router(replay_routes.router)
    app.include_router(site_objects_routes.router)
    app.include_router(site_model_routes.router)
    app.include_router(settings_page_routes.router)
    app.include_router(map_page_routes.router)
    app.include_router(login_page_routes.router)
    app.include_router(guide_routes.router)

    # Every request needs the caller's own Frigate credential: the sidecar's own
    # routes and the proxy catch-all below alike (auth.py lists the exemptions).
    app.add_middleware(FrigateAuthMiddleware)
    # Compress HTML/JSON responses (auth runs inside, gzip outside); proxied
    # video, images and playlists pass through untouched (compression.py).
    app.add_middleware(MediaSafeGZipMiddleware, minimum_size=1024, compresslevel=6)

    # Proxy is a catch-all (/{path:path}) and MUST be registered last so every
    # other route -- /v1/*, /static, /healthz, the sidecar's own pages -- wins
    # first (docs/scrub-cache-and-proxy-spec.md §6).
    app.include_router(proxy_routes.router)
    return app


def run() -> None:
    import uvicorn

    settings = load_settings()
    # uvicorn's log_level only configures uvicorn's own loggers; the root logger
    # keeps its WARNING default, so everything the sidecar itself logs below
    # that -- the per-cycle scrub telemetry in particular -- was written and
    # then dropped. The watchdog entry point has always done this; the server
    # never did.
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s%(push_ctx)s: %(message)s",
    )
    # Push-pipeline lines carry " [cam=... track=...]" after the logger name so
    # a start/end/result line can be tied back to the frame that caused it.
    # The filter has to sit on the handler, not the logger: logger filters
    # only see records logged directly to that logger, handler filters see
    # everything that propagates through.
    for handler in logging.getLogger().handlers:
        handler.addFilter(PushContextFilter())
    # httpx logs a line per request at INFO. Every proxied request goes through
    # it, so at this cadence that is thousands of lines an hour burying anything
    # the sidecar has to say (the watchdog quiets it for the same reason).
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(
        create_app(settings),
        host=settings.sidecar.bind_host,
        port=settings.sidecar.bind_port,
        log_level=settings.log_level.lower(),
    )
