"""Live tap (#219): restream readers and their feed into the recent tier.

The readers are exercised against a stand-in for ffmpeg -- a tiny Python child
that prints the stream line ffmpeg would and writes raw RGB frames -- so the
pipe handling, stream fallback and aspect check run for real without a camera.
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import time
from collections.abc import Sequence
from pathlib import Path

import pytest
from PIL import Image

from marcellus import db
from marcellus.config import FrigateSection, ScrubSection, Settings, SidecarSection
from marcellus.scrub import ffmpeg_io, generator, grid, live_tap

W, H = 16, 9

_FAKE_FFMPEG = r"""
import sys, time
url, w, h = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
sub = url.endswith("-sub")
if "missing" in url or ("nosub" in url and sub):
    sys.stderr.write("[rtsp @ 0x1] method DESCRIBE failed: 404 Not Found\n")
    sys.exit(1)
size = "1600x1200" if ("square-sub" in url and sub) else "1920x1080"
sys.stderr.write(f"  Stream #0:0: Video: h264 (Main), yuv420p(progressive), {size}, 5 fps\n")
sys.stderr.flush()
n = 3 if "short" in url else 1000
for i in range(n):
    sys.stdout.buffer.write(bytes([i % 256]) * (w * h * 3))
    sys.stdout.buffer.flush()
    # "burst": the first four frames back to back, like a reconnect.
    if not ("burst" in url and i < 3):
        time.sleep(0.02)
time.sleep(30 if "hang" in url else 0)
"""


def _fake_argv(url: str, cell_w: int, cell_h: int, hw: Sequence[str]) -> list[str]:
    return [sys.executable, "-c", _FAKE_FFMPEG, url, str(cell_w), str(cell_h)]


def _wait_for(cond, timeout: float = 5.0) -> None:  # type: ignore[no-untyped-def]
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


@pytest.fixture
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_tap, "_BACKOFF_START_S", 0.05)
    monkeypatch.setattr(live_tap, "_GEOMETRY_WAIT_S", 1.0)
    monkeypatch.setattr(live_tap, "_BURST_GAP_S", 0.01)


def _tap(tmp_path: Path, **scrub_kw: object) -> live_tap.LiveTap:
    scrub_kw.setdefault("live_tap_url", "fake://{stream}")
    scrub = ScrubSection(
        enabled=True, cache_dir=tmp_path, live_tap=True, **scrub_kw,  # type: ignore[arg-type]
    )
    return live_tap.LiveTap(
        scrub, tmp_path / ".work", argv_builder=_fake_argv, watchdog_interval_s=0.05
    )


def test_stream_candidates_prefer_the_substream_and_honour_overrides() -> None:
    scrub = ScrubSection(live_tap_streams={"street": "street-low", "package": ""})
    assert live_tap.stream_candidates(scrub, "doorbell") == ["doorbell-sub", "doorbell"]
    assert live_tap.stream_candidates(scrub, "street") == ["street-low"]
    assert live_tap.stream_candidates(scrub, "package") == []


def test_reader_buffers_stamped_frames_and_drain_hands_them_over(
    tmp_path: Path, fast: None
) -> None:
    tap = _tap(tmp_path)
    try:
        before = time.time()
        assert tap.ensure("gate", cell_w=W, cell_h=H)
        _wait_for(lambda: tap.status()["gate"]["frames"] >= 5)
        st = tap.status()["gate"]
        assert st["state"] == "running" and st["stream"] == "gate-sub"

        frames = tap.drain("gate", before_ts=time.time() + 60)
        assert len(frames) >= 5
        ts = [f.timestamp for f in frames]
        assert ts == sorted(ts)
        # Stamped on arrival (the detect clock; the generator shifts it).
        assert before <= ts[0] <= time.time()
        with Image.open(frames[0].path) as im:
            assert im.size == (W, H)
        tap.release(frames)
        assert not any(Path(f.path).exists() for f in frames)
    finally:
        tap.close()


def test_frames_that_arrive_in_a_burst_are_dropped_but_the_last(
    tmp_path: Path, fast: None
) -> None:
    tap = _tap(tmp_path, live_tap_streams={"gate": "gate-burst"})
    try:
        tap.ensure("gate", cell_w=W, cell_h=H)
        _wait_for(lambda: tap.status()["gate"]["frames"] >= 3)
        assert tap.status()["gate"]["burst_dropped"] == 3
        frames = tap.drain("gate", time.time() + 60)
        # Frame 3 (the last of the burst) is the first stored, by its pixels.
        with Image.open(frames[0].path) as im:
            assert im.getpixel((0, 0))[0] in (2, 3, 4)
        gaps = [b.timestamp - a.timestamp for a, b in zip(frames, frames[1:], strict=False)]
        assert min(gaps) >= 0.01
    finally:
        tap.close()


def test_drain_keeps_frames_at_or_after_the_cutoff(tmp_path: Path, fast: None) -> None:
    tap = _tap(tmp_path)
    try:
        tap.ensure("gate", cell_w=W, cell_h=H)
        _wait_for(lambda: tap.status()["gate"]["buffered"] >= 4)
        with tap._readers["gate"].lock:
            cutoff = list(tap._readers["gate"].buffer)[2].timestamp
        early = tap.drain("gate", before_ts=cutoff)
        assert len(early) == 2 and all(f.timestamp < cutoff for f in early)
        rest = tap.drain("gate", before_ts=time.time() + 60)
        assert rest and rest[0].timestamp >= cutoff
    finally:
        tap.close()


def test_unknown_substream_falls_back_to_the_main_restream(
    tmp_path: Path, fast: None
) -> None:
    tap = _tap(tmp_path, live_tap_url="fake://nosub/{stream}")
    try:
        tap.ensure("street", cell_w=W, cell_h=H)
        _wait_for(lambda: tap.status()["street"]["state"] == "running")
        assert tap.status()["street"]["stream"] == "street"
    finally:
        tap.close()


def test_a_camera_with_no_usable_restream_is_left_to_recordings(
    tmp_path: Path, fast: None
) -> None:
    tap = _tap(tmp_path, live_tap_streams={"street": "missing"})
    try:
        tap.ensure("street", cell_w=W, cell_h=H)
        _wait_for(lambda: tap.status()["street"]["state"] == "unavailable")
        assert tap.drain("street", time.time() + 60) == []
        assert not tap.ensure("street", cell_w=W, cell_h=H)
    finally:
        tap.close()


def test_substream_of_the_wrong_shape_is_refused(tmp_path: Path, fast: None) -> None:
    tap = _tap(tmp_path, live_tap_url="fake://square-sub/{stream}")
    try:
        tap.ensure("package", cell_w=W, cell_h=H)
        _wait_for(lambda: tap.status()["package"]["state"] == "running")
        st = tap.status()["package"]
        assert st["stream"] == "package"
        assert "package-sub" in tap._readers["package"].rejected
    finally:
        tap.close()


def test_reader_restarts_after_its_process_exits(tmp_path: Path, fast: None) -> None:
    tap = _tap(tmp_path, live_tap_streams={"gate": "gate-short"})
    try:
        tap.ensure("gate", cell_w=W, cell_h=H)
        _wait_for(lambda: tap.status()["gate"]["restarts"] >= 2)
        # Two of each run's three frames: the last is held for the next, which never comes.
        assert tap.status()["gate"]["frames"] >= 4
    finally:
        tap.close()


def test_stalled_reader_is_killed(tmp_path: Path, fast: None) -> None:
    tap = _tap(tmp_path, live_tap_streams={"gate": "gate-short-hang"}, live_tap_stall_s=0.3)
    try:
        tap.ensure("gate", cell_w=W, cell_h=H)
        _wait_for(lambda: tap.status()["gate"]["restarts"] >= 1, timeout=10.0)
        assert "no frame" in tap.status()["gate"]["last_error"]
    finally:
        tap.close()


def test_close_stops_every_reader(tmp_path: Path, fast: None) -> None:
    tap = _tap(tmp_path)
    tap.ensure("gate", cell_w=W, cell_h=H)
    _wait_for(lambda: tap.status()["gate"]["frames"] >= 1)
    proc = tap._readers["gate"].proc
    tap.close()
    assert proc is not None and proc.poll() is not None
    assert tap.status()["gate"]["state"] == "stopped"
    assert not tap.ensure("other", cell_w=W, cell_h=H)


# ----- generator integration -----

RECORDINGS_SCHEMA = """
CREATE TABLE recordings (
    id TEXT PRIMARY KEY, camera TEXT NOT NULL, path TEXT NOT NULL,
    start_time REAL NOT NULL, end_time REAL NOT NULL, duration REAL NOT NULL,
    segment_size REAL NOT NULL
);
"""
BASE = 1_800_000_000.0


class _FakeTap:
    """Duck-typed LiveTap: hands out pre-made frames."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.frames: list[grid.Frame] = []
        self.released: list[grid.Frame] = []
        self.ensured: list[tuple[str, int, int]] = []

    def add(self, timestamps: Sequence[float]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for ts in timestamps:
            p = self.root / f"{ts:.3f}.jpg"
            Image.new("RGB", (32, 18), color=(200, 20, 30)).save(p)
            self.frames.append(grid.Frame(timestamp=ts, path=str(p)))

    def ensure(self, camera: str, *, cell_w: int, cell_h: int,
               hwaccel_args: Sequence[str] = ()) -> bool:
        self.ensured.append((camera, cell_w, cell_h))
        return True

    def drain(self, camera: str, before_ts: float) -> list[grid.Frame]:
        out = [f for f in self.frames if f.timestamp < before_ts]
        self.frames = [f for f in self.frames if f.timestamp >= before_ts]
        return out

    def release(self, frames: Sequence[grid.Frame]) -> None:
        self.released.extend(frames)
        live_tap.LiveTap.release(frames)

    def cpu_seconds(self) -> float:
        return 0.0


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Settings, list[Path]]:
    frigate_db = tmp_path / "frigate.db"
    conn = sqlite3.connect(frigate_db)
    conn.executescript(RECORDINGS_SCHEMA)
    for i in range(2):
        conn.execute(
            "INSERT INTO recordings VALUES (?, 'gate', ?, ?, ?, 10.0, 5.0)",
            (f"s{i}", f"/media/frigate/{i}.mp4", BASE + 10 * i, BASE + 10 * (i + 1)),
        )
    conn.commit()
    conn.close()
    rec = tmp_path / "recordings"
    rec.mkdir()
    for i in range(2):
        (rec / f"{i}.mp4").write_bytes(b"fake")
    settings = Settings(
        frigate=FrigateSection(
            base_url="http://frigate.test:5000", config_path=tmp_path / "cfg.yml",
            db_path=frigate_db, media_path=Path("/media/frigate"), recordings_path=rec,
        ),
        sidecar=SidecarSection(db_path=tmp_path / "sidecar.db", bind_port=5001),
        scrub=ScrubSection(
            enabled=True, cameras=["gate"], cache_dir=tmp_path / "scrub",
            recent_interval_s=1.0, sheet_cols=4, sheet_rows=3, derived_intervals_s=[],
            live_edge_lookback_s=900.0,
        ),
    )
    decoded: list[Path] = []

    async def _gop(seg_path: Path, **kw: object) -> float:
        return 1.0

    async def _extract(seg_path: Path, out_dir: Path, **kw: object) -> list[tuple[float, Path]]:
        decoded.append(seg_path)
        out = []
        for i in range(10):
            p = out_dir / f"{i:06d}.jpg"
            Image.new("RGB", (32, 18), color=(10, 20, 30)).save(p)
            out.append((float(i) + 0.1, p))
        return out

    async def _aspect(seg_path: Path, **kw: object) -> float:
        return 16 / 9

    monkeypatch.setattr(ffmpeg_io, "probe_gop_seconds", _gop)
    monkeypatch.setattr(ffmpeg_io, "extract_keyframes_with_pts", _extract)
    monkeypatch.setattr(ffmpeg_io, "probe_display_aspect", _aspect)
    return settings, decoded


def _live_edge(settings: Settings, profile: generator.SourceProfile, now: float) -> dict:  # type: ignore[type-arg]
    conn = db.open_joined(settings.frigate.db_path, settings.sidecar.db_path)
    try:
        return asyncio.run(generator.generate_live_edge(
            settings, "gate", frigate_conn=conn, sidecar_conn=conn, now=now,
            profile=profile, sem=asyncio.Semaphore(2),
        ))
    finally:
        conn.close()


def _through(settings: Settings) -> float | None:
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        return db.latest_generated_through(conn, "gate", 1.0)
    finally:
        conn.close()


def test_while_the_tap_holds_the_edge_no_recording_is_decoded(
    env: tuple[Settings, list[Path]], tmp_path: Path
) -> None:
    settings, decoded = env
    tap = _FakeTap(tmp_path / "tapframes")
    tap.add([BASE + 20.3 + i for i in range(8)])
    profile = generator.SourceProfile(live_tap=tap)  # type: ignore[arg-type]

    result = _live_edge(settings, profile, now=BASE + 30)
    assert decoded == []  # the tap is within a tick of now: recordings skipped
    assert result["segments"] == 0 and result["new_frames"] == 8
    assert _through(settings) == pytest.approx(BASE + 27.3)
    assert profile.stats.tap_covered == 1
    assert tap.ensured and tap.ensured[0][0] == "gate"
    # Scratch files are released whether or not they were used.
    assert len(tap.released) == 8 and not any(Path(f.path).exists() for f in tap.released)

    # The next segment lands; the tap has already covered it.
    conn = sqlite3.connect(settings.frigate.db_path)
    conn.execute(
        "INSERT INTO recordings VALUES ('s2', 'gate', '/media/frigate/2.mp4', ?, ?, 10.0, 5.0)",
        (BASE + 20, BASE + 30),
    )
    conn.commit()
    conn.close()
    (settings.frigate.recordings_path / "2.mp4").write_bytes(b"fake")
    tap.add([BASE + 28.3 + i for i in range(10)])
    _live_edge(settings, profile, now=BASE + 40)
    assert decoded == []
    assert _through(settings) == pytest.approx(BASE + 37.3)

    # What the tap never saw (before it started) is a hole for backfill.
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        holes = generator.uncovered_spans(conn, "gate", 1.0, BASE, BASE + 30)
    finally:
        conn.close()
    assert holes and holes[0][0] == BASE


def test_a_stalled_tap_hands_the_edge_back_to_the_recordings(
    env: tuple[Settings, list[Path]], tmp_path: Path
) -> None:
    settings, decoded = env
    tap = _FakeTap(tmp_path / "tapframes")
    # The tap's newest frame is far older than a tick: it isn't holding the edge.
    tap.add([BASE - 100.0 + i for i in range(3)])
    profile = generator.SourceProfile(live_tap=tap)  # type: ignore[arg-type]
    result = _live_edge(settings, profile, now=BASE + 30)
    assert len(decoded) == 2
    assert result["new_frames"] == 3 + 20
    assert profile.stats.tap_covered == 0
    assert _through(settings) == pytest.approx(BASE + 19.1)


def test_tap_frames_continue_seamlessly_after_recordings(
    env: tuple[Settings, list[Path]], tmp_path: Path
) -> None:
    settings, decoded = env
    profile = generator.SourceProfile()
    _live_edge(settings, profile, now=BASE + 30)  # recordings only: up to BASE+19.1
    tap = _FakeTap(tmp_path / "tapframes")
    tap.add([BASE + 20.3 + i for i in range(8)])
    profile.live_tap = tap  # type: ignore[assignment]
    _live_edge(settings, profile, now=BASE + 30)
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        buckets = db.list_scrub_buckets(conn, "gate", 0, BASE + 100)
    finally:
        conn.close()
    # Contiguous with the recording-fed cells: one bucket, no gap.
    assert len([b for b in buckets if b["interval_s"] == 1.0]) == 1
    assert _through(settings) == pytest.approx(BASE + 27.3)


def test_frames_after_the_cycle_start_wait_for_the_next_cycle(
    env: tuple[Settings, list[Path]], tmp_path: Path
) -> None:
    settings, _ = env
    tap = _FakeTap(tmp_path / "tapframes")
    tap.add([BASE + 20.3 + i for i in range(15)])  # up to BASE+34.3
    profile = generator.SourceProfile(live_tap=tap)  # type: ignore[arg-type]
    _live_edge(settings, profile, now=BASE + 30)
    assert _through(settings) == pytest.approx(BASE + 29.3)
    assert [f.timestamp for f in tap.frames] == [BASE + 30.3 + i for i in range(5)]


def test_a_tap_gap_leaves_a_hole_for_backfill_not_a_black_cell(
    env: tuple[Settings, list[Path]], tmp_path: Path
) -> None:
    settings, _ = env
    tap = _FakeTap(tmp_path / "tapframes")
    tap.add([BASE + 20.3, BASE + 21.3] + [BASE + 25.3 + i for i in range(3)])
    profile = generator.SourceProfile(live_tap=tap)  # type: ignore[arg-type]
    _live_edge(settings, profile, now=BASE + 30)
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        holes = generator.uncovered_spans(conn, "gate", 1.0, BASE + 20, BASE + 28)
    finally:
        conn.close()
    assert len(holes) == 1
    start, end = holes[0]
    assert BASE + 21 < start < BASE + 23 and BASE + 24 < end < BASE + 26


def test_tap_frames_get_the_cameras_detect_to_record_clock_shift(
    env: tuple[Settings, list[Path]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, _ = env
    from marcellus.analysis import clock_offset

    seen: list[str] = []

    def _shift(s: object, camera: str) -> clock_offset.ClockShift:
        seen.append(camera)
        return clock_offset.ClockShift(camera=camera, constant_s=-2.0)

    monkeypatch.setattr(clock_offset, "event_clock_shift", _shift)
    tap = _FakeTap(tmp_path / "tapframes")
    # Arrivals 2 s after the moments they show, like a restream that the
    # camera's annotation offset (-2 s) already describes.
    tap.add([BASE + 22.3 + i for i in range(8)])
    profile = generator.SourceProfile(live_tap=tap)  # type: ignore[arg-type]
    _live_edge(settings, profile, now=BASE + 40)
    assert seen == ["gate"]
    assert _through(settings) == pytest.approx(BASE + 27.3)
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        holes = generator.uncovered_spans(conn, "gate", 1.0, BASE + 20, BASE + 27)
    finally:
        conn.close()
    # Arrivals 22.3.. shifted by -2 s land from 20.3 on, contiguously.
    assert holes == [] or holes == [(BASE + 20, pytest.approx(BASE + 20.3))]


def test_without_a_tap_the_live_edge_is_unchanged(
    env: tuple[Settings, list[Path]]
) -> None:
    settings, decoded = env
    result = _live_edge(settings, generator.SourceProfile(), now=BASE + 30)
    assert len(decoded) == 2 and result["new_frames"] == 20


def test_cycle_log_reports_tap_counters(
    env: tuple[Settings, list[Path]], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings, _ = env
    tap = _FakeTap(tmp_path / "tapframes")
    tap.add([BASE + 20.3 + i for i in range(5)])
    profile = generator.SourceProfile(live_tap=tap)  # type: ignore[arg-type]
    caplog.set_level("INFO", logger="marcellus.scrub.generator")
    asyncio.run(generator.generate_cycle(settings, now=BASE + 30, profile=profile))
    line = next(r.getMessage() for r in caplog.records if "scrub: cycle" in r.getMessage())
    assert "tap_frames=5 tap_cells=5" in line
