"""Frigate motion heatmaps, bucketed (scrub/heatmap.py, /v1/motion/{camera}/heatmap).
docs/motion-visibility-spec.md §4.4."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from marcellus.config import FrigateSection, ScrubSection, Settings, SidecarSection
from marcellus.scrub import heatmap
from marcellus.scrub.heatmap import Segment
from marcellus.server import create_app
from tests.test_scrub import RECORDINGS_SCHEMA

T0 = 1_796_140_800.0


def test_bucket_sums_by_midpoint_and_merges_recorded() -> None:
    segs = [
        Segment(T0, T0 + 10, '{"5": 2}'),
        Segment(T0 + 10, T0 + 20, '{"5": 1, "7": 4}'),
        Segment(T0 + 18, T0 + 28, None),  # overlaps the previous one
        Segment(T0 + 55, T0 + 65, '{"9": 1}'),  # midpoint in bucket 1
    ]
    out = heatmap.bucket(segs, T0, T0 + 90, 60.0)
    assert [b["start"] for b in out] == [T0, T0 + 60]
    assert out[0]["cells"] == {"5": 3, "7": 4}
    assert out[0]["segments"] == 3
    # Recorded: [0, 28) merged + [55, 60) = 33 of 60 s.
    assert out[0]["recorded"] == round(33 / 60, 4)
    assert out[1]["cells"] == {"9": 1}
    # The last bucket is 30 s wide in-window; [60, 65) recorded.
    assert out[1]["recorded"] == round(5 / 30, 4)


def test_bucket_drops_junk_and_honours_deadline() -> None:
    segs = [Segment(T0, T0 + 10, '{"5": 2, "256": 9, "x": 1, "6": -1, "8": 1.5}')]
    [b] = heatmap.bucket(segs, T0, T0 + 60, 60.0)
    assert b["cells"] == {"5": 2}
    with pytest.raises(heatmap.Overrun):
        heatmap.bucket(segs, T0, T0 + 60, 60.0, deadline=0.0)


def test_bucket_empty_window_reads_unrecorded() -> None:
    out = heatmap.bucket([], T0, T0 + 120, 60.0)
    assert [(b["segments"], b["recorded"], b["cells"]) for b in out] == [(0, 0.0, {})] * 2


def _frigate_db(path: Path, *, with_column: bool) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(RECORDINGS_SCHEMA)
    if with_column:
        conn.execute("ALTER TABLE recordings ADD COLUMN motion_heatmap TEXT NULL")
        rows = [
            ("a", T0 - 3600, None),  # before any heatmap exists
            ("b", T0, '{"17": 3, "18": 1}'),
            ("c", T0 + 10, None),  # no motion
            ("d", T0 + 20, '{"17": 2, "999": 5, "x": 1, "19": -2}'),  # junk keys dropped
            ("e", T0 + 30, "not json"),
        ]
        for rid, st, hm in rows:
            conn.execute(
                "INSERT INTO recordings (id, camera, path, start_time, end_time, duration, "
                "segment_size, motion_heatmap) VALUES (?, 'cam', '/x', ?, ?, 10.0, 1.0, ?)",
                (rid, st, st + 10, hm),
            )
    else:
        conn.execute(
            "INSERT INTO recordings (id, camera, path, start_time, end_time, duration, "
            "segment_size) VALUES ('a', 'cam', '/x', ?, ?, 10.0, 1.0)",
            (T0, T0 + 10),
        )
    conn.commit()
    conn.close()


def _client(tmp_path: Path, *, with_column: bool) -> TestClient:
    heatmap._support_cache.clear()
    db_path = tmp_path / "frigate.db"
    _frigate_db(db_path, with_column=with_column)
    config = tmp_path / "frigate-config.yml"
    config.write_text("cameras: {}\n")
    settings = Settings(
        frigate=FrigateSection(
            base_url="http://frigate.test:5000", config_path=config, db_path=db_path
        ),
        sidecar=SidecarSection(
            db_path=tmp_path / "sidecar.db", bind_port=5001, require_frigate_auth=False
        ),
        scrub=ScrubSection(enabled=False, cache_dir=tmp_path / "scrub"),
    )
    return TestClient(create_app(settings))


def test_route_buckets_frigate_heatmaps(tmp_path: Path) -> None:
    client = _client(tmp_path, with_column=True)
    r = client.get("/v1/motion/cam/heatmap", params={"start": T0, "end": T0 + 60, "scale": 60})
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["grid_w"], body["grid_h"], body["source"]) == (16, 16, "frigate")
    assert body["heatmap_since"] == T0
    [b] = body["buckets"]
    assert b["cells"] == {"17": 5, "18": 1}
    assert b["segments"] == 4 and b["recorded"] == round(40 / 60, 4)
    assert client.get("/v1/capabilities").json()["motion"]["heatmap"] is True


def test_route_on_frigate_without_heatmaps(tmp_path: Path) -> None:
    client = _client(tmp_path, with_column=False)
    r = client.get("/v1/motion/cam/heatmap", params={"start": T0, "end": T0 + 60})
    assert r.status_code == 404 and r.json()["detail"]["error"] == "not_generated"
    assert client.get("/v1/capabilities").json()["motion"]["heatmap"] is False


@pytest.mark.parametrize(
    "params",
    [
        {"start": T0, "end": T0 + 60, "scale": 5},
        {"start": T0, "end": T0 + 86400 * 30, "scale": 60},
        {"start": T0, "end": T0 + 86400 * 2, "scale": 3600},
        {"start": T0 + 60, "end": T0},
    ],
)
def test_route_rejects_bad_ranges(tmp_path: Path, params: dict[str, float]) -> None:
    client = _client(tmp_path, with_column=True)
    assert client.get("/v1/motion/cam/heatmap", params=params).status_code == 400


def test_unknown_camera(tmp_path: Path) -> None:
    client = _client(tmp_path, with_column=True)
    r = client.get("/v1/motion/nope/heatmap", params={"start": T0, "end": T0 + 60})
    assert r.status_code == 404
