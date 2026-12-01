"""Condensed runs (scrub/condensed.py) and the /v1 change-grid routes
(routes/change.py). docs/motion-visibility-spec.md §4."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from marcellus import db
from marcellus.config import ChangeSection, FrigateSection, ScrubSection, Settings, SidecarSection
from marcellus.scrub import change, change_pass, condensed
from marcellus.scrub.condensed import CHANGE, STATIC, UNKNOWN, Frame
from marcellus.server import create_app
from tests.test_scrub import RECORDINGS_SCHEMA
from tests.test_scrub_change import COLS, ROWS, T0, _frame, _publish, _static

# ---- bit tricks --------------------------------------------------------------


def test_cells_at_level_and_iter_packed_agree_with_decode() -> None:
    cells = bytes([0, 1, 2, 3, 3, 0, 2, 1])
    rec = change.Record(change.STATUS_OK, True, cells)
    blob = change.encode([rec, change.Record(change.STATUS_NO_BASIS, False, b"")], 4, 2, 3)
    (st, night, score, bits), (st2, _, _, _) = list(change.iter_packed(blob))
    assert (st, night, score, st2) == (change.STATUS_OK, True, 3, change.STATUS_NO_BASIS)
    everything = change.low_bits_mask(range(8))
    assert change.cells_at_level(bits, 1, everything) == 6
    assert change.cells_at_level(bits, 2, everything) == 4
    assert change.cells_at_level(bits, 3, everything) == 2
    assert change.cells_at_level(bits, 1, change.low_bits_mask([0, 5])) == 0
    assert change.cells_at_level(bits, 3, change.low_bits_mask([3])) == 1


def test_region_cells_cover_the_rectangle() -> None:
    cells = condensed.region_cells([(0.5, 0.0, 0.25, 0.5)], 4, 2)
    assert cells == {2}
    assert condensed.region_cells([(0.0, 0.0, 1.0, 1.0)], 4, 2) == set(range(8))


# ---- run building ------------------------------------------------------------


def _frames(spec: str, t0: float = 100.0) -> list[Frame]:
    """'s' static, 'c' change, 'u' unknown, '.' no frame (gap)."""
    kinds = {"s": STATIC, "c": CHANGE, "u": UNKNOWN}
    return [
        Frame(t0 + i, kinds[ch], 2 if ch == "c" else 0) for i, ch in enumerate(spec) if ch != "."
    ]


def _shape(runs: list[dict]) -> list[tuple[str, float, float]]:
    return [(r["kind"], r["start"], r["end"]) for r in runs]


def test_runs_tile_the_window_exactly_with_gaps_as_unknown() -> None:
    runs = condensed.build_runs(
        _frames("ssss..cc"), 98.0, 110.0, 1.0, pad_s=0, merge_gap_s=0
    )
    assert _shape(runs) == [
        (UNKNOWN, 98.0, 100.0),
        (STATIC, 100.0, 104.0),
        (UNKNOWN, 104.0, 106.0),
        (CHANGE, 106.0, 108.0),
        (UNKNOWN, 108.0, 110.0),
    ]
    assert runs[1]["frame"] == 100.0
    assert runs[3]["frames"] == 2 and runs[3]["peak"] == 2


def test_unknown_frames_never_fold_into_static() -> None:
    runs = condensed.build_runs(_frames("ssuss"), 100.0, 105.0, 1.0, pad_s=0, merge_gap_s=100)
    assert [r["kind"] for r in runs] == [STATIC, UNKNOWN, STATIC]


def test_padding_and_merging() -> None:
    frames = _frames("sssscsssscssss")
    padded = condensed.build_runs(frames, 100.0, 114.0, 1.0, pad_s=1, merge_gap_s=0)
    assert [r["kind"] for r in padded] == [STATIC, CHANGE, STATIC, CHANGE, STATIC]
    assert padded[1]["start"] == 103.0 and padded[1]["end"] == 106.0
    merged = condensed.build_runs(frames, 100.0, 114.0, 1.0, pad_s=1, merge_gap_s=5)
    assert [r["kind"] for r in merged] == [STATIC, CHANGE, STATIC]
    assert (merged[1]["start"], merged[1]["end"]) == (103.0, 111.0)


def test_padding_does_not_cross_a_gap_or_unknown() -> None:
    runs = condensed.build_runs(_frames("s.cus"), 100.0, 105.0, 1.0, pad_s=5, merge_gap_s=0)
    assert [r["kind"] for r in runs] == [STATIC, UNKNOWN, CHANGE, UNKNOWN, STATIC]


def test_runs_clip_to_window() -> None:
    runs = condensed.build_runs(_frames("cccc"), 101.5, 102.5, 1.0, pad_s=0, merge_gap_s=0)
    assert _shape(runs) == [(CHANGE, 101.5, 102.5)]


# ---- HTTP ---------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _fresh_noise_cache() -> None:
    from marcellus.routes import change as change_routes

    change_routes._noise_cache.clear()


@pytest.fixture
def app_env(tmp_path: Path) -> tuple[TestClient, Settings]:
    frigate_db = tmp_path / "frigate.db"
    conn = sqlite3.connect(frigate_db)
    conn.executescript(RECORDINGS_SCHEMA)
    conn.execute(
        "INSERT INTO recordings (id, camera, path, start_time, end_time, duration, "
        "segment_size) VALUES ('s0', 'cam', '/x/0.mp4', ?, ?, 10.0, 5.0)",
        (T0, T0 + 10),
    )
    conn.commit()
    conn.close()
    config = tmp_path / "frigate-config.yml"
    config.write_text("cameras: {}\n")
    settings = Settings(
        frigate=FrigateSection(
            base_url="http://frigate.test:5000", config_path=config, db_path=frigate_db
        ),
        sidecar=SidecarSection(
            db_path=tmp_path / "sidecar.db", bind_port=5001, require_frigate_auth=False
        ),
        scrub=ScrubSection(
            enabled=True, cache_dir=tmp_path / "scrub", sheet_cols=COLS, sheet_rows=ROWS
        ),
        change=ChangeSection(enabled=True),
    )
    return TestClient(create_app(settings)), settings


def _populate(settings: Settings) -> None:
    # Sheet 1: square appears at frame 5 and leaves at frame 6.
    _publish(settings, T0, _static(5) + [_frame((60, 30))] + _static(6))
    # Sheet 2 (contiguous): static; published but not yet gridded beyond 4 cells.
    _publish(settings, T0 + 12, _static(4))
    change_pass.run_change_pass(settings, now=T0 + 100)
    _publish(settings, T0 + 12, _static(12))  # grew after the pass ran


def test_disabled_answers_not_generated(app_env: tuple[TestClient, Settings]) -> None:
    client, settings = app_env
    settings.change.enabled = False
    r = client.get("/v1/condensed/cam", params={"start": T0, "end": T0 + 24})
    assert r.status_code == 404 and r.json()["detail"]["error"] == "not_generated"
    caps = client.get("/v1/capabilities").json()
    assert caps["change"]["enabled"] is False and caps["condensed"]["enabled"] is False


def test_capabilities_advertise_change(app_env: tuple[TestClient, Settings]) -> None:
    client, _ = app_env
    caps = client.get("/v1/capabilities").json()
    assert caps["change"] == {"enabled": True, "grid_w": 48, "levels": 3}
    assert caps["condensed"]["enabled"] is True
    assert caps["motion"]["noise"] is True


def test_change_index_and_blob(app_env: tuple[TestClient, Settings]) -> None:
    client, settings = app_env
    _populate(settings)
    r = client.get("/v1/scrub/cam/change", params={"start": T0, "end": T0 + 24})
    assert r.status_code == 200, r.text
    body = r.json()
    assert [(g["start"], g["count"]) for g in body["grids"]] == [(T0, 12), (T0 + 12, 4)]
    assert body["missing"] == [{"start": T0 + 16, "end": T0 + 24}]
    url = body["grids"][0]["url"]
    assert url.endswith("-12.chg")

    blob = client.get(url, headers={"Accept-Encoding": "gzip"})
    assert blob.status_code == 200
    assert blob.headers["cache-control"].startswith("public, max-age=31536000")
    # TestClient (httpx) transparently decodes Content-Encoding: gzip.
    decoded = change.decode(blob.content)
    assert len(decoded.records) == 12 and decoded.records[5].hot > 0

    first4 = client.get(url.replace("-12.chg", "-4.chg"), headers={"Accept-Encoding": "identity"})
    assert first4.status_code == 200 and "content-encoding" not in first4.headers
    assert change.decode(first4.content).records == decoded.records[:4]
    assert client.get(url.replace("-12.chg", "-13.chg")).status_code == 404


def test_condensed_endpoint(app_env: tuple[TestClient, Settings]) -> None:
    client, settings = app_env
    _populate(settings)
    r = client.get(
        "/v1/condensed/cam",
        params={"start": T0, "end": T0 + 24, "pad_s": 0, "merge_gap_s": 0, "level": 1},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["interval"] == 1.0 and (body["grid_w"], body["grid_h"]) == (48, 27)
    kinds = [(x["kind"], x["start"] - T0, x["end"] - T0) for x in body["runs"]]
    assert kinds == [
        (UNKNOWN, 0.0, 1.0),  # first frame: no basis
        (STATIC, 1.0, 5.0),
        (CHANGE, 5.0, 7.0),
        (STATIC, 7.0, 16.0),
        (UNKNOWN, 16.0, 24.0),  # published, not gridded yet
    ]
    assert body["kept_frames"] == 2 and body["total_frames"] == 16

    # A region away from the square sees nothing change.
    far = client.get(
        "/v1/condensed/cam",
        params={"start": T0, "end": T0 + 16, "level": 1, "region": "0.0,0.0,0.1,0.1"},
    ).json()
    assert all(x["kind"] != CHANGE for x in far["runs"])


def test_condensed_rejects_bad_requests(app_env: tuple[TestClient, Settings]) -> None:
    client, settings = app_env
    _populate(settings)
    base = {"start": T0, "end": T0 + 24}
    assert client.get("/v1/condensed/cam", params={**base, "level": 4}).status_code == 400
    assert client.get(
        "/v1/condensed/cam", params={**base, "region": "1,2,3"}
    ).status_code == 400
    assert client.get(
        "/v1/condensed/cam", params={"start": T0, "end": T0 + 10 * 86400}
    ).status_code == 400
    assert client.get("/v1/condensed/nope", params=base).status_code == 404


def test_noise_endpoint_and_suppression(app_env: tuple[TestClient, Settings]) -> None:
    client, settings = app_env
    _populate(settings)
    gw, gh = 48, 27
    # A rollup hour in which cell 0 changed in every frame (a "tree").
    counts = [0] * (3 * gw * gh)
    for lv in range(3):
        counts[lv * gw * gh + 0] = 2000
    from array import array

    conn = db.open_sidecar(settings.sidecar.db_path)
    conn.execute(
        "INSERT OR REPLACE INTO change_rollup VALUES (?, ?, 1.0, 'day', ?, ?, 3, 2000, 0, 0, ?)",
        ("cam", T0 - T0 % 3600, gw, gh, change_pass._le(array("H", counts))),
    )
    conn.commit()
    conn.close()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("time.time", lambda: T0 + 100)
        r = client.get("/v1/motion/cam/noise", params={"level": 2})
    assert r.status_code == 200, r.text
    day = r.json()["regimes"]["day"]
    assert day["baseline"] and day["noisy_cells"] == 1 and day["cells"][0] == 1.0


def test_blob_served_gzipped_when_accepted(app_env: tuple[TestClient, Settings]) -> None:
    client, settings = app_env
    _populate(settings)
    url = client.get("/v1/scrub/cam/change", params={"start": T0, "end": T0 + 12}).json()[
        "grids"
    ][0]["url"]
    raw = client.get(url, headers={"Accept-Encoding": "gzip"})
    assert raw.headers.get("content-encoding") == "gzip"
    assert raw.headers.get("vary") == "Accept-Encoding"
    # httpx undoes the Content-Encoding; what it hands back must be the blob.
    assert len(change.decode(raw.content).records) == 12
