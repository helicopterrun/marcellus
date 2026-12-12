"""Fused objects with stable ids: one person/vehicle followed across cameras.

`fusion.cluster` answers "which tracks are the same thing *right now*"; the
`ObjectTracker` here remembers the answer over time. It is fed one step at a
time (`update(t, positions)`) and keeps a set of live objects, each with a
short stable id ("o1", "o2", ...), the tracks that belong to it, a position
(inverse-range weighted mean of its members, as `fusion.cluster` does) and a
bounded position history.

Rules:

* A new (camera, track_id) starts its own object at once, so something is
  visible immediately. Two objects merge once they have stayed within the
  fusion gate (`fusion.merge_threshold_ft` against the site-feet distance
  rule `fusion._dist_ft`) for `JOIN_S`; the older id survives. So a track
  "joins" an object after being in its gate for a second.
* Continuity: a track keeps its object while it keeps being reported, unless
  in one step it jumps more than `JUMP_FT` away from where the object was
  *and* away from the other members seen in that step; it then splits off
  into a new object.
* An object with no sighting for `HOLD_S` ends. Members unseen for that long
  are dropped from a still-live object.
* Two tracks of the same camera seen at the same time never share an object;
  different labels never merge; an unknown label never merges.

Pure and deterministic: no I/O, no clock. Memory is bounded: ended objects
are handed back by `update` and forgotten, history is capped.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from marcellus.push import fusion
from marcellus.push.fusion import TrackPos

#: Two objects must stay within the gate this long before they merge.
JOIN_S = 1.0
#: An object (or member) unseen this long is over.
HOLD_S = 4.0
#: One-step jump (feet) that splits a member off from an object whose other
#: members disagree.
JUMP_FT = 7.0
#: Same-camera members seen within this window count as simultaneous.
SIMULTANEOUS_S = 1.0
#: History points kept per object (1 h at the 0.5 s grid).
HISTORY_MAX = 7200

#: (t, site_x_ft, site_y_ft, z_ft or None, number of cameras seeing it)
HistoryPoint = tuple[float, float, float, float | None, int]


@dataclass
class Member:
    camera: str
    track_id: str
    pos: TrackPos
    first_seen: float
    last_seen: float

    @property
    def key(self) -> tuple[str, str]:
        return (self.camera, self.track_id)


@dataclass
class FusedObject:
    id: str
    label: str | None
    start: float
    last_seen: float
    #: Map coords (layout unit space) of the current position.
    x: float = 0.0
    y: float = 0.0
    #: Site feet when every member that fixed the position had them.
    site_ft: tuple[float, float] | None = None
    z_ft: float | None = None
    forward_ft: float = 1.0
    members: dict[tuple[str, str], Member] = field(default_factory=dict)
    #: Every track that ever belonged to the object (until it split off).
    track_keys: set[tuple[str, str]] = field(default_factory=set)
    cams: set[str] = field(default_factory=set)
    history: deque[HistoryPoint] = field(default_factory=lambda: deque(maxlen=HISTORY_MAX))
    seq: int = 0
    #: Keys sighted in the current step.
    _seen: set[tuple[str, str]] = field(default_factory=set, repr=False)

    def live_members(self) -> list[Member]:
        """Members sighted in the most recent step."""
        return [m for k, m in self.members.items() if k in self._seen]

    def as_trackpos(self) -> TrackPos:
        """The object's position dressed as a track, for gate arithmetic."""
        ms = self.live_members() or list(self.members.values())
        packed = bool(ms) and all(m.pos.placed_by == "site_pack" for m in ms)
        return TrackPos(
            camera="", track_id=self.id, label=self.label, x=self.x, y=self.y,
            forward_ft=self.forward_ft, stationary=False, age_s=0.0,
            placed_by="site_pack" if packed else "flat", z_ft=self.z_ft,
            site_ft=self.site_ft,
        )

    def rep(self) -> Member | None:
        """Nearest-camera live member: the one that sets the object's gate."""
        ms = self.live_members() or list(self.members.values())
        return min(ms, key=lambda m: m.pos.forward_ft) if ms else None


_Fused = tuple[float, float, tuple[float, float] | None, float | None, float]


def _fuse(positions: list[TrackPos]) -> _Fused:
    """Inverse-range weighted mean of `positions` -> (x, y, site_ft, z, range)."""
    weights = [1.0 / max(1.0, p.forward_ft) for p in positions]
    total = sum(weights)
    x = sum(p.x * w for p, w in zip(positions, weights, strict=True)) / total
    y = sum(p.y * w for p, w in zip(positions, weights, strict=True)) / total
    sites = [
        (p.site_ft, w) for p, w in zip(positions, weights, strict=True)
        if p.site_ft is not None
    ]
    site: tuple[float, float] | None = None
    if len(sites) == len(positions):
        site = (
            sum(s[0] * w for s, w in sites) / total,
            sum(s[1] * w for s, w in sites) / total,
        )
    zs = [(p.z_ft, w) for p, w in zip(positions, weights, strict=True) if p.z_ft is not None]
    z = sum(v * w for v, w in zs) / sum(w for _, w in zs) if zs else None
    rng = sum(p.forward_ft * w for p, w in zip(positions, weights, strict=True)) / total
    return x, y, site, z, rng


class ObjectTracker:
    """Incremental fused-object tracker. See the module docstring."""

    def __init__(self, *, scale_ft: float = 1.0, aspect_h_over_w: float = 1.0) -> None:
        self.scale_ft = scale_ft
        self.aspect = aspect_h_over_w
        self._objects: dict[str, FusedObject] = {}
        self._assign: dict[tuple[str, str], str] = {}
        #: (older id, younger id) -> time they first sat within the gate.
        self._near_since: dict[tuple[str, str], float] = {}
        self._next = 1
        self.last_t: float | None = None

    # ---- public ---------------------------------------------------------

    def set_scale(self, scale_ft: float, aspect_h_over_w: float) -> None:
        """Map scale used for distances between tracks without site feet."""
        self.scale_ft = scale_ft if scale_ft and scale_ft > 0 else 1.0
        self.aspect = aspect_h_over_w if aspect_h_over_w and aspect_h_over_w > 0 else 1.0

    @property
    def objects(self) -> list[FusedObject]:
        """Live objects, oldest first."""
        return sorted(self._objects.values(), key=lambda o: o.seq)

    def object_of(self, camera: str, track_id: str) -> FusedObject | None:
        oid = self._assign.get((camera, track_id))
        return self._objects.get(oid) if oid else None

    def update(self, t: float, positions: list[TrackPos]) -> list[FusedObject]:
        """Advance to time `t` with the tracks seen at `t`; returns the
        objects that ended on this step (they are then forgotten)."""
        self.last_t = t
        seen: dict[tuple[str, str], TrackPos] = {(p.camera, p.track_id): p for p in positions}
        for o in self._objects.values():
            o._seen = set()

        prev_pos = {oid: (o.x, o.y, o.site_ft) for oid, o in self._objects.items()}
        for key, p in seen.items():
            owner = self.object_of(*key)
            if owner is None:
                self._assign.pop(key, None)
                continue
            m = owner.members.get(key)
            if m is None:
                owner.members[key] = Member(key[0], key[1], p, t, t)
            else:
                m.pos, m.last_seen = p, t
            owner._seen.add(key)
        self._split_jumpers(t, seen, prev_pos)
        for key, p in seen.items():
            if self.object_of(*key) is None:
                self._spawn(t, p)
        for obj in self._objects.values():
            self._refresh(t, obj)
        self._merge_pass(t)
        self._split_same_camera(t)
        return self._expire(t)

    def flush(self) -> list[FusedObject]:
        """End every live object (call after the last step)."""
        out = self.objects
        self._objects.clear()
        self._assign.clear()
        self._near_since.clear()
        return out

    # ---- internals ------------------------------------------------------

    def _spawn(self, t: float, p: TrackPos) -> FusedObject:
        oid = f"o{self._next}"
        obj = FusedObject(id=oid, label=p.label, start=t, last_seen=t, seq=self._next)
        self._next += 1
        key = (p.camera, p.track_id)
        obj.members[key] = Member(p.camera, p.track_id, p, t, t)
        obj._seen.add(key)
        obj.track_keys.add(key)
        self._objects[oid] = obj
        self._assign[key] = oid
        return obj

    def _dist(self, a: TrackPos, b: TrackPos) -> float:
        return fusion._dist_ft(a, b, self.scale_ft, self.aspect)

    def _refresh(self, t: float, obj: FusedObject) -> None:
        """Recompute position/history from members sighted this step."""
        live = obj.live_members()
        if not live:
            return
        obj.x, obj.y, obj.site_ft, obj.z_ft, obj.forward_ft = _fuse([m.pos for m in live])
        obj.last_seen = t
        obj.cams.update(m.camera for m in live)
        if obj.site_ft is not None:
            if obj.history and obj.history[-1][0] == t:
                obj.history.pop()
            obj.history.append((
                t, obj.site_ft[0], obj.site_ft[1], obj.z_ft,
                len({m.camera for m in live}),
            ))

    def _split_off(self, t: float, obj: FusedObject, m: Member) -> None:
        """Move one member into a fresh object of its own."""
        key = m.key
        del obj.members[key]
        obj._seen.discard(key)
        obj.track_keys.discard(key)
        new = self._spawn(t, m.pos)
        new.members[key].first_seen = m.first_seen
        new.label = obj.label
        self._refresh(t, new)

    def _split_jumpers(
        self, t: float, seen: dict[tuple[str, str], TrackPos],
        prev_pos: dict[str, tuple[float, float, tuple[float, float] | None]],
    ) -> None:
        for obj in list(self._objects.values()):
            live = obj.live_members()
            if len(live) < 2 or obj.id not in prev_pos:
                continue
            px, py, psite = prev_pos[obj.id]
            before = TrackPos(
                camera="", track_id="", label=obj.label, x=px, y=py,
                forward_ft=obj.forward_ft, stationary=False, age_s=0.0, site_ft=psite,
            )
            worst: tuple[float, Member] | None = None
            for m in live:
                if m.first_seen >= t:
                    continue  # joined this step: no jump to speak of
                others = [o.pos for o in live if o is not m]
                ox, oy, osite, _, orng = _fuse(others)
                centroid = TrackPos(
                    camera="", track_id="", label=obj.label, x=ox, y=oy, forward_ft=orng,
                    stationary=False, age_s=0.0, site_ft=osite,
                )
                from_obj = self._dist(m.pos, before)
                jumped = from_obj > JUMP_FT and self._dist(m.pos, centroid) > JUMP_FT
                if jumped and (worst is None or from_obj > worst[0]):
                    worst = (from_obj, m)
            if worst is not None:
                self._split_off(t, obj, worst[1])

    def _gate(self, a: FusedObject, b: FusedObject) -> bool:
        ra, rb = a.rep(), b.rep()
        if ra is None or rb is None:
            return False
        return self._dist(a.as_trackpos(), b.as_trackpos()) <= fusion.merge_threshold_ft(
            ra.pos, rb.pos,
        )

    @staticmethod
    def _clash(a: FusedObject, b: FusedObject, t: float) -> bool:
        """Same camera seen at the same time on both sides."""
        recent_a = {m.camera for m in a.members.values() if t - m.last_seen < SIMULTANEOUS_S}
        recent_b = {m.camera for m in b.members.values() if t - m.last_seen < SIMULTANEOUS_S}
        return bool(recent_a & recent_b)

    def _merge_pass(self, t: float) -> None:
        objs = self.objects
        near: set[tuple[str, str]] = set()
        for i, a in enumerate(objs):
            for b in objs[i + 1:]:
                if a.label is None or a.label != b.label:
                    continue
                if not a._seen or not b._seen or self._clash(a, b, t):
                    continue
                if self._gate(a, b):
                    near.add((a.id, b.id))
        self._near_since = {k: self._near_since.get(k, t) for k in near}
        for key in sorted(near, key=lambda k: self._near_since[k]):
            aid, bid = key
            oa, ob = self._objects.get(aid), self._objects.get(bid)
            since = self._near_since.get(key)
            if oa is None or ob is None or since is None or t - since < JOIN_S:
                continue
            if self._clash(oa, ob, t) or not self._gate(oa, ob):
                continue
            self._absorb(t, oa, ob)

    def _absorb(self, t: float, keep: FusedObject, gone: FusedObject) -> None:
        keep.members.update(gone.members)
        keep._seen |= gone._seen
        keep.track_keys |= gone.track_keys
        keep.cams |= gone.cams
        keep.start = min(keep.start, gone.start)
        for key in gone.members:
            self._assign[key] = keep.id
        del self._objects[gone.id]
        self._near_since = {
            k: v for k, v in self._near_since.items() if gone.id not in k and keep.id not in k
        }
        # Re-fuse the current position over the union (replaces this step's
        # history point; the absorbed object's own history is dropped).
        self._refresh(t, keep)

    def _split_same_camera(self, t: float) -> None:
        """A revived track must not sit beside a same-camera one."""
        for obj in list(self._objects.values()):
            by_cam: dict[str, list[Member]] = {}
            for m in obj.live_members():
                by_cam.setdefault(m.camera, []).append(m)
            for ms in by_cam.values():
                for extra in sorted(ms, key=lambda m: (m.first_seen, m.track_id))[1:]:
                    self._split_off(t, obj, extra)
            self._refresh(t, obj)

    def _expire(self, t: float) -> list[FusedObject]:
        ended: list[FusedObject] = []
        for obj in list(self._objects.values()):
            if t - obj.last_seen >= HOLD_S:
                ended.append(obj)
                for key in obj.members:
                    if self._assign.get(key) == obj.id:
                        del self._assign[key]
                del self._objects[obj.id]
                continue
            for key in [k for k, m in obj.members.items() if t - m.last_seen >= HOLD_S]:
                del obj.members[key]
                if self._assign.get(key) == obj.id:
                    del self._assign[key]
        gone = {o.id for o in ended}
        if gone:
            self._near_since = {
                k: v for k, v in self._near_since.items() if not (set(k) & gone)
            }
        ended.sort(key=lambda o: o.seq)
        return ended
