"""`_scrub_status` lists only cameras Frigate has now: a removed camera's
buckets linger until retention, and its frozen `generated_through` must not
read as days of live-edge lag on the status page's "Worst lag" tile."""

from __future__ import annotations

import time
from pathlib import Path

from marcellus import db
from marcellus.config import FrigateSection, ScrubSection, Settings, SidecarSection
from marcellus.routes.status import _scrub_status


def _settings(
    tmp_path: Path, sidecar_db_path: Path, frigate_db_path: Path, cfg_text: str
) -> Settings:
    cfg = tmp_path / "frigate-config.yml"
    cfg.write_text(cfg_text)
    return Settings(
        frigate=FrigateSection(
            base_url="http://frigate.test:5000", config_path=cfg, db_path=frigate_db_path
        ),
        sidecar=SidecarSection(db_path=sidecar_db_path, bind_port=5001, require_frigate_auth=False),
        scrub=ScrubSection(enabled=True, cache_dir=tmp_path / "scrub"),
    )


def _seed(sidecar_db_path: Path, now: float) -> None:
    conn = db.open_sidecar(sidecar_db_path)
    try:
        rows = [("front", now - 30), ("removed", now - 5 * 86400)]
        for cam, through in rows:
            conn.execute(
                "INSERT INTO scrub_buckets (camera, start_ts, end_ts, interval_s, width, height,"
                " generated_through) VALUES (?, ?, ?, 5.0, 480, 270, ?)",
                (cam, through - 60, through, through),
            )
        conn.commit()
    finally:
        conn.close()


def test_removed_camera_is_left_out(
    tmp_path: Path, sidecar_db_path: Path, frigate_db_path: Path
) -> None:
    now = time.time()
    settings = _settings(
        tmp_path, sidecar_db_path, frigate_db_path, "cameras:\n  front:\n    enabled: true\n"
    )
    _seed(sidecar_db_path, now)
    cams = _scrub_status(settings, now, None)["cameras"]
    assert [c["camera"] for c in cams] == ["front"]
    assert cams[0]["lag_s"] == 30.0


def test_unreadable_config_keeps_every_camera(
    tmp_path: Path, sidecar_db_path: Path, frigate_db_path: Path
) -> None:
    now = time.time()
    settings = _settings(tmp_path, sidecar_db_path, frigate_db_path, "not: [valid")
    _seed(sidecar_db_path, now)
    cams = _scrub_status(settings, now, None)["cameras"]
    assert sorted(c["camera"] for c in cams) == ["front", "removed"]
