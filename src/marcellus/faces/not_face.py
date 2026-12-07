""""Not a person": train junk the face detector keeps finding out of People.

SCRFD finds face-shaped things that are not faces -- a parked car's wheel,
gravel, a bush -- and ArcFace embeds the same kind of junk close together, so
it piles up into identities of its own (2026-12-06: cluster #181 was 22
sightings of the same wheels; its sightings sat 0.20-0.31 apart while the
nearest of 544 named sightings was 0.37 away).

A person marks such a cluster. From then on:

* its live sightings' event embeddings are the **reject examples**;
* `faces/enrich.py` drops every detected face within
  `face_enrich.not_face_threshold` of any example, before ranking -- so a real
  person standing by the car is still identified from their own face, and an
  event with nothing else records `status='not_face'`;
* the cluster is hidden from every People surface, never matched or merged
  into, and never reaped (that would forget the examples).

Marking also re-checks the cluster's own sightings. A sighting with no other
example within `KEEP_AS_EXAMPLE` (its own cluster's or an earlier marked
cluster's) is probably a real face that was swept in at the loose
cluster_threshold, so it is re-matched among the person clusters instead of
becoming an example. Unmarking just clears the flag.

Pure Python like the rest of the decision code: CI runs without numpy.
"""

from __future__ import annotations

import math
import sqlite3
import time
from array import array
from dataclasses import dataclass, field
from typing import Any

#: A sighting of a cluster being marked stays as a reject example only when
#: another example is at least this close. The wheel cluster's own sightings
#: were 0.20-0.40 from their nearest neighbour bar one real face at 0.51.
#: This is face_enrich.match_threshold's default: "same thing" for naming.
KEEP_AS_EXAMPLE = 0.45

#: At most this many at-risk sighting ids go on the wire.
AT_RISK_SHOWN = 20


def _unit(blob: bytes) -> list[float]:
    vec = array("f")
    vec.frombytes(blob)
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec] if norm else list(vec)


def _distance(a: list[float], b: list[float]) -> float:
    """Cosine distance of two unit vectors."""
    return 1.0 - sum(x * y for x, y in zip(a, b, strict=False))


def nearest(embedding: list[float], examples: list[list[float]]) -> float:
    """Distance from `embedding` (any norm) to the closest example; inf with none."""
    norm = math.sqrt(sum(v * v for v in embedding))
    if not examples or not norm:
        return math.inf
    unit = [v / norm for v in embedding]
    return min(_distance(unit, ex) for ex in examples)


def is_rejected(embedding: list[float], examples: list[list[float]], threshold: float) -> bool:
    return nearest(embedding, examples) <= threshold


def load_rejects(
    conn: sqlite3.Connection, *, exclude_cluster: int | None = None
) -> list[list[float]]:
    """Unit event embeddings of every live sighting in a marked cluster."""
    return [
        _unit(r["embedding"])
        for r in conn.execute(
            "SELECT e.embedding FROM face_enrichments e "
            "  JOIN face_clusters c ON c.cluster_id = e.cluster_id "
            " WHERE c.not_face_at IS NOT NULL AND e.excluded_at IS NULL "
            "   AND e.embedding IS NOT NULL AND c.cluster_id IS NOT ?",
            (exclude_cluster,),
        )
    ]


class NamedCluster(Exception):
    """A named identity is a person by definition; unname it first."""


@dataclass
class MarkPlan:
    cluster_id: int
    #: Sightings that become reject examples.
    examples: list[str] = field(default_factory=list)
    #: Sightings that look like a real face swept in: re-matched on apply.
    rehome: list[str] = field(default_factory=list)
    #: Live sightings of OTHER, person clusters within the threshold of the
    #: new example set -- the faces this mark would start dropping. Non-zero
    #: means the cluster holds real people too (a catch-all of poor faces):
    #: detach them first.
    person_sightings_at_risk: int = 0
    #: Named people among those, by cluster id (names never leave this module
    #: through the log).
    named_at_risk: list[int] = field(default_factory=list)
    #: The at-risk sightings themselves, closest first, so a UI can show them.
    at_risk_event_ids: list[str] = field(default_factory=list)

    def wire(self) -> dict[str, Any]:
        return {
            "person_id": self.cluster_id,
            "examples": len(self.examples),
            "rehome": len(self.rehome),
            "person_sightings_at_risk": self.person_sightings_at_risk,
            "named_at_risk": len(self.named_at_risk),
            "at_risk_event_ids": self.at_risk_event_ids[:AT_RISK_SHOWN],
        }


def plan(conn: sqlite3.Connection, cluster_id: int, *, threshold: float) -> MarkPlan:
    """What marking `cluster_id` would do. Raises LookupError / NamedCluster."""
    row = conn.execute(
        "SELECT name FROM face_clusters WHERE cluster_id = ?", (cluster_id,)
    ).fetchone()
    if row is None:
        raise LookupError(cluster_id)
    if row["name"]:
        raise NamedCluster()
    own = [
        (str(r["event_id"]), _unit(r["embedding"]))
        for r in conn.execute(
            "SELECT event_id, embedding FROM face_enrichments "
            "WHERE cluster_id = ? AND excluded_at IS NULL AND embedding IS NOT NULL "
            "ORDER BY event_start_ts",
            (cluster_id,),
        )
    ]
    earlier = load_rejects(conn, exclude_cluster=cluster_id)
    out = MarkPlan(cluster_id=cluster_id)
    kept: list[list[float]] = []
    for i, (event_id, emb) in enumerate(own):
        others = [e for j, (_, e) in enumerate(own) if j != i] + earlier
        # A lone sighting has nothing to be compared with: the person who
        # marked it looked at it, so it stands.
        if len(own) == 1 or (others and min(_distance(emb, o) for o in others) <= KEEP_AS_EXAMPLE):
            out.examples.append(event_id)
            kept.append(emb)
        else:
            out.rehome.append(event_id)
    if kept:
        named: set[int] = set()
        risky: list[tuple[float, str]] = []
        for r in conn.execute(
            "SELECT e.event_id, e.cluster_id, c.name, e.embedding FROM face_enrichments e "
            "  JOIN face_clusters c ON c.cluster_id = e.cluster_id "
            " WHERE c.not_face_at IS NULL AND c.cluster_id != ? "
            "   AND e.excluded_at IS NULL AND e.embedding IS NOT NULL",
            (cluster_id,),
        ):
            emb = _unit(r["embedding"])
            dist = min(_distance(emb, k) for k in kept)
            if dist <= threshold:
                out.person_sightings_at_risk += 1
                risky.append((dist, str(r["event_id"])))
                if r["name"]:
                    named.add(int(r["cluster_id"]))
        out.named_at_risk = sorted(named)
        out.at_risk_event_ids = [e for _, e in sorted(risky)]
    return out


@dataclass
class MarkResult:
    plan: MarkPlan
    #: (event_id, name) for re-homed sightings that matched a NAMED person:
    #: the caller writes those sub_labels to Frigate after committing.
    labels: list[tuple[str, str]] = field(default_factory=list)


def mark(
    conn: sqlite3.Connection, cluster_id: int, *, cfg: Any, now: float | None = None
) -> MarkResult:
    """Mark `cluster_id` not-a-person and re-home its stray real faces.
    The caller commits and writes `labels` to Frigate."""
    from marcellus.faces import enrich  # enrich imports this module

    p = plan(conn, cluster_id, threshold=cfg.not_face_threshold)
    conn.execute(
        "UPDATE face_clusters SET not_face_at = COALESCE(not_face_at, ?), followed_at = NULL "
        "WHERE cluster_id = ?",
        (time.time() if now is None else now, cluster_id),
    )
    result = MarkResult(plan=p)
    for event_id in p.rehome:
        r = conn.execute(
            "SELECT embedding, event_start_ts FROM face_enrichments WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        emb = enrich.unpack_embedding(r["embedding"])
        new_id, name, dist = enrich.match_or_cluster(
            conn, emb, cfg=cfg, seen_ts=float(r["event_start_ts"])
        )
        conn.execute(
            "UPDATE face_enrichments SET cluster_id = ?, distance = ? WHERE event_id = ?",
            (new_id, dist, event_id),
        )
        if name is not None:
            result.labels.append((event_id, name))
    enrich.rebuild_centroid(conn, cluster_id)
    return result


def unmark(conn: sqlite3.Connection, cluster_id: int) -> bool:
    """Clear the mark; False when there was no such marked cluster.
    Sightings re-homed by `mark` stay where they went."""
    cur = conn.execute(
        "UPDATE face_clusters SET not_face_at = NULL "
        "WHERE cluster_id = ? AND not_face_at IS NOT NULL",
        (cluster_id,),
    )
    return bool(cur.rowcount)


def marked(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Every marked cluster, newest mark first: id, when, and example count."""
    return [
        {
            "person_id": int(r["cluster_id"]),
            "marked_at": float(r["not_face_at"]),
            "examples": int(r["n"]),
            "avatar_event_id": r["avatar"],
        }
        for r in conn.execute(
            "SELECT c.cluster_id, c.not_face_at, "
            "       (SELECT COUNT(*) FROM face_enrichments e WHERE e.cluster_id = c.cluster_id "
            "         AND e.excluded_at IS NULL AND e.embedding IS NOT NULL) AS n, "
            "       (SELECT e.event_id FROM face_enrichments e JOIN face_crops f "
            "           ON f.event_id = e.event_id AND f.rank = 0 AND f.crop_path IS NOT NULL "
            "         WHERE e.cluster_id = c.cluster_id AND e.excluded_at IS NULL "
            "         ORDER BY e.best_quality DESC LIMIT 1) AS avatar "
            "  FROM face_clusters c WHERE c.not_face_at IS NOT NULL "
            " ORDER BY c.not_face_at DESC"
        )
    ]
