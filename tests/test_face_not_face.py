""""Not a person" (faces/not_face.py): marking junk identities, the reject
filter in process_event, and the /v1 and /enrich routes."""

# The `world`/`client`/`labels` fixtures are imported from test_people_routes.
# ruff: noqa: F811

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from marcellus.config import FaceEnrichSection
from marcellus.faces import enrich, not_face
from tests.test_face_enrich_routes import _cand, _joined, _StubClient
from tests.test_people_routes import NOW, World, client, labels, world  # noqa: F401


def _at(deg: float) -> list[float]:
    """Unit 2-D vector at `deg` degrees: cosine distance between two is 1 - cos(angle)."""
    r = math.radians(deg)
    return [math.cos(r), math.sin(r)]


# Wheels around 90 deg, a person at 0 deg. 1 - cos(20 deg) = 0.06, so the wheels
# are tight; 1 - cos(90 deg) = 1, so the person is far from all of them.
WHEEL = [_at(88), _at(90), _at(92), _at(95)]
PERSON = _at(0)


def _wheels(world: World, cid: int = 181) -> list[str]:
    world.cluster(cid, vec=_at(90))
    return [world.sight(cid, NOW - 3600 * (i + 1), vec=v, crop=True) for i, v in enumerate(WHEEL)]


# --------------------------------------------------------------------------
# plan / mark / unmark
# --------------------------------------------------------------------------


def test_plan_keeps_tight_sightings_and_rehomes_a_swept_in_face(world: World) -> None:
    ids = _wheels(world)
    stray = world.sight(181, NOW - 60, vec=_at(20))  # a real face at the loose threshold
    c = world.conn()
    try:
        p = not_face.plan(c, 181, threshold=0.33)
    finally:
        c.close()
    assert sorted(p.examples) == sorted(ids)
    assert p.rehome == [stray]
    assert p.person_sightings_at_risk == 0


def test_plan_warns_when_people_look_like_the_examples(world: World) -> None:
    _wheels(world)
    world.cluster(7, name="Pat", vec=_at(91))
    pat = world.sight(7, NOW - 10, vec=_at(91))
    world.cluster(8, vec=PERSON)
    world.sight(8, NOW - 10, vec=PERSON)
    c = world.conn()
    try:
        p = not_face.plan(c, 181, threshold=0.33)
    finally:
        c.close()
    assert p.person_sightings_at_risk == 1
    assert p.named_at_risk == [7]
    assert p.at_risk_event_ids == [pat]
    assert p.wire()["named_at_risk"] == 1


def test_plan_refuses_named_and_missing(world: World) -> None:
    world.cluster(5, name="Pat")
    c = world.conn()
    try:
        with pytest.raises(not_face.NamedCluster):
            not_face.plan(c, 5, threshold=0.33)
        with pytest.raises(LookupError):
            not_face.plan(c, 999, threshold=0.33)
    finally:
        c.close()


def test_mark_rehomes_stray_to_named_person_and_unmark(world: World) -> None:
    _wheels(world)
    world.cluster(7, name="Pat", vec=_at(20))
    world.sight(7, NOW - 10, vec=_at(20))
    stray = world.sight(181, NOW - 60, vec=_at(21))
    cfg = world.settings.face_enrich
    c = world.conn()
    try:
        result = not_face.mark(c, 181, cfg=cfg, now=NOW)
        c.commit()
        assert result.labels == [(stray, "Pat")]
        row = c.execute(
            "SELECT cluster_id FROM face_enrichments WHERE event_id = ?", (stray,)
        ).fetchone()
        assert row["cluster_id"] == 7
        marked = not_face.marked(c)
        assert [m["person_id"] for m in marked] == [181]
        assert marked[0]["examples"] == 4 and marked[0]["avatar_event_id"]
        assert not_face.unmark(c, 181) is True
        assert not_face.unmark(c, 181) is False
    finally:
        c.close()


def test_marked_cluster_is_never_matched_merged_or_reaped(world: World) -> None:
    _wheels(world)
    world.cluster(8, vec=PERSON, last_seen=0.0)
    cfg = world.settings.face_enrich
    c = world.conn()
    try:
        not_face.mark(c, 181, cfg=cfg, now=NOW)
        c.execute("UPDATE face_clusters SET last_seen_at = 0 WHERE cluster_id = 181")
        # A wheel-like embedding no longer joins the marked cluster.
        cid, _, _ = enrich.match_or_cluster(c, _at(90), cfg=cfg, seen_ts=NOW)
        assert cid not in (181, 8)
        with pytest.raises(enrich.NotFaceConflict):
            enrich.merge_clusters(c, 8, 181)
        enrich.reap_stale_clusters(c, cfg=cfg, now=NOW)
        live = {r["cluster_id"] for r in c.execute("SELECT cluster_id FROM face_clusters")}
        assert 181 in live and 8 not in live
    finally:
        c.close()


# --------------------------------------------------------------------------
# The reject filter in process_event
# --------------------------------------------------------------------------


class _TwoFaceEngine:
    """Each frame holds a wheel and (optionally) a real face."""

    def __init__(self, with_person: bool) -> None:
        self.with_person = with_person

    def faces_in_jpeg(
        self, jpeg: bytes, *, frame_ts: float, min_face_area_px: int, min_det_score: float = 0.0
    ) -> list[enrich.DetectedFace]:
        out = [
            enrich.DetectedFace(
                frame_ts=frame_ts, area_px=8000.0, quality=0.95, embedding=_at(91),
                bbox=(0.0, 0.3, 0.05, 0.4), det_score=0.7,
            )
        ]
        if self.with_person:
            out.append(
                enrich.DetectedFace(
                    frame_ts=frame_ts, area_px=8000.0, quality=0.6, embedding=PERSON,
                    bbox=(0.4, 0.1, 0.45, 0.2), det_score=0.9,
                )
            )
        return out


def _seed_marked(conn: Any) -> None:
    conn.execute(
        "INSERT INTO face_clusters (cluster_id, centroid, observation_count, created_at, "
        "last_seen_at, not_face_at) VALUES (181, ?, 2, '', 0, 1.0)",
        (enrich.pack_embedding(_at(90)),),
    )
    for i, v in enumerate(WHEEL):
        conn.execute(
            "INSERT INTO face_enrichments (event_id, camera, event_start_ts, cluster_id, "
            "embedding, best_quality, status, processed_at) "
            "VALUES (?, 'stairway-tight', 0, 181, ?, 0.8, 'enriched', '')",
            (f"w{i}", enrich.pack_embedding(v)),
        )
    conn.execute(
        "INSERT INTO face_clusters (cluster_id, name, centroid, observation_count, created_at, "
        "last_seen_at) VALUES (7, 'Pat', ?, 3, '', 0)",
        (enrich.pack_embedding(PERSON),),
    )
    conn.commit()


@pytest.mark.parametrize("with_person", [True, False])
def test_process_event_drops_wheel_faces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_person: bool
) -> None:
    monkeypatch.setattr(enrich, "_engine", lambda _dir: _TwoFaceEngine(with_person))
    conn = _joined(tmp_path)
    cfg = FaceEnrichSection(cameras=["gate-face"], crops_dir=tmp_path / "crops")
    frigate = _StubClient()
    try:
        _seed_marked(conn)
        status = enrich.process_event(conn, frigate, _cand(), cfg=cfg)  # type: ignore[arg-type]
        row = conn.execute("SELECT * FROM face_enrichments WHERE event_id = 'ev1'").fetchone()
        if with_person:
            # The wheel outranked the person on quality; dropped, the person matches.
            assert status == "enriched" and row["cluster_id"] == 7
            assert [(e, n) for e, n, _ in frigate.sub_labels] == [("ev1", "Pat")]
            bboxes = [r["bbox"] for r in conn.execute("SELECT bbox FROM face_crops")]
            assert bboxes and all(b.startswith("[0.4,") for b in bboxes)
        else:
            assert status == "not_face" and row["cluster_id"] is None
            assert row["faces_found"] > 0
            n = conn.execute("SELECT COUNT(*) FROM face_clusters").fetchone()[0]
            assert n == 2  # no new junk identity
    finally:
        conn.close()


def test_threshold_is_configurable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(enrich, "_engine", lambda _dir: _TwoFaceEngine(False))
    conn = _joined(tmp_path)
    # 0.0001 is tighter than the wheel's 1-degree gap to the nearest example.
    cfg = FaceEnrichSection(
        cameras=["gate-face"], crops_dir=tmp_path / "crops", not_face_threshold=0.0001
    )
    try:
        _seed_marked(conn)
        assert enrich.process_event(conn, _StubClient(), _cand(), cfg=cfg) == "enriched"  # type: ignore[arg-type]
    finally:
        conn.close()


# --------------------------------------------------------------------------
# /v1 routes
# --------------------------------------------------------------------------


def test_v1_preview_mark_list_and_undo(
    world: World, client: TestClient, labels: list[tuple[str, str]]
) -> None:
    _wheels(world)
    world.cluster(8, vec=PERSON)
    world.sight(8, NOW - 5, vec=PERSON)
    assert 181 in [p["id"] for p in client.get("/v1/people").json()["people"]]

    preview = client.get("/v1/people/181/not-face").json()
    assert preview == {
        "person_id": 181, "examples": 4, "rehome": 0,
        "person_sightings_at_risk": 0, "named_at_risk": 0, "at_risk_event_ids": [],
    }
    r = client.post("/v1/people/181/not-face")
    assert r.status_code == 200 and r.json()["plan"]["examples"] == 4
    assert client.post("/v1/people/181/not-face").status_code == 200  # idempotent

    assert [p["id"] for p in client.get("/v1/people").json()["people"]] == [8]
    assert client.get("/v1/people/181").status_code == 404
    listed = client.get("/v1/people/not-face").json()["marked"]
    assert [m["person_id"] for m in listed] == [181]
    assert client.get("/v1/people/181/avatar.jpg").status_code == 200
    # A person can't be merged into the marked identity.
    assert client.post("/v1/people/8/merge", json={"into": 181}).status_code == 404

    assert client.delete("/v1/people/181/not-face").json() == {"ok": True}
    assert client.delete("/v1/people/181/not-face").status_code == 404
    assert 181 in [p["id"] for p in client.get("/v1/people").json()["people"]]


def test_v1_not_face_errors(world: World, client: TestClient) -> None:
    world.cluster(5, name="Pat")
    world.sight(5, NOW - 5)
    r = client.post("/v1/people/5/not-face")
    assert r.status_code == 409 and r.json()["detail"]["error"] == "person_named"
    assert client.get("/v1/people/5/not-face").status_code == 409
    assert client.post("/v1/people/999/not-face").status_code == 404


# --------------------------------------------------------------------------
# /enrich web routes
# --------------------------------------------------------------------------


def test_web_mark_hides_from_page_and_blocks_merge(
    world: World, client: TestClient
) -> None:
    _wheels(world)
    world.cluster(8, vec=PERSON)
    world.sight(8, NOW - 5, vec=PERSON)
    world.sight(8, NOW - 50, vec=PERSON)
    assert client.get("/enrich/clusters/181/not-face.json").json()["examples"] == 4
    assert client.post("/enrich/clusters/181/not-face").json()["ok"] is True

    ids = [c["cluster_id"] for c in client.get("/enrich/clusters.json").json()["clusters"]]
    assert 181 not in ids and 8 in ids
    index = client.get("/enrich/clusters/index.json").json()["clusters"]
    assert 181 not in [c["cluster_id"] for c in index]
    r = client.post("/enrich/clusters/8/merge", json={"into": 181})
    assert r.status_code == 409

    assert client.post("/enrich/clusters/181/not-face/undo").json() == {"ok": True}
    ids = [c["cluster_id"] for c in client.get("/enrich/clusters.json").json()["clusters"]]
    assert 181 in ids
