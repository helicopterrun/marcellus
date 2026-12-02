"""Suggested level/min_cells per camera (scrub/suggest.py) and their place in
/v1/motion/{camera}/noise. docs/motion-visibility-spec.md §5.4."""

from __future__ import annotations

import sqlite3
from array import array

import pytest
from fastapi.testclient import TestClient

from marcellus import db
from marcellus.config import Settings
from marcellus.scrub import change_pass, suggest
from marcellus.scrub.suggest import FEWEST_KEPT, TARGET_MET, Trial
from tests.conftest import FRIGATE_EVENT_SCHEMA
from tests.test_change_routes import _fresh_noise_cache, app_env  # noqa: F401 -- fixtures
from tests.test_scrub_change import T0, _frame, _publish, _static

NOW = T0 + 100


def _t(level: int, min_cells: int, kept: float, recall: float | None) -> Trial:
    return Trial(level, min_cells, kept, recall)


def test_choose_takes_the_most_sensitive_setting_under_target() -> None:
    trials = [_t(2, 2, 0.5, 1.0), _t(2, 4, 0.3, 1.0), _t(3, 2, 0.15, 1.0), _t(3, 8, 0.05, 1.0)]
    assert choose(trials, 0.2) == ((3, 2), TARGET_MET)
    assert choose(trials, 0.9) == ((2, 2), TARGET_MET)


def test_choose_never_trades_away_arrivals() -> None:
    trials = [_t(2, 2, 0.5, 1.0), _t(2, 4, 0.3, 0.99), _t(3, 8, 0.05, 0.6)]
    # Nothing holding the recall reaches 20%: the fewest frames that still do.
    assert choose(trials, 0.2) == ((2, 4), FEWEST_KEPT)


def test_choose_judges_recall_against_the_default() -> None:
    # 2/2 itself misses arrivals that never show change; 2/4 loses no more.
    trials = [_t(2, 2, 0.5, 0.9), _t(2, 4, 0.15, 0.9), _t(3, 2, 0.1, 0.5)]
    assert choose(trials, 0.2) == ((2, 4), TARGET_MET)
    # With nothing to judge, recall can't rule anything out.
    blind = [_t(2, 2, 0.5, None), _t(3, 2, 0.1, None)]
    assert choose(blind, 0.2) == ((3, 2), TARGET_MET)


def choose(trials: list[Trial], target: float) -> tuple[tuple[int, int], str]:
    pick, reason = suggest.choose(trials, target_share=target, min_recall=0.98)
    return (pick.level, pick.min_cells), reason


# ---- against real grids ----------------------------------------------------------


def _grids(settings: Settings, *, history_d: float) -> None:
    """A sheet where a square arrives at frame 5, gridded, plus an old rollup
    hour so the camera has `history_d` days of history."""
    _publish(settings, T0, _static(5) + [_frame((60, 30))] + _static(6))
    change_pass.run_change_pass(settings, now=NOW)
    conn = db.open_sidecar(settings.sidecar.db_path)
    gw, gh = 48, 27
    conn.execute(
        "INSERT OR REPLACE INTO change_rollup VALUES (?, ?, 1.0, 'day', ?, ?, 3, 10, 0, 0, ?)",
        ("cam", NOW - history_d * 86400, gw, gh, change_pass._le(array("H", [0] * 3 * gw * gh))),
    )
    conn.execute("DELETE FROM noise_suggestions")
    conn.commit()
    conn.close()


def _events(settings: Settings, *starts: float, label: str = "person") -> None:
    conn = sqlite3.connect(settings.frigate.db_path)
    conn.executescript(FRIGATE_EVENT_SCHEMA.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS"))
    for i, s in enumerate(starts):
        conn.execute(
            "INSERT INTO event (id, camera, label, start_time, end_time) "
            "VALUES (?, 'cam', ?, ?, ?)",
            (f"{label}{i}", label, s, s + 3),
        )
    conn.commit()
    conn.close()


def _compute(settings: Settings) -> dict:
    conn = db.open_sidecar(settings.sidecar.db_path)
    fr = db.open_frigate_ro(settings.frigate.db_path)
    try:
        return suggest.compute(settings, conn, fr, "cam", now=NOW)
    finally:
        conn.close()
        fr.close()


def test_withheld_until_a_week_of_history(app_env: tuple[TestClient, Settings]) -> None:  # noqa: F811
    _, settings = app_env
    _grids(settings, history_d=2)
    _events(settings, T0 + 5)
    p = _compute(settings)
    assert p["status"] == suggest.NEEDS_HISTORY and p["history_d"] == pytest.approx(2, abs=0.01)


def test_ready_with_history_and_events(app_env: tuple[TestClient, Settings]) -> None:  # noqa: F811
    _, settings = app_env
    _grids(settings, history_d=8)
    _events(settings, T0 + 5)
    _events(settings, T0 + 5, label="squirrel")  # not guarded here: ignored
    p = _compute(settings)
    assert p["status"] == suggest.TOO_FEW_EVENTS and p["events"] == 1
    assert len(p["trials"]) == len(suggest.LADDER)

    settings.change.suggest_min_events = 1
    p = _compute(settings)
    assert p["status"] == suggest.READY and p["interval"] == 1.0
    first = p["trials"][0]
    assert (first["level"], first["min_cells"], first["event_recall"]) == (2, 2, 1.0)
    # One arrival in 12 frames, padded: well under the 20% target is not
    # reachable, so the pick is whatever keeps fewest while still seeing it.
    assert p["event_recall"] == 1.0 and p["reason"] in (TARGET_MET, FEWEST_KEPT)


def test_refresh_one_takes_the_stalest_camera_daily(
    app_env: tuple[TestClient, Settings],  # noqa: F811
) -> None:
    _, settings = app_env
    _grids(settings, history_d=8)
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        assert suggest.refresh_one(settings, conn, now=NOW) == "cam"
        # No event table: recorded as an error, retried a day later, not every run.
        assert suggest.load(conn, "cam")["status"] == suggest.ERROR
        assert suggest.refresh_one(settings, conn, now=NOW + 3600) is None
        assert suggest.refresh_one(settings, conn, now=NOW + 25 * 3600) == "cam"
        assert suggest.refresh_one(settings, conn, cameras=["other"], now=NOW + 50 * 3600) is None
    finally:
        conn.close()


def test_noise_response_carries_the_suggestion(
    app_env: tuple[TestClient, Settings],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, settings = app_env
    _grids(settings, history_d=8)
    monkeypatch.setattr("time.time", lambda: NOW)
    body = client.get("/v1/motion/cam/noise").json()
    assert body["suggested"] is None and body["suggestion"]["status"] == "not_computed"

    _events(settings, T0 + 5)
    settings.change.suggest_min_events = 1
    conn = db.open_sidecar(settings.sidecar.db_path)
    suggest.refresh_one(settings, conn, now=NOW)
    conn.close()
    body = client.get("/v1/motion/cam/noise", params={"level": 3}).json()
    s = body["suggested"]
    assert s is not None and s["events"] == 1 and s["window_h"] == 48.0
    assert {"level", "min_cells", "kept_share", "event_recall", "reason"} <= s.keys()
    assert body["suggestion"]["status"] == "ready" and len(body["suggestion"]["trials"]) == 7
