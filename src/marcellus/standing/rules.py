"""Pure decision logic for standing things (parked vehicles).

No I/O, no clock, no globals: `reduce(state, event, env)` takes the current
`State`, one event and an `Env` (the config plus two injected functions, one
that places a point on the site and one that mints ids), updates the state
in place, and returns it with the *effects* the caller should carry out
(persist an item, log a transition). Time comes only from the event, so
tests drive it with a fake clock and no sleeps.

The rules, in plain words (docs/standing-state.md has the long form):

* A vehicle source (one Frigate event) that Frigate marks stationary for
  `vehicle.park_min_s` becomes a candidate. Its ground point comes from the
  bottom centre of its box. A candidate within `merge_ft` of a live item, or
  snapping to the same named place, joins that item; else it makes a new one.
* Every update for an attached open source confirms its item. An item is
  `present` while confirmed within `confirm_window_s`, else `unconfirmed`.
* A source that ends after moving more than `leave_move_frac` of the frame
  within its final `leave_window_s` drove away: if no other source is open the
  item is `gone` (`left`). Sources that all end without that movement hold
  the item as `unconfirmed`. Unconfirmed for `unconfirmed_max_h` hours is
  `gone` (`expired`).
* Silence is never evidence. While MQTT is disconnected or Frigate is
  unreachable the clock does nothing, and the confirm and expiry clocks
  restart from the moment the feed is healthy again.
* Another vehicle near the footprint changes nothing: only a source attached
  to an item, by event id or by having stood still there, can end it.
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from marcellus.config import StandingSection

#: Frigate labels tracked as vehicles. (The repo has no shared set: the
#: wording and encounter modules each keep their own, with other members.)
VEHICLE_LABELS = frozenset({"car", "motorcycle", "bus", "truck"})

#: Poll-only evidence never says "stationary", so a source seen only in a poll
#: may join an existing item by location only once its event is this old
#: (`vehicle.park_min_s`); it never creates an item on its own.

#: How long a closed source is remembered, and the longest source list an
#: item keeps (oldest closed entries drop first).
CLOSED_SOURCE_KEEP_S = 3600.0
ITEM_SOURCES_MAX = 40
#: Retry a failed placement no sooner than this.
PLACE_RETRY_S = 60.0
#: Two polls place a box "in the same spot" when its centre moved less than
#: this fraction of the frame between them.
POLL_STILL_FRAC = 0.02
#: An unchanged confirmation is persisted at most this often.
PERSIST_EVERY_S = 120.0
#: Positions kept per source for the departure check.
RING_MAX = 256

Point = tuple[float, float]


@dataclass(frozen=True)
class Box:
    """A detection box as fractions of the frame (0..1), corner form."""

    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def centre(self) -> Point:
        return ((self.x0 + self.x1) / 2, (self.y0 + self.y1) / 2)

    @property
    def foot(self) -> Point:
        """Bottom centre: where the vehicle meets the ground."""
        return ((self.x0 + self.x1) / 2, self.y1)


@dataclass(frozen=True)
class Location:
    """A resolved site position for an item (place-snapped when in reach)."""

    x_ft: float
    y_ft: float
    z_ft: float
    radius_ft: float
    place_id: str | None = None
    heading_deg: float | None = None
    length_ft: float | None = None
    width_ft: float | None = None


Locator = Callable[[str, float, float], Location | None]
#: Snap an already-known site point (feet) to a named place, if one is in reach.
Snapper = Callable[[float, float], Location | None]


# ---- events -------------------------------------------------------------


@dataclass(frozen=True)
class FrigateUpdate:
    """One `frigate/events` message for a vehicle-ish object."""

    t: float
    event_id: str
    camera: str
    label: str
    stationary: bool
    box: Box | None = None
    ended: bool = False


@dataclass(frozen=True)
class SnapshotEvent:
    event_id: str
    camera: str
    label: str
    box: Box | None = None
    start_time: float | None = None


@dataclass(frozen=True)
class OpenSnapshot:
    """The result of a successful poll of Frigate's open events. `t` is when
    the answer arrived, `requested_at` when the request left: a source heard
    from after that is newer than the snapshot and is left alone."""

    t: float
    requested_at: float
    events: tuple[SnapshotEvent, ...]
    #: The answer reached the request's limit, so it may be missing events:
    #: nothing may be concluded from an event's absence.
    truncated: bool = False


@dataclass(frozen=True)
class FeedHealth:
    """`None` leaves that half unchanged."""

    t: float
    mqtt_up: bool | None = None
    frigate_up: bool | None = None


@dataclass(frozen=True)
class Tick:
    t: float


Event = FrigateUpdate | OpenSnapshot | FeedHealth | Tick


# ---- state ----------------------------------------------------------------


@dataclass
class Item:
    id: str
    kind: str
    label: str
    state: str  # present | unconfirmed | gone
    x_ft: float
    y_ft: float
    z_ft: float
    radius_ft: float
    since: float
    last_confirmed: float
    place_id: str | None = None
    heading_deg: float | None = None
    length_ft: float | None = None
    width_ft: float | None = None
    ended_at: float | None = None
    end_reason: str | None = None
    cameras: list[str] = field(default_factory=list)
    #: Frigate event id -> open | closed | ignored.
    sources: dict[str, str] = field(default_factory=dict)
    brand: str | None = None
    #: Seconds spent `unconfirmed` while both feeds were healthy. Only this
    #: clock expires an item: a feed blip pauses it, never restarts it.
    unconfirmed_s: float = 0.0

    def open_sources(self) -> int:
        return sum(1 for v in self.sources.values() if v == "open")


@dataclass
class Source:
    """What is remembered about one open Frigate event: only enough to apply
    the rules, and bounded (`RING_MAX` positions)."""

    event_id: str
    camera: str
    label: str
    first_seen: float
    last_seen: float
    status: str = "open"  # open | closed
    item_id: str | None = None
    stationary_since: float | None = None
    #: Box centre at the most recent stationary update: where it rested.
    rest: Point | None = None
    centre: Point | None = None
    foot: Point | None = None
    #: (t, cx, cy) of recent updates, trimmed to the leave window.
    ring: deque[tuple[float, float, float]] = field(
        default_factory=lambda: deque(maxlen=RING_MAX)
    )
    closed_at: float | None = None
    next_try: float = 0.0
    #: Start of the still run that `rest` belongs to: motion before it (the
    #: drive-in) is not a departure.
    rest_t: float | None = None
    #: Why it closed: "end" (an end frame) or "absence" (a poll no longer lists it).
    closed_by: str | None = None
    #: A poll has listed it; only then can a later poll end it by absence.
    listed: bool = False
    last_polled: float | None = None
    #: Box centre at the previous poll (two equal polls in a row before a poll join).
    poll_centre: Point | None = None
    #: Joined its item from polls alone, never seen stationary over MQTT.
    poll_attached: bool = False


@dataclass
class State:
    items: dict[str, Item] = field(default_factory=dict)
    sources: dict[str, Source] = field(default_factory=dict)
    mqtt_up: bool = False
    frigate_up: bool = False
    #: When both feeds last became healthy; None while stale.
    healthy_since: float | None = None
    persisted_at: dict[str, float] = field(default_factory=dict)
    #: Items recorded without a place are matched to places once at load.
    resnapped: bool = False
    last_tick: float | None = None

    @property
    def healthy(self) -> bool:
        return self.healthy_since is not None


@dataclass
class Env:
    params: StandingSection
    locate: Locator
    new_id: Callable[[], str]
    snap: Snapper | None = None


# ---- effects --------------------------------------------------------------


@dataclass(frozen=True)
class Upsert:
    """Persist this item (a copy, safe to hold)."""

    item: Item


@dataclass(frozen=True)
class Transition:
    """A state change worth one INFO line."""

    item_id: str
    kind: str
    frm: str
    to: str
    reason: str
    place: str | None
    sources: int

    def log_line(self) -> str:
        return (
            f"standing: {self.item_id} {self.kind} {self.frm}->{self.to} "
            f"reason={self.reason} place={self.place or '-'} sources={self.sources}"
        )


@dataclass(frozen=True)
class PlaceSnap:
    """An item recorded without a place has been matched to one."""

    item_id: str
    kind: str
    place: str

    def log_line(self) -> str:
        return f"standing: {self.item_id} {self.kind} place ->{self.place}"


Effect = Upsert | Transition | PlaceSnap


def _copy(item: Item) -> Item:
    return replace(item, cameras=list(item.cameras), sources=dict(item.sources))


def _dist(a: Point, b: Point) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


# ---- helpers that change an item -------------------------------------------


def _persist(state: State, item: Item, t: float, fx: list[Effect], *, force: bool) -> None:
    if force or t - state.persisted_at.get(item.id, -1e18) >= PERSIST_EVERY_S:
        state.persisted_at[item.id] = t
        fx.append(Upsert(_copy(item)))


def _transition(
    state: State, item: Item, to: str, reason: str, t: float, fx: list[Effect],
    *, frm: str | None = None,
) -> None:
    frm = frm or item.state
    item.state = to
    item.unconfirmed_s = 0.0
    if to == "gone":
        item.ended_at = t
        item.end_reason = reason
    fx.append(Transition(item.id, item.kind, frm, to, reason, item.place_id, item.open_sources()))
    _persist(state, item, t, fx, force=True)


def _merge(state: State, a: Item, b: Item, t: float, fx: list[Effect]) -> None:
    """Two live items turned out to be one car at one place: keep the one that
    stood first (its `since`), fold the other into it, end it `replaced`."""
    keep, drop = (a, b) if a.since <= b.since else (b, a)
    for eid, st in drop.sources.items():
        keep.sources.setdefault(eid, st)
    _trim_sources(keep)
    for cam in drop.cameras:
        if cam not in keep.cameras:
            keep.cameras.append(cam)
    keep.last_confirmed = max(keep.last_confirmed, drop.last_confirmed)
    for src in state.sources.values():
        if src.item_id == drop.id:
            src.item_id = keep.id
    if drop.state == "present" and keep.state == "unconfirmed":
        _transition(state, keep, "present", "merged", t, fx)
    else:
        _persist(state, keep, t, fx, force=True)
    _transition(state, drop, "gone", "replaced", t, fx)


def _resnap(state: State, env: Env, item: Item, t: float, fx: list[Effect]) -> None:
    """An item recorded with no place may sit in a place's footprint (a place
    added later, or the footprint rule): take the place's position, heading
    and size once, and merge with any live item already there."""
    if env.snap is None or item.place_id is not None or item.state == "gone":
        return
    loc = env.snap(item.x_ft, item.y_ft)
    if loc is None or loc.place_id is None:
        return
    item.place_id = loc.place_id
    item.x_ft, item.y_ft, item.z_ft = loc.x_ft, loc.y_ft, loc.z_ft
    item.heading_deg, item.length_ft, item.width_ft = loc.heading_deg, loc.length_ft, loc.width_ft
    fx.append(PlaceSnap(item.id, item.kind, loc.place_id))
    _persist(state, item, t, fx, force=True)
    twin = next(
        (
            o for o in state.items.values()
            if o is not item and o.kind == item.kind and o.state != "gone"
            and o.place_id == item.place_id
        ),
        None,
    )
    if twin is not None:
        _merge(state, item, twin, t, fx)


def _confirm(
    state: State, item: Item, t: float, camera: str | None, reason: str, fx: list[Effect],
    env: Env | None = None,
) -> None:
    changed = False
    if t > item.last_confirmed:
        item.last_confirmed = t
    if camera and camera not in item.cameras:
        item.cameras.append(camera)
        changed = True
    if item.state == "unconfirmed":
        _transition(state, item, "present", reason, t, fx)
    else:
        _persist(state, item, t, fx, force=changed)
    if env is not None:
        _resnap(state, env, item, t, fx)


def _trim_sources(item: Item) -> None:
    while len(item.sources) > ITEM_SOURCES_MAX:
        victim = next((k for k, v in item.sources.items() if v != "open"), None)
        if victim is None:
            break
        del item.sources[victim]


def _attach(state: State, item: Item, src: Source) -> None:
    src.item_id = item.id
    item.sources[src.event_id] = "open"
    _trim_sources(item)


# ---- sources ----------------------------------------------------------------


def _observe_box(src: Source, t: float, box: Box | None, window_s: float) -> None:
    if box is None:
        return
    src.centre = box.centre
    src.foot = box.foot
    src.ring.append((t, box.centre[0], box.centre[1]))
    lo = t - window_s - 1.0
    while src.ring and src.ring[0][0] < lo:
        src.ring.popleft()


def _item_for_event_id(state: State, event_id: str) -> Item | None:
    for item in state.items.values():
        if item.state != "gone" and item.sources.get(event_id) == "open":
            return item
    return None


def _find_item(state: State, env: Env, loc: Location) -> Item | None:
    """The live vehicle item a candidate at `loc` joins: same named place, or
    within `merge_ft`; nearest first."""
    best: tuple[float, Item] | None = None
    for item in state.items.values():
        if item.kind != "vehicle" or item.state == "gone":
            continue
        d = math.hypot(item.x_ft - loc.x_ft, item.y_ft - loc.y_ft)
        same_place = loc.place_id is not None and item.place_id == loc.place_id
        if loc.place_id and item.place_id and not same_place:
            continue  # two different named places are two spots, however close
        if not same_place and d > env.params.vehicle.merge_ft:
            continue
        key = -1.0 if same_place else d
        if best is None or key < best[0]:
            best = (key, item)
    return best[1] if best else None


def _new_item(env: Env, src: Source, loc: Location, since: float, t: float) -> Item:
    return Item(
        id=env.new_id(), kind="vehicle", label=src.label, state="present",
        x_ft=loc.x_ft, y_ft=loc.y_ft, z_ft=loc.z_ft, radius_ft=loc.radius_ft,
        since=since, last_confirmed=t, place_id=loc.place_id,
        heading_deg=loc.heading_deg, length_ft=loc.length_ft, width_ft=loc.width_ft,
        cameras=[src.camera],
    )


def _try_candidate(state: State, env: Env, src: Source, t: float, fx: list[Effect]) -> None:
    """Make an unattached source standing once it has been still long enough."""
    if src.item_id is not None or src.status != "open":
        return
    if src.stationary_since is None or src.foot is None or t < src.next_try:
        return
    if t - src.stationary_since < env.params.vehicle.park_min_s:
        return
    loc = env.locate(src.camera, src.foot[0], src.foot[1])
    if loc is None:
        src.next_try = t + PLACE_RETRY_S
        return
    item = _find_item(state, env, loc)
    if item is not None:
        _attach(state, item, src)
        _confirm(state, item, t, src.camera, "rejoined", fx, env)
        return
    item = _new_item(env, src, loc, src.stationary_since, t)
    state.items[item.id] = item
    _attach(state, item, src)
    _transition(state, item, "present", "parked", t, fx, frm="new")


def _moved(src: Source, t_end: float, env: Env) -> bool:
    """Did the source's box centre travel more than `leave_move_frac` from
    where it rested, within its final `leave_window_s`?"""
    if src.rest is None or src.poll_attached:
        return False
    lo = max(t_end - env.params.vehicle.leave_window_s, src.rest_t or -1e18)
    frac = env.params.vehicle.leave_move_frac
    return any(ts >= lo and _dist((cx, cy), src.rest) > frac for ts, cx, cy in src.ring)


def _end_source(
    state: State, env: Env, src: Source, t: float, fx: list[Effect], *, by: str = "end"
) -> None:
    """Close a source. Only an end frame (`by="end"`) can conclude `left`:
    absence from a poll is weaker evidence and at most holds the item."""
    if src.status == "closed":
        return
    src.status = "closed"
    src.closed_at = t
    src.closed_by = by
    moved = by == "end" and _moved(src, t, env)
    src.ring.clear()
    item = state.items.get(src.item_id) if src.item_id else None
    if item is None or item.state == "gone":
        return
    item.sources[src.event_id] = "closed"
    if item.open_sources() > 0:
        _persist(state, item, t, fx, force=True)
        return
    if moved:
        _transition(state, item, "gone", "left", t, fx)
    elif item.state == "present":
        _transition(state, item, "unconfirmed", "held", t, fx)
    else:
        _persist(state, item, t, fx, force=True)


def _detach_if_reparked(
    state: State, env: Env, src: Source, t: float, fx: list[Effect]
) -> None:
    """An attached source that stood still again somewhere else (a car that
    re-parked inside its own event) no longer evidences its old item."""
    item = state.items.get(src.item_id) if src.item_id else None
    if item is None or src.foot is None or src.stationary_since is None:
        return
    if t - src.stationary_since < env.params.vehicle.park_min_s:
        return
    loc = env.locate(src.camera, src.foot[0], src.foot[1])
    if loc is None:
        return
    same_place = loc.place_id is not None and item.place_id == loc.place_id
    if same_place or math.hypot(item.x_ft - loc.x_ft, item.y_ft - loc.y_ft) <= (
        env.params.vehicle.merge_ft
    ):
        return
    item.sources[src.event_id] = "ignored"
    src.item_id = None
    _persist(state, item, t, fx, force=True)


def _reopen(state: State, src: Source, t: float, fx: list[Effect]) -> None:
    """A source a poll closed by absence is heard from again: it was never
    over. Re-open it and re-attach it to its item if that is still live."""
    src.status = "open"
    src.closed_by = None
    src.closed_at = None
    item = state.items.get(src.item_id) if src.item_id else None
    if item is not None and item.state != "gone" and item.sources.get(src.event_id) == "closed":
        item.sources[src.event_id] = "open"
    else:
        src.item_id = None


# ---- the reducer ----------------------------------------------------------


def _on_update(state: State, env: Env, ev: FrigateUpdate, fx: list[Effect]) -> None:
    if ev.label not in VEHICLE_LABELS:
        return
    window = env.params.vehicle.leave_window_s
    src = state.sources.get(ev.event_id)
    if src is None:
        known = _item_for_event_id(state, ev.event_id)
        if ev.ended and known is None:
            return
        src = Source(ev.event_id, ev.camera, ev.label, ev.t, ev.t)
        state.sources[ev.event_id] = src
        if known is not None:  # a sidecar restart: re-attach by event id
            src.item_id = known.id
            known.sources[ev.event_id] = "open"
    if src.status == "closed":
        if src.closed_by != "absence" or ev.ended:
            return
        _reopen(state, src, ev.t, fx)
    src.last_seen = ev.t
    src.camera = ev.camera
    _observe_box(src, ev.t, ev.box, window)
    if ev.ended:
        _end_source(state, env, src, ev.t, fx)
        return
    if ev.stationary:
        if src.stationary_since is None:
            src.stationary_since = ev.t
        if src.centre is not None:
            src.rest = src.centre
            src.rest_t = src.stationary_since
            src.poll_attached = False
    else:
        src.stationary_since = None
    item = state.items.get(src.item_id) if src.item_id else None
    if item is not None and item.state != "gone":
        _confirm(state, item, ev.t, ev.camera, "confirmed", fx, env)
        _detach_if_reparked(state, env, src, ev.t, fx)
    elif src.item_id is not None:
        src.item_id = None
    _try_candidate(state, env, src, ev.t, fx)


def _poll_join(
    state: State, env: Env, src: Source, se: SnapshotEvent, snap: OpenSnapshot
) -> None:
    """Attach an unattached source to a live item by location, from polls
    alone: the event must be old enough to have been parked, and its box must
    sit still across two consecutive polls. Such a source can confirm the item
    but can never conclude `left` (it was not seen stationary over MQTT)."""
    box = se.box
    if (
        src.item_id is not None or box is None or se.start_time is None
        or snap.t - se.start_time < env.params.vehicle.park_min_s
        or src.poll_centre is None
        or _dist(src.poll_centre, box.centre) > POLL_STILL_FRAC
    ):
        return
    loc = env.locate(se.camera, box.foot[0], box.foot[1])
    item = _find_item(state, env, loc) if loc is not None else None
    if item is not None:
        _attach(state, item, src)
        src.poll_attached = True


def _on_snapshot(state: State, env: Env, snap: OpenSnapshot, fx: list[Effect]) -> None:
    window = env.params.vehicle.leave_window_s
    seen: set[str] = set()
    for se in snap.events:
        if se.label not in VEHICLE_LABELS:
            continue
        seen.add(se.event_id)
        src = state.sources.get(se.event_id)
        if src is None:
            src = Source(se.event_id, se.camera, se.label, snap.t, snap.t)
            state.sources[se.event_id] = src
            known = _item_for_event_id(state, se.event_id)
            if known is not None:
                src.item_id = known.id
                known.sources[se.event_id] = "open"
                src.poll_attached = True
        elif src.status == "closed":
            if src.closed_by != "absence":
                continue
            _reopen(state, src, snap.t, fx)
        if src.status == "open":
            src.camera = se.camera
            src.last_seen = max(src.last_seen, snap.requested_at)
        src.listed = True
        src.last_polled = snap.t
        if src.item_id is None:
            _poll_join(state, env, src, se, snap)
        _observe_box(src, snap.t, se.box, window)
        src.poll_centre = se.box.centre if se.box is not None else None
        item = state.items.get(src.item_id) if src.item_id else None
        if item is not None and item.state != "gone":
            _confirm(state, item, snap.t, se.camera, "poll", fx, env)
    if snap.truncated:
        return  # a full page may be missing events: absence says nothing
    # Listed before, absent now: Frigate says it ended (a missed `end` frame).
    # That only closes the source; "left" needs an end frame after movement.
    for src in list(state.sources.values()):
        if (
            src.status == "open"
            and src.listed
            and src.event_id not in seen
            and src.last_seen < snap.requested_at
        ):
            _end_source(state, env, src, snap.t, fx, by="absence")
    # Persisted "open" sources nobody has claimed (a restart): they are over.
    for item in list(state.items.values()):
        if item.state == "gone":
            continue
        orphans = [
            eid for eid, st in item.sources.items()
            if st == "open" and eid not in seen
            and not (eid in state.sources and state.sources[eid].status == "open")
        ]
        for eid in orphans:
            item.sources[eid] = "closed"
        if orphans and item.open_sources() == 0 and item.state == "present":
            _transition(state, item, "unconfirmed", "no open source", snap.t, fx)
        elif orphans:
            _persist(state, item, snap.t, fx, force=True)


def _on_health(state: State, ev: FeedHealth) -> None:
    if ev.mqtt_up is not None:
        state.mqtt_up = ev.mqtt_up
    if ev.frigate_up is not None:
        state.frigate_up = ev.frigate_up
    healthy = state.mqtt_up and state.frigate_up
    if healthy and state.healthy_since is None:
        state.healthy_since = ev.t
    elif not healthy:
        state.healthy_since = None


def _on_tick(state: State, env: Env, t: float, fx: list[Effect]) -> None:
    prev, state.last_tick = state.last_tick, t
    if not state.resnapped:
        state.resnapped = True
        for item in list(state.items.values()):
            _resnap(state, env, item, t, fx)
    if state.healthy_since is not None:
        p = env.params
        for src in list(state.sources.values()):
            if src.status == "open" and t - src.last_seen <= p.confirm_window_s:
                _try_candidate(state, env, src, t, fx)
        # Healthy time since the last tick (or since the feeds recovered).
        dt = max(0.0, t - max(prev if prev is not None else t, state.healthy_since))
        for item in list(state.items.values()):
            ref = max(item.last_confirmed, state.healthy_since)
            if item.state == "present" and t - ref > p.confirm_window_s:
                _transition(state, item, "unconfirmed", "not confirmed", t, fx)
            elif item.state == "unconfirmed":
                item.unconfirmed_s += dt
                if item.unconfirmed_s > p.vehicle.unconfirmed_max_h * 3600.0:
                    _transition(state, item, "gone", "expired", t, fx)
                    for src in state.sources.values():
                        if src.item_id == item.id:
                            src.item_id = None
                else:
                    _persist(state, item, t, fx, force=False)
    # A source whose end frame never came and that no poll has confirmed for
    # twice the expiry is forgotten (closed, so it only ever holds its item).
    silent = 2 * env.params.vehicle.unconfirmed_max_h * 3600.0
    for src in list(state.sources.values()):
        if src.status == "open" and t - max(src.last_seen, src.last_polled or 0.0) > silent:
            _end_source(state, env, src, t, fx, by="absence")
    for iid in [
        i for i, it in state.items.items()
        if it.state == "gone" and (it.ended_at or 0.0) < t - CLOSED_SOURCE_KEEP_S
    ]:
        del state.items[iid]
        state.persisted_at.pop(iid, None)
    for eid in [
        eid for eid, s in state.sources.items()
        if s.status == "closed" and (s.closed_at or 0.0) < t - CLOSED_SOURCE_KEEP_S
    ]:
        del state.sources[eid]


def reduce(state: State, event: Event, env: Env) -> tuple[State, list[Effect]]:
    """Apply one event. `state` is updated in place and returned with the
    effects (item upserts and transitions) the caller should apply."""
    fx: list[Effect] = []
    if isinstance(event, FrigateUpdate):
        _on_update(state, env, event, fx)
    elif isinstance(event, OpenSnapshot):
        _on_snapshot(state, env, event, fx)
    elif isinstance(event, FeedHealth):
        _on_health(state, event)
    elif isinstance(event, Tick):
        _on_tick(state, env, event.t, fx)
    return state, fx
