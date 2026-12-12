"""Geometry shadow mode: evaluator end to end (synthetic pack + capture),
pending selection, off/no-pack no-ops, the summary endpoint and the member
wire field. Synthetic cameras only."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from marcellus import db
from marcellus.config import Settings
from marcellus.encounters import geometry_eval, store
from marcellus.encounters.adjacency import Adjacency
from marcellus.encounters.linker import Atom, LinkDecision
from marcellus.encounters.service import EncounterService
from marcellus.models.wire import EncounterPeopleResponse, GeometrySummaryResponse
from marcellus.push import policy_settings, site_pack
from tests.site_capture import rows as _rows
from tests.site_capture import walk as _walk
from tests.synth_site_pack import write_pack
from tests.test_site_objects import _setup
from tests.test_site_pack import _client


@pytest.fixture(autouse=True)
def _isolated():
    policy_settings.reset_for_tests()
    site_pack.reset_for_tests()
    yield
    policy_settings.reset_for_tests()
    site_pack.reset_for_tests()


def _atom(atom_id: str, cam: str, start: float, end: float, event: str) -> Atom:
    return Atom(
        atom_id=atom_id, camera=cam, start_time=start, end_time=end, labels=("person",),
        event_ids=(event,), severity="alert",
    )


def _seed(settings: Settings, base: float) -> str:
    """One encounter: a1 (founder, cam_a), b1 (same walker, cam_b), c1 (a stranger)."""
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        enc = store.upsert_atom(
            conn, _atom("A1", "cam_a", base + 2, base + 12, "a1"),
            LinkDecision(None, "new", 1.0), base + 12,
        )
        store.upsert_atom(
            conn, _atom("B1", "cam_b", base + 2, base + 12, "b1"),
            LinkDecision(enc, "adjacent", 0.8), base + 13,
        )
        store.upsert_atom(
            conn, _atom("C1", "cam_b", base + 3, base + 12, "c1"),
            LinkDecision(enc, "companion", 0.7), base + 14,
        )
        return enc
    finally:
        conn.close()


def _world(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path, *, pack: bool = True,
    mode: str = "shadow",
) -> tuple[TestClient, Settings, float, str]:
    base = time.time() - 3000.0
    # The capture builder needs a loaded pack to find image points; the app
    # under test then runs with or without one.
    site_pack.configure(True, str(write_pack(tmp_path / "builder-pack.json")))
    walk = _walk(-20.0, -4.0, 0.5, 10, base + 2)
    capture = (
        _rows("cam_a", "a1", "person", walk) + _rows("cam_b", "b1", "person", walk)
        + _rows("cam_b", "c1", "person", _walk(-27.0, 12.0, 0.4, 9, base + 3))
    )
    client = _setup(tmp_path, frigate_db_path, sidecar_db_path, capture, pack=pack)
    settings = client.app.state.settings
    settings.encounters.geometry = mode
    return client, settings, base, _seed(settings, base)


def _rows_by_atom(settings: Settings) -> dict[str, dict[str, Any]]:
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        return {
            r["atom_id"]: r
            for r in (
                dict(x) for x in conn.execute("SELECT * FROM encounter_geometry").fetchall()
            )
        }
    finally:
        conn.close()


def test_evaluator_end_to_end_agree_and_stranger(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    _, settings, _, enc = _world(tmp_path, frigate_db_path, sidecar_db_path)
    service = EncounterService(settings, adjacency=Adjacency(edges=frozenset()))
    assert service.evaluate_geometry() == 3
    got = _rows_by_atom(settings)
    assert got["A1"]["verdict"] == "none"  # founder, nothing else open
    assert got["B1"]["verdict"] == "agree" and got["B1"]["encounter_id"] == enc
    assert got["B1"]["link_reason"] == "adjacent"
    assert got["C1"]["verdict"] == "contradict_concurrent"
    import json

    detail = json.loads(got["C1"]["detail_json"])
    assert detail["min_separation_ft"] > 10 and detail["overlap_s"] >= 1
    assert detail["cameras"] == ["cam_a", "cam_b"] or detail["cameras"] == ["cam_b"]
    assert detail["first_evidence_s"] is not None
    agree = json.loads(got["B1"]["detail_json"])
    assert agree["object_ids"] and agree["first_evidence_s"] >= 0
    # Everything judged: nothing pending, a second pass does nothing.
    assert service.evaluate_geometry() == 0


def test_shadow_off_writes_nothing(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    _, settings, _, _ = _world(tmp_path, frigate_db_path, sidecar_db_path, mode="off")
    service = EncounterService(settings, adjacency=Adjacency(edges=frozenset()))
    assert service.evaluate_geometry() == 0
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        assert geometry_eval.evaluate_pending(conn, settings, time.time()) == 0
    finally:
        conn.close()
    assert _rows_by_atom(settings) == {}


def test_no_pack_writes_nothing(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    _, settings, _, _ = _world(tmp_path, frigate_db_path, sidecar_db_path, pack=False)
    service = EncounterService(settings, adjacency=Adjacency(edges=frozenset()))
    assert service.evaluate_geometry() == 0
    assert _rows_by_atom(settings) == {}


def test_replay_error_is_logged_not_raised_and_not_retried_at_once(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    _, settings, _, _ = _world(tmp_path, frigate_db_path, sidecar_db_path)
    calls: list[float] = []

    def boom(after: float, before: float, paths: list[Path]) -> Any:
        calls.append(after)
        raise RuntimeError("replay broke")

    failed: dict[str, float] = {}
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        now = time.time()
        assert geometry_eval.evaluate_pending(
            conn, settings, now, failed=failed, replay_fn=boom,
        ) == 0
        assert len(calls) == 3 and set(failed) == {"A1", "B1", "C1"}
        geometry_eval.evaluate_pending(conn, settings, now + 1, failed=failed, replay_fn=boom)
        assert len(calls) == 3  # backed off
    finally:
        conn.close()
    assert _rows_by_atom(settings) == {}


def test_pending_selection_and_reevaluation_after_pin(sidecar_db_path: Path) -> None:
    now = 1_000_000.0
    conn = db.open_sidecar(sidecar_db_path)
    try:
        def seed(atom_id: str, ended_ago: float, enc: str | None = None) -> str:
            end = now - ended_ago
            return store.upsert_atom(
                conn, _atom(atom_id, "cam_a", end - 10, end, f"e-{atom_id}"),
                LinkDecision(enc, "new" if enc is None else "adjacent", 0.9), end,
            )

        e1 = seed("ready", 60)
        seed("fresh", 10)            # ended under 30 s ago
        seed("stale", 25 * 3600)     # outside the 24 h window
        e2 = seed("other", 100)
        assert {r["atom_id"] for r in store.pending_geometry(conn, now, 20)} == {"ready", "other"}
        assert [r["atom_id"] for r in store.pending_geometry(conn, now, 1)] == ["ready"]
        for atom_id, enc in (("ready", e1), ("other", e2)):
            store.upsert_geometry(conn, atom_id, enc, "new", "none", {}, now)
        assert store.pending_geometry(conn, now, 20) == []
        # A human pin moves "ready" into the other encounter: its row is stale.
        store.pin_atom(conn, "ready", e2, now)
        assert [r["atom_id"] for r in store.pending_geometry(conn, now, 20)] == ["ready"]
        assert store.geometry_for_encounter(conn, e1) == {}
        store.upsert_geometry(conn, "ready", e2, "pinned", "agree", {}, now + 1)
        assert store.pending_geometry(conn, now, 20) == []
        assert set(store.geometry_for_encounter(conn, e2)) == {"ready", "other"}
    finally:
        conn.close()


def test_prune_drops_geometry_rows_of_removed_members(sidecar_db_path: Path) -> None:
    now = time.time()
    conn = db.open_sidecar(sidecar_db_path)
    try:
        old = now - 40 * 86400
        enc = store.upsert_atom(
            conn, _atom("old", "cam_a", old, old + 5, "e-old"), LinkDecision(None, "new", 1.0), old,
        )
        conn.execute("UPDATE encounters SET sealed_at = ? WHERE id = ?", (old + 10, enc))
        conn.commit()
        store.upsert_geometry(conn, "old", enc, "new", "none", {}, old)
        store.prune(conn, now, 30)
        assert conn.execute("SELECT COUNT(*) FROM encounter_geometry").fetchone()[0] == 0
    finally:
        conn.close()


def _client_with_encounter(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path, mode: str,
) -> tuple[TestClient, Settings, str]:
    client = _client(tmp_path, frigate_db_path, sidecar_db_path, None)
    settings = client.app.state.settings
    settings.encounters.geometry = mode
    return client, settings, _seed(settings, time.time() - 3000.0)


def test_summary_endpoint_counts_and_flags(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    client, settings, enc = _client_with_encounter(
        tmp_path, frigate_db_path, sidecar_db_path, "shadow",
    )
    now = time.time()
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        store.upsert_geometry(conn, "A1", enc, "new", "none", {}, now)
        store.upsert_geometry(conn, "B1", enc, "adjacent", "agree", {"object_ids": ["o1"]}, now)
        store.upsert_geometry(
            conn, "C1", enc, "companion", "contradict_concurrent",
            {"min_separation_ft": 31.2}, now,
        )
        # A stale row (encounter no longer matches) is ignored.
        store.upsert_geometry(conn, "A1", "gone", "new", "missed_link", {}, now)
    finally:
        conn.close()
    r = client.get("/v1/encounters/geometry/summary")
    assert r.status_code == 200, r.text
    body = GeometrySummaryResponse.model_validate(r.json())
    assert body.mode == "shadow" and body.days == 14
    assert {(c.link_reason, c.verdict, c.n) for c in body.counts} == {
        ("adjacent", "agree", 1), ("companion", "contradict_concurrent", 1),
    }
    (flag,) = body.flags
    assert flag.atom_id == "C1" and flag.encounter_id == enc
    assert flag.phrase == "geometry: two places at once, 31 ft apart"
    assert client.get("/v1/encounters/geometry/summary?days=31").status_code == 422
    assert client.get("/v1/encounters/geometry/summary?days=0").status_code == 422
    old = client.get("/v1/encounters/geometry/summary?days=1").json()
    assert old["days"] == 1 and len(old["counts"]) == 2
    # The encounters page shows the section while shadow is on, and links to the encounter.
    html = client.get("/encounters?since=0").text
    assert "Geometry (shadow mode)" in html and f"/encounters/{enc}" in html


def test_page_has_no_geometry_section_when_off(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    client, _, _ = _client_with_encounter(tmp_path, frigate_db_path, sidecar_db_path, "off")
    assert "Geometry (shadow mode)" not in client.get("/encounters?since=0").text
    assert client.get("/v1/encounters/geometry/summary").json()["mode"] == "off"


def test_member_wire_field_only_with_a_row(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
) -> None:
    client, settings, enc = _client_with_encounter(
        tmp_path, frigate_db_path, sidecar_db_path, "shadow",
    )
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        store.upsert_geometry(
            conn, "B1", enc, "adjacent", "agree", {"object_ids": ["o7"]}, time.time(),
        )
        store.upsert_geometry(conn, "C1", "elsewhere", "companion", "agree", {}, time.time())
    finally:
        conn.close()
    r = client.get(f"/v1/encounters/{enc}")
    assert r.status_code == 200, r.text
    body = EncounterPeopleResponse.model_validate(r.json())
    by_atom = {m.atom_id: m for m in body.members}
    assert by_atom["B1"].geometry is not None
    assert by_atom["B1"].geometry.verdict == "agree"
    assert by_atom["B1"].geometry.phrase == "geometry: agrees (object o7)"
    assert by_atom["A1"].geometry is None
    assert by_atom["C1"].geometry is None  # stale row for another encounter
    assert "geometry: agrees (object o7)" in client.get(f"/encounters/{enc}").text
