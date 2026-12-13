"""Encounters geometry "shadow mode": the pure verdict logic.

Given one membership (atom A joined encounter E for reason R), the earlier
members of E, the members of other encounters that were open around then,
and a replay of the site model (`push/site_replay.py`), say what geometry
would have said about the link. Nothing here reads a DB or the clock, and
nothing it returns changes a link (docs: the encounters doc, "Geometry").

Verdicts
--------
agree                   a track of A shares a fused object with a track of an
                        earlier member.
contradict_concurrent   a track of A and a track of an earlier member were
                        placed at the same time for at least CONCURRENT_S and
                        never came within the fusion gate: two places at once.
contradict_speed        no real overlap, but getting from the earlier member's
                        position to A's would need more than the family's top
                        speed (people, animals; other families give no_data).
plausible               nothing rules it out (within the gate but not fused,
                        or a walkable hand-off).
no_data                 one side has no ok placements, or the family has no
                        speed limit and nothing else decides.
missed_link             (founders, reason "new") a track of A shares a fused
                        object with a member of another encounter open then.
none                    (founders) nothing found.

When several track pairs are compared the best one wins, in the order
agree > plausible > contradict_concurrent > contradict_speed > no_data: the
verdict is "contradict" only when every comparable pair is. A review segment
can hold several people and A may only continue one of them.

`first_evidence_s` is computed by re-judging on prefixes of A's data at 1 s
steps (capped at FIRST_EVIDENCE_CAP_S): only A's own placed points are cut
at atom_start + s; the earlier members and the object assignment come from
the one full replay. `agree` and `missed_link` additionally need A and the
other track to have sat inside the gate together for JOIN_S (the tracker's
own join time) within the prefix. The value is therefore an estimate of how
early a live decision could have been made, not a re-run of the tracker.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from marcellus.encounters.linker import family_of
from marcellus.push import fusion
from marcellus.push.fusion import TrackPos
from marcellus.push.site_replay import STEP_S, Placed, ReplayResult, ReplayTrack, sample

#: Placed at once for at least this long, never in the gate: two things.
CONCURRENT_S = 1.0
#: Fastest plausible hand-off (ft/s) by label family; others get no_data.
MAX_SPEED_FT_S: dict[str, float] = {"person": 15.0, "animal": 25.0}
#: Same-gate time before the live tracker would have fused two tracks.
JOIN_S = 1.0
#: Prefix re-judging stops this long after the atom's start.
FIRST_EVIDENCE_CAP_S = 300.0
FIRST_EVIDENCE_STEP_S = 1.0

VERDICTS = (
    "agree", "contradict_concurrent", "contradict_speed", "plausible",
    "no_data", "missed_link", "none",
)
FOUNDER_REASON = "new"
_RANK = {
    "agree": 0, "plausible": 1, "contradict_concurrent": 2, "contradict_speed": 3, "no_data": 4,
}

Gate = Callable[[str, float, str, float], float]


@dataclass(frozen=True)
class GeoMember:
    atom_id: str
    encounter_id: str
    camera: str
    start: float
    end: float | None
    event_ids: tuple[str, ...]
    #: Lead Frigate label (or first label); picks the speed family.
    label: str = ""
    link_reason: str = ""


@dataclass(frozen=True)
class Verdict:
    verdict: str
    detail: dict[str, Any]


def default_gate(cam_a: str, range_a: float, cam_b: str, range_b: float) -> float:
    """The fusion gate (`fusion.merge_threshold_ft`) for two pack placements."""
    a = TrackPos(cam_a, "", None, 0.0, 0.0, range_a, False, 0.0, placed_by="site_pack")
    b = TrackPos(cam_b, "", None, 0.0, 0.0, range_b, False, 0.0, placed_by="site_pack")
    return fusion.merge_threshold_ft(a, b)


@dataclass
class _Pair:
    a: ReplayTrack
    b: ReplayTrack
    #: (t, distance_ft, gate_ft) where both were placed at once, 0.5 s grid.
    samples: list[tuple[float, float, float]]
    shared_object: str | None
    #: Time the in-gate samples first span JOIN_S, else None.
    joined_at: float | None


@dataclass
class _Result:
    kind: str
    sep: float | None = None
    overlap: float | None = None
    speed: float | None = None
    pair: _Pair | None = None


def _make_pair(a: ReplayTrack, b: ReplayTrack, gate: Gate) -> _Pair:
    lo = max(a.times[0], b.times[0])
    hi = min(a.times[-1], b.times[-1]) + STEP_S  # tails are held a moment
    samples: list[tuple[float, float, float]] = []
    k = 0
    while lo + k * STEP_S <= hi:
        g = lo + k * STEP_S
        k += 1
        pa, pb = sample(a.points, a.times, g), sample(b.points, b.times, g)
        if pa is None or pb is None:
            continue
        samples.append((
            g, math.hypot(pa[1] - pb[1], pa[2] - pb[2]), gate(a.camera, pa[4], b.camera, pb[4]),
        ))
    first_in: float | None = None
    joined: float | None = None
    for t, d, gt in samples:
        if d <= gt:
            first_in = t if first_in is None else first_in
            if joined is None and t - first_in >= JOIN_S:
                joined = t
        else:
            first_in = None
    shared = a.object_id if a.object_id is not None and a.object_id == b.object_id else None
    return _Pair(a, b, samples, shared, joined)


def _nearest_in_time(a_pts: Sequence[Placed], b_pts: Sequence[Placed]) -> tuple[Placed, Placed]:
    """The pair of points (one per side) closest in time."""
    if b_pts[-1][0] <= a_pts[0][0]:
        return a_pts[0], b_pts[-1]
    if a_pts[-1][0] <= b_pts[0][0]:
        return a_pts[-1], b_pts[0]
    best = (a_pts[0], b_pts[0])
    best_dt = math.inf
    for pa in a_pts:
        for pb in b_pts:
            dt = abs(pa[0] - pb[0])
            if dt < best_dt:
                best, best_dt = (pa, pb), dt
    return best


def _classify(
    pair: _Pair, limit: float, family: str, gate: Gate,
) -> _Result:
    """One track pair, with A's data cut at `limit`."""
    a_pts = [p for p in pair.a.points if p[0] <= limit]
    if not a_pts:
        return _Result("no_data", pair=pair)
    samples = [s for s in pair.samples if s[0] <= limit]
    if pair.shared_object is not None:
        joined = pair.joined_at
        if (joined is not None and joined <= limit) or (
            joined is None and limit >= pair.a.times[-1]
        ):
            sep = min((s[1] for s in samples), default=None)
            return _Result("agree", sep=sep, pair=pair)
    if len(samples) >= 2 and samples[-1][0] - samples[0][0] >= CONCURRENT_S:
        sep = min(s[1] for s in samples)
        overlap = samples[-1][0] - samples[0][0]
        if any(d <= g for _, d, g in samples):
            return _Result("plausible", sep=sep, overlap=overlap, pair=pair)
        return _Result("contradict_concurrent", sep=sep, overlap=overlap, pair=pair)
    pa, pb = _nearest_in_time(a_pts, pair.b.points)
    dist = math.hypot(pa[1] - pb[1], pa[2] - pb[2])
    dt = max(abs(pa[0] - pb[0]), STEP_S)
    speed = dist / dt
    if dist <= gate(pair.a.camera, pa[4], pair.b.camera, pb[4]):
        return _Result("plausible", sep=dist, speed=speed, pair=pair)
    top = MAX_SPEED_FT_S.get(family)
    if top is None:
        return _Result("no_data", sep=dist, speed=speed, pair=pair)
    if speed > top:
        return _Result("contradict_speed", sep=dist, speed=speed, pair=pair)
    return _Result("plausible", sep=dist, speed=speed, pair=pair)


def _best(results: list[_Result]) -> _Result | None:
    if not results:
        return None
    # Tie-break: the closest pair (smallest separation) is the most telling.
    return min(results, key=lambda r: (_RANK[r.kind], r.sep if r.sep is not None else 1e9))


def _tracks_for(replay: ReplayResult, event_ids: Sequence[str]) -> list[ReplayTrack]:
    wanted = set(event_ids)
    return [t for t in replay.tracks if t.track_id in wanted and t.points]


def _family(member: GeoMember, tracks: Sequence[ReplayTrack]) -> str:
    label = member.label or next((t.label for t in tracks if t.label), "")
    return family_of(label) if label else ""


def judge(
    member: GeoMember,
    earlier_members: Sequence[GeoMember],
    other_open_encounter_members: Sequence[GeoMember],
    replay: ReplayResult,
    *,
    gate: Gate = default_gate,
) -> Verdict:
    a_tracks = _tracks_for(replay, member.event_ids)
    founder = member.link_reason == FOUNDER_REASON
    compare = list(other_open_encounter_members) if founder else list(earlier_members)
    b_tracks: list[tuple[GeoMember, ReplayTrack]] = []
    seen: set[tuple[str, str]] = set()
    for m in compare:
        for t in _tracks_for(replay, m.event_ids):
            key = (t.camera, t.track_id)
            if key in seen or t.track_id in member.event_ids:
                continue
            seen.add(key)
            b_tracks.append((m, t))

    base: dict[str, Any] = {
        "encounter_id": member.encounter_id,
        "atom_id": member.atom_id,
        "link_reason": member.link_reason,
    }
    if not a_tracks:
        return Verdict("none" if founder else "no_data", {**base, "first_evidence_s": None})
    if founder and not b_tracks:
        return Verdict("none", {**base, "first_evidence_s": None})
    if not founder and not b_tracks:
        # A linked member with nothing earlier to compare against (the
        # encounter's recorded order can put its founder after it) is
        # "no_data", not "none": "none" is reserved for founders.
        detail = {**base, "first_evidence_s": None}
        if not compare:
            detail["note"] = "no earlier member to compare"
        return Verdict("no_data", detail)

    pairs = [(m, _make_pair(a, b, gate)) for a in a_tracks for m, b in b_tracks]
    family = _family(member, a_tracks)
    a_end = max(t.times[-1] for t in a_tracks)

    if founder:
        shared = [(m, p) for m, p in pairs if p.shared_object is not None]
        if not shared:
            return Verdict("none", {**base, "first_evidence_s": None})
        times = [p.joined_at if p.joined_at is not None else a_end for _, p in shared]
        fe_missed = _r(max(0.0, min(times) - member.start))
        return Verdict("missed_link", {
            **base,
            "other_encounter_ids": sorted({m.encounter_id for m, _ in shared}),
            "other_atom_ids": sorted({m.atom_id for m, _ in shared}),
            "object_ids": sorted({p.shared_object for _, p in shared if p.shared_object}),
            "min_separation_ft": _r(
                min((s[1] for _, p in shared for s in p.samples), default=None)
            ),
            "overlap_s": None, "implied_speed_ft_s": None,
            "cameras": sorted({p.a.camera for _, p in shared} | {p.b.camera for _, p in shared}),
            "first_evidence_s": fe_missed,
        })

    def at(limit: float) -> _Result | None:
        return _best([_classify(p, limit, family, gate) for _, p in pairs])

    final = at(a_end)
    assert final is not None and final.pair is not None
    verdict = final.kind

    fe: float | None = None
    if verdict != "no_data":
        cap = min(a_end - member.start, FIRST_EVIDENCE_CAP_S)
        s = 0.0
        while s <= cap:
            r = at(member.start + s)
            if r is not None and r.kind == verdict:
                fe = s
                break
            s += FIRST_EVIDENCE_STEP_S
        if fe is None:
            fe = max(0.0, a_end - member.start)
    pair = final.pair
    earlier_atom = next(m.atom_id for m, p in pairs if p is pair)
    detail = {
        **base,
        "earlier_atom_id": earlier_atom,
        "object_ids": sorted({o for o in (pair.a.object_id, pair.b.object_id) if o}),
        "min_separation_ft": _r(final.sep),
        "overlap_s": _r(final.overlap if final.overlap is not None else 0.0),
        "implied_speed_ft_s": _r(final.speed),
        "cameras": sorted({pair.a.camera, pair.b.camera}),
        "first_evidence_s": _r(fe),
    }
    return Verdict(verdict, detail)


def _r(v: float | None) -> float | None:
    return None if v is None else round(v, 1)


def phrase(verdict: str, detail: dict[str, Any]) -> str:
    """Short text for the member "why" column."""
    if verdict == "agree":
        objs = detail.get("object_ids") or []
        return f"geometry: agrees (object {objs[0]})" if objs else "geometry: agrees"
    if verdict == "contradict_concurrent":
        sep = detail.get("min_separation_ft")
        return f"geometry: two places at once, {sep:.0f} ft apart" if sep is not None \
            else "geometry: two places at once"
    if verdict == "contradict_speed":
        sp = detail.get("implied_speed_ft_s")
        return f"geometry: too far to walk ({sp:.0f} ft/s)" if sp is not None \
            else "geometry: too far to walk"
    if verdict == "plausible":
        return "geometry: plausible hand-off"
    if verdict == "no_data":
        return "geometry: no placements to judge"
    if verdict == "missed_link":
        others = detail.get("other_encounter_ids") or []
        return f"geometry: probably the same as encounter {others[0][:8]}" if others \
            else "geometry: probably the same as another encounter"
    return "geometry: nothing to compare"
