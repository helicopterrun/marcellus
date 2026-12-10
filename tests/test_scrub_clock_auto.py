"""Automatic detect->record clock offsets (scrub/clock_auto.py)."""

from __future__ import annotations

import random
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from marcellus import db
from marcellus.analysis import clock_offset
from marcellus.config import FrigateSection, ScrubSection, Settings, SidecarSection
from marcellus.scrub import clock_auto
from marcellus.scrub.live_tap import THUMB_H, THUMB_W

N = THUMB_W * THUMB_H
NOW = 1_800_000_600.0


def _scene(seed: int) -> bytes:
    """A distinct 64x36 picture per moment: something moved every second."""
    rnd = random.Random(seed)
    return bytes(rnd.randrange(256) for _ in range(N))


class _Tap:
    def __init__(self, thumbs: list[tuple[float, bytes]]) -> None:
        self._thumbs = thumbs

    def thumbs(self, camera: str, t0: float, t1: float) -> list[tuple[float, bytes]]:
        return [(t, b) for t, b in self._thumbs if t0 <= t < t1]

    def cameras(self) -> list[str]:
        return ["gate"]

    def status(self) -> dict[str, dict[str, Any]]:
        return {"gate": {"state": "running"}}


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    frigate_db = tmp_path / "frigate.db"
    conn = sqlite3.connect(frigate_db)
    conn.executescript(
        "CREATE TABLE recordings (id TEXT PRIMARY KEY, camera TEXT, path TEXT, "
        "start_time REAL, end_time REAL, duration REAL, segment_size REAL);"
    )
    t = NOW - 600
    i = 0
    while t < NOW:
        conn.execute(
            "INSERT INTO recordings VALUES (?, 'gate', ?, ?, ?, 10, 1)",
            (f"s{i}", f"/media/frigate/{i}.mp4", t, t + 10),
        )
        t += 10
        i += 1
    conn.commit()
    conn.close()
    clock_offset.invalidate()
    return Settings(
        frigate=FrigateSection(
            base_url="http://frigate.test:5000", config_path=tmp_path / "cfg.yml",
            db_path=frigate_db, media_path=Path("/media/frigate"),
            recordings_path=tmp_path / "rec",
        ),
        sidecar=SidecarSection(db_path=tmp_path / "sidecar.db", bind_port=5001),
        # Segment correction off: the fixture's whole-second starts would
        # otherwise be read as a (meaningless here) segment-clock estimate.
        scrub=ScrubSection(enabled=True, live_tap=True, segment_clock_correction=False),
    )


def _world(true_offset: float, *, moving: bool = True) -> tuple[_Tap, Any]:
    """Tapped frames arrive `-true_offset` s after the moment they show; the
    recordings hold a keyframe of every second."""
    thumbs = []
    for k in range(int(NOW - 500), int(NOW - 60)):
        thumbs.append((k - true_offset + 0.03, _scene(k if moving else 0)))

    def _decode(path: Path, hw: object) -> list[tuple[float, bytes]]:
        i = int(path.stem)
        start = NOW - 600 + 10 * i
        return [(float(j), _scene(int(start) + j if moving else 0)) for j in range(10)]

    return _Tap(thumbs), _decode


def test_measures_the_offset_the_frames_actually_have(settings: Settings) -> None:
    tap, decode = _world(-2.1)
    m = clock_auto.measure(settings, tap, "gate", now=NOW, decode=decode)  # type: ignore[arg-type]
    assert m.offset_ms is not None and m.offset_ms == pytest.approx(-2130, abs=20)
    assert m.matches >= clock_auto.MIN_MATCHES and m.spread_ms <= 50


def test_a_still_scene_measures_nothing(settings: Settings) -> None:
    tap, decode = _world(-2.1, moving=False)
    m = clock_auto.measure(settings, tap, "gate", now=NOW, decode=decode)  # type: ignore[arg-type]
    assert m.offset_ms is None and "motion" in m.reason


def test_the_segment_term_is_taken_out_of_each_sample() -> None:
    live = [(100.0 + k, _scene(k)) for k in range(5)]
    rec = [(98.0 + k, _scene(k)) for k in range(-3, 8)]
    samples = clock_auto.match_offsets(live, rec, prior_s=-2.0, term=lambda t: 0.25)
    # recording - arrival = -2.0; less the 0.25 s segment term.
    assert samples and all(s == pytest.approx(-2.25) for s in samples)


def test_automatic_value_outranks_the_hand_entered_ones(
    settings: Settings, tmp_path: Path
) -> None:
    settings.frigate.config_path.write_text(
        "cameras:\n  gate:\n    detect:\n      annotation_offset: -1400\n"
    )
    assert clock_offset.event_clock_offset_s(settings, "gate") == pytest.approx(-1.4)
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        for v in (-1900, -1950, -1880):
            db.add_clock_auto_measurement(
                conn, "gate", offset_ms=v, matches=20, spread_ms=40, measured_at=NOW + v
            )
    finally:
        conn.close()
    clock_offset.invalidate()
    assert clock_offset.event_clock_offset_s(settings, "gate") == pytest.approx(-1.9)
    # The kill switch hands control back to the hand-entered value.
    off = settings.model_copy(
        update={"scrub": settings.scrub.model_copy(update={"clock_auto": False})}
    )
    clock_offset.invalidate()
    assert clock_offset.event_clock_offset_s(off, "gate") == pytest.approx(-1.4)


def test_effective_value_is_the_median_of_recent_measurements(settings: Settings) -> None:
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        old = NOW - db.CLOCK_AUTO_MAX_AGE_S - 10
        db.add_clock_auto_measurement(conn, "gate", offset_ms=-9000, matches=9, spread_ms=1,
                                      measured_at=old)
        for i, v in enumerate((-2000, -2100, -5000, -2050, -2080, -2020, -1990)):
            db.add_clock_auto_measurement(conn, "gate", offset_ms=v, matches=9, spread_ms=1,
                                          measured_at=NOW - 100 + i)
        # Last five: -5000, -2050, -2080, -2020, -1990 -> median -2050; the
        # stale -9000 never counts.
        assert db.clock_auto_offsets(conn, now=NOW) == {"gate": -2050}
    finally:
        conn.close()


def test_accepting_a_measurement_retires_the_hand_override_and_can_write_frigate(
    settings: Settings
) -> None:
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        db.set_event_clock_offset(conn, "gate", -1400)
    finally:
        conn.close()
    writes: list[tuple[str, int]] = []
    s = settings.model_copy(update={"scrub": settings.scrub.model_copy(
        update={"clock_auto_write_frigate": True})})
    tap, decode = _world(-2.1)
    auto = clock_auto.AutoClock(s, tap, frigate_writer=lambda c, ms: writes.append((c, ms)))  # type: ignore[arg-type]
    m = clock_auto.measure(s, tap, "gate", now=NOW, decode=decode)  # type: ignore[arg-type]
    auto._accept(m)
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        assert db.event_clock_offsets(conn) == {}
        assert db.clock_auto_offsets(conn) == {"gate": m.offset_ms}
    finally:
        conn.close()
    assert writes == [("gate", m.offset_ms)]

    # A second, nearly identical measurement does not rewrite Frigate's file.
    s.frigate.config_path.write_text(
        f"cameras:\n  gate:\n    detect:\n      annotation_offset: {m.offset_ms}\n"
    )
    auto._accept(clock_auto.Measurement("gate", (m.offset_ms or 0) + 40, 20, 30))
    assert len(writes) == 1


def test_frigate_is_not_written_unless_enabled(settings: Settings) -> None:
    writes: list[tuple[str, int]] = []
    tap, _ = _world(-2.1)
    auto = clock_auto.AutoClock(settings, tap, frigate_writer=lambda c, ms: writes.append((c, ms)))  # type: ignore[arg-type]
    auto._accept(clock_auto.Measurement("gate", -2100, 20, 30))
    assert writes == []


def test_step_measures_each_camera_once_per_interval(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[float] = []

    def _measure(s: object, tap: object, camera: str, *, now: float, **kw: object):  # type: ignore[no-untyped-def]
        calls.append(now)
        return clock_auto.Measurement(camera, None, reason="test")

    monkeypatch.setattr(clock_auto, "measure", _measure)
    tap, _ = _world(-2.1)
    auto = clock_auto.AutoClock(settings, tap)  # type: ignore[arg-type]
    auto.step(now=NOW)
    auto.step(now=NOW + 60)
    auto.step(now=NOW + settings.scrub.clock_auto_interval_s + 1)
    assert calls == [NOW, NOW + settings.scrub.clock_auto_interval_s + 1]
