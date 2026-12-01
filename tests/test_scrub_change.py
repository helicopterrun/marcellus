"""Per-frame change grids (scrub/change.py) and the pass that writes them
(scrub/change_pass.py). docs/motion-visibility-spec.md §3."""

from __future__ import annotations

import io
import sqlite3
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from marcellus import db
from marcellus.config import ChangeSection, FrigateSection, ScrubSection, Settings, SidecarSection
from marcellus.scrub import change, change_pass, grid

P = change.ChangeParams(levels=(20, 35, 60), min_fraction=0.08)
GW, GH = 48, 27
CELL_W, CELL_H = 192, 108  # 4 px per grid cell, like 480x270 after the work downscale


def _frame(
    square: tuple[int, int] | None = None, *, base: int = 90, color: bool = True
) -> Image.Image:
    im = Image.new("RGB", (CELL_W, CELL_H), (base, base + 30, base - 30) if color else (base,) * 3)
    d = ImageDraw.Draw(im)
    # Static texture so a frame is not a flat field.
    for x in range(0, CELL_W, 24):
        d.line([(x, 0), (x, CELL_H)], fill=(base + 40, base + 40, base + 40), width=2)
    if square is not None:
        x, y = square
        d.rectangle([x, y, x + 15, y + 15], fill=(250, 250, 250))
    return im


def _prep(im: Image.Image) -> change.Prepared:
    return change.prepare(im, GW, GH, P)


def _jpeg(im: Image.Image, q: int = 85) -> Image.Image:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=q)
    buf.seek(0)
    return Image.open(buf).convert("RGB")


# ---- pure computation -------------------------------------------------------


def test_grid_follows_cell_aspect() -> None:
    assert change.grid_shape(480, 270, 48) == (48, 27)
    assert change.grid_shape(480, 360, 48) == (48, 36)


def test_no_predecessor_has_no_basis() -> None:
    r = change.compare(None, _prep(_frame()), P)
    assert r.status == change.STATUS_NO_BASIS and r.cells == b""


def test_identical_frames_have_no_change_even_after_jpeg_reencode() -> None:
    im = _frame()
    r = change.compare(_prep(im), _prep(_jpeg(im, 60)), P)
    assert r.status == change.STATUS_OK
    assert r.hot == 0


def test_moving_square_lights_only_its_cells() -> None:
    r = change.compare(_prep(_frame((20, 20))), _prep(_frame((120, 60))), P)
    assert r.status == change.STATUS_OK
    hot = {i for i, v in enumerate(r.cells) if v}
    assert hot
    for i in hot:
        row, col = divmod(i, GW)
        # Square spans 16 px = 4 grid cells; old position cols 5-8 rows 5-8,
        # new position cols 30-33 rows 15-18 (allow one cell of edge bleed).
        in_old = 4 <= col <= 9 and 4 <= row <= 9
        in_new = 29 <= col <= 34 and 14 <= row <= 19
        assert in_old or in_new, (row, col)
    assert r.score == 3  # white on grey is a large diff


def test_global_brightness_jump_is_flagged_not_gridded() -> None:
    r = change.compare(_prep(_frame(base=60)), _prep(_frame(base=150)), P)
    assert r.status == change.STATUS_GLOBAL_CHANGE and r.cells == b""


def test_small_exposure_drift_is_normalised_away() -> None:
    a = _frame(base=100)
    b = a.point(lambda v: min(255, round(v * 1.08)))
    assert change.compare(_prep(a), _prep(b), P).hot == 0


def test_grey_frame_reads_as_night() -> None:
    assert _prep(_frame(color=False)).night
    assert not _prep(_frame(color=True)).night


def test_blob_round_trip_truncate_and_append() -> None:
    recs = [
        change.compare(None, _prep(_frame()), P),
        change.compare(_prep(_frame((20, 20))), _prep(_frame((120, 60))), P),
        change.Record(change.STATUS_GLOBAL_CHANGE, True, b""),
    ]
    blob = change.encode(recs, GW, GH, 3)
    assert len(blob) == change.HEADER_SIZE + 3 * change.record_size(GW, GH)
    out = change.decode(blob)
    assert (out.grid_w, out.grid_h, out.levels) == (GW, GH, 3)
    assert out.records == recs

    first = change.truncate(blob, 1)
    assert change.decode(first).records == recs[:1]
    grown = change.append(first, recs[1:], GW, GH, 3)
    assert grown == blob  # appending never rewrites earlier records
    with pytest.raises(ValueError):
        change.append(first, recs[1:], GW, 36, 3)


# ---- the pass ---------------------------------------------------------------

COLS, ROWS = 4, 3


@pytest.fixture
def env(tmp_path: Path) -> Settings:
    return Settings(
        frigate=FrigateSection(
            base_url="http://frigate.test:5000", config_path=tmp_path / "cfg.yml",
            db_path=tmp_path / "frigate.db",
        ),
        sidecar=SidecarSection(db_path=tmp_path / "sidecar.db", bind_port=5001),
        scrub=ScrubSection(
            enabled=True, cache_dir=tmp_path / "scrub", sheet_cols=COLS, sheet_rows=ROWS,
        ),
        change=ChangeSection(enabled=True),
    )


def _publish(
    settings: Settings, start: float, frames: list[Image.Image], *, interval: float = 1.0,
    camera: str = "cam",
) -> None:
    """Write a sheet image the way the tiler lays it out, plus its index row."""
    canvas = Image.new("RGB", (COLS * CELL_W, ROWS * CELL_H))
    for i, im in enumerate(frames):
        row, col = divmod(i, COLS)
        canvas.paste(im, (col * CELL_W, row * CELL_H))
    rel = grid.sheet_rel_path(camera, interval, start, len(frames))
    path = settings.scrub.cache_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(path, "JPEG", quality=85)
    conn = db.open_sidecar(settings.sidecar.db_path)
    db.upsert_scrub_sheet(
        conn, camera=camera, start_ts=start, interval_s=interval, cols=COLS, rows=ROWS,
        cell_w=CELL_W, cell_h=CELL_H, count=len(frames), path=rel,
        complete=len(frames) == COLS * ROWS,
    )
    conn.commit()
    conn.close()


def _blob(settings: Settings, start: float, interval: float = 1.0) -> change.Blob:
    path = settings.scrub.cache_dir / change_pass.change_rel_path("cam", interval, start)
    return change.decode(change_pass.read_blob(path))


def _static(n: int) -> list[Image.Image]:
    return [_frame() for _ in range(n)]


T0 = 1_796_140_800.0


def test_pass_covers_sheet_and_chains_contiguous_sheets(env: Settings) -> None:
    _publish(env, T0, _static(12))
    _publish(env, T0 + 12, [_frame((20, 20))] + _static(11))
    stats = change_pass.run_change_pass(env, now=T0 + 100)
    assert (stats.sheets, stats.frames, stats.errors) == (2, 24, 0)

    first = _blob(env, T0).records
    assert first[0].status == change.STATUS_NO_BASIS
    assert all(r.status == change.STATUS_OK and r.hot == 0 for r in first[1:])
    # Cell 0 of the second sheet diffs against the first sheet's last cell.
    second = _blob(env, T0 + 12).records
    assert second[0].status == change.STATUS_OK and second[0].hot > 0
    assert second[1].hot > 0  # the square left again
    # Nothing left to do on a second run.
    again = change_pass.run_change_pass(env, now=T0 + 100)
    assert again.sheets == 0


def test_gap_between_sheets_gives_no_basis(env: Settings) -> None:
    _publish(env, T0, _static(12))
    _publish(env, T0 + 40, _static(12))  # 28 s gap
    change_pass.run_change_pass(env, now=T0 + 100)
    assert _blob(env, T0 + 40).records[0].status == change.STATUS_NO_BASIS


def test_growing_sheet_appends_without_rewriting(env: Settings) -> None:
    frames = _static(3) + [_frame((60, 30))] + _static(8)
    _publish(env, T0, frames[:5])
    change_pass.run_change_pass(env, now=T0 + 100)
    early = change_pass.read_blob(env.scrub.cache_dir / change_pass.change_rel_path("cam", 1.0, T0))
    _publish(env, T0, frames)  # the next version of the same sheet
    change_pass.run_change_pass(env, now=T0 + 100)
    late = change_pass.read_blob(env.scrub.cache_dir / change_pass.change_rel_path("cam", 1.0, T0))
    assert change.truncate(late, 5) == early
    recs = change.decode(late).records
    assert len(recs) == 12
    assert recs[3].hot and recs[4].hot and not recs[5].hot


def test_derived_tiers_get_no_grids(env: Settings) -> None:
    _publish(env, T0, _static(12), interval=60.0)
    stats = change_pass.run_change_pass(env, now=T0 + 100)
    assert stats.sheets == 0


def test_rollup_counts_frames_and_hot_cells(env: Settings) -> None:
    _publish(env, T0, [_frame((20, 20)), _frame((120, 60))] + _static(10))
    change_pass.run_change_pass(env, now=T0 + 100)
    conn = db.open_sidecar(env.sidecar.db_path)
    rows = conn.execute("SELECT * FROM change_rollup").fetchall()
    conn.close()
    assert len(rows) == 1 and rows[0]["regime"] == "day"
    assert rows[0]["hour_ts"] == T0 - T0 % 3600
    assert (rows[0]["frames"], rows[0]["nobasis_frames"]) == (11, 1)
    counts = change_pass._from_le(rows[0]["counts"])
    n = GW * GH
    assert len(counts) == 3 * n
    level1 = counts[:n]
    # Frame 0 has no basis, so the first square's cell (row 6, col 6) counts
    # once (it leaves at frame 1); the second square's (row 16, col 31) counts
    # twice (arrives at frame 1, leaves at frame 2).
    assert level1[6 * GW + 6] == 1
    assert level1[16 * GW + 31] == 2
    assert level1[0] == 0


def test_prune_removes_blobs_of_dropped_sheets(env: Settings) -> None:
    _publish(env, T0, _static(12))
    change_pass.run_change_pass(env, now=T0 + 100)
    blob = env.scrub.cache_dir / change_pass.change_rel_path("cam", 1.0, T0)
    assert blob.exists()
    conn = db.open_sidecar(env.sidecar.db_path)
    conn.execute("DELETE FROM scrub_sheets")
    conn.commit()
    conn.close()
    stats = change_pass.run_change_pass(env, now=T0 + 100)
    assert stats.pruned["blobs_deleted"] == 1
    assert not blob.exists()


def test_budget_stops_early_and_reports_backlog(env: Settings) -> None:
    _publish(env, T0, _static(12))
    _publish(env, T0 + 12, _static(12))
    stats = change_pass.run_change_pass(env, now=T0 + 100, budget_s=0.0)
    assert stats.deadline_hit and stats.pending_after == 2 and stats.sheets == 0


def test_missing_sheet_file_is_skipped_not_fatal(env: Settings) -> None:
    _publish(env, T0, _static(12))
    conn = db.open_sidecar(env.sidecar.db_path)
    path = conn.execute("SELECT path FROM scrub_sheets").fetchone()["path"]
    conn.close()
    (env.scrub.cache_dir / path).unlink()
    stats = change_pass.run_change_pass(env, now=T0 + 100)
    assert (stats.missing_sheet_files, stats.errors, stats.sheets) == (1, 0, 0)


def test_levels_validation() -> None:
    with pytest.raises(ValueError):
        ChangeSection(levels=[35, 20])
    with pytest.raises(ValueError):
        ChangeSection(levels=[10, 20, 30, 40])


def test_schema_tables_exist(tmp_path: Path) -> None:
    conn = db.open_sidecar(tmp_path / "s.db")
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert {"change_sheets", "change_rollup"} <= names
    sqlite3.connect(tmp_path / "s.db").close()
