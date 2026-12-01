"""Applying, disabling and removing motion masks (analysis/mask_apply.py) and
the /tuning/masks POST routes. docs/motion-visibility-spec.md §7.6.

A fake Frigate stands in for `PUT /api/config/set`: it merges `config_data`
into config.yml the way Frigate does (a None value deletes the key) and
reports success, so the code's own read-back verification is exercised too.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from marcellus import db
from marcellus.analysis import mask_apply
from marcellus.analysis import mask_proposals as mp
from marcellus.config import TuningSection
from marcellus.frigate_api import FrigateAPIError
from marcellus.server import create_app
from tests.test_mask_proposals import CONFIG, T0, _seed, _settings

config_path = pytest.fixture(lambda tmp_path: _write_config(tmp_path))  # noqa: E731


def _write_config(tmp_path: Path) -> Path:
    p = tmp_path / "config.yml"
    p.write_text(yaml.safe_dump(CONFIG))
    return p


class FakeFrigate:
    def __init__(self, config_path: Path, *, live: dict[str, Any] | None = None,
                 refuse: bool = False, ignore_writes: bool = False) -> None:
        self.config_path = config_path
        self.live = live or {}
        self.refuse = refuse
        self.ignore_writes = ignore_writes
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __enter__(self) -> FakeFrigate:
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def config(self) -> dict[str, Any]:
        data = yaml.safe_load(self.config_path.read_text())
        cams = {}
        for cam, c in data["cameras"].items():
            motion = {**(data.get("motion") or {}), **((c or {}).get("motion") or {})}
            motion.update(self.live.get(cam, {}))
            cams[cam] = {"motion": {k: v for k, v in motion.items() if k != "mask"}}
        return {"cameras": cams}

    def set_motion_masks(self, camera: str, masks: dict[str, Any]) -> None:
        self.calls.append((camera, masks))
        if self.refuse:
            raise FrigateAPIError("PUT /api/config/set: HTTP 400 invalid")
        if self.ignore_writes:
            return
        data = yaml.safe_load(self.config_path.read_text())
        cam = data["cameras"].setdefault(camera, {}) or {}
        existing = (cam.setdefault("motion", {}) or {}).setdefault("mask", {})
        if not isinstance(existing, dict):
            existing = cam["motion"]["mask"] = {}
        for name, value in masks.items():
            if value is None:
                existing.pop(name, None)
            else:
                existing.setdefault(name, {}).update(value)
        self.config_path.write_text(yaml.safe_dump(data))


@pytest.fixture
def env(tmp_path: Path, config_path: Path) -> tuple[Any, FakeFrigate]:
    settings = _settings(tmp_path, config_path)
    settings.tuning = TuningSection(apply_enabled=True, backup_dir=tmp_path / "backups")
    _seed(tmp_path, settings)
    return settings, FakeFrigate(config_path)


def _proposal(settings: Any) -> mp.Proposal:
    sc = db.open_sidecar(settings.sidecar.db_path)
    fr = db.open_frigate_ro(settings.frigate.db_path)
    try:
        r = mp.propose(settings, sc, fr, "cam", now=T0)
    finally:
        sc.close()
        fr.close()
    assert r.proposals
    return r.proposals[0]


def _masks(settings: Any) -> dict[str, Any]:
    data = yaml.safe_load(Path(settings.frigate.config_path).read_text())
    return data["cameras"]["cam"]["motion"]["mask"]


def _apply(settings: Any, fake: FakeFrigate, p: mp.Proposal, **kw: Any) -> dict[str, Any]:
    return mask_apply.apply_proposal(
        settings, "cam", p.id, p.coordinates(), client=lambda _s: fake, now=T0, **kw
    )


def test_apply_writes_backs_up_and_records(env: tuple[Any, FakeFrigate]) -> None:
    settings, fake = env
    original = Path(settings.frigate.config_path).read_text()
    p = _proposal(settings)
    row = _apply(settings, fake, p)
    assert row["state"] == "active" and row["masks"] == ["marcellus_1"]
    masks = _masks(settings)
    assert masks["marcellus_1"]["enabled"] is True
    assert masks["marcellus_1"]["coordinates"] == p.coordinates()[0]
    assert "old" in masks  # untouched
    assert Path(row["backup_path"]).read_text() == original
    assert row["preview"]["cells"] == len(p.cells)
    # The applied cells now count as masked, so they aren't proposed again.
    assert all(q.cells != p.cells for q in _proposal_or_none(settings))


def _proposal_or_none(settings: Any) -> list[mp.Proposal]:
    sc = db.open_sidecar(settings.sidecar.db_path)
    fr = db.open_frigate_ro(settings.frigate.db_path)
    try:
        return mp.propose(settings, sc, fr, "cam", now=T0).proposals
    finally:
        sc.close()
        fr.close()


def test_names_never_collide(env: tuple[Any, FakeFrigate]) -> None:
    settings, fake = env
    fake.set_motion_masks("cam", {"marcellus_1": {"coordinates": "0,0,0.1,0,0.1,0.1",
                                                  "enabled": False}})
    fake.calls.clear()
    row = _apply(settings, fake, _proposal(settings))
    assert row["masks"] == ["marcellus_2"]


def test_refusals_write_nothing(env: tuple[Any, FakeFrigate], tmp_path: Path) -> None:
    settings, fake = env
    p = _proposal(settings)
    before = Path(settings.frigate.config_path).read_text()

    with pytest.raises(mask_apply.ApplyError) as e:
        mask_apply.apply_proposal(
            settings, "cam", p.id, ["0,0,1,0,1,1"], client=lambda _s: fake, now=T0
        )
    assert e.value.code == "proposal_changed"

    fake.live = {"cam": {"threshold": 99}}
    settings.frigate.config_path.write_text(
        yaml.safe_dump({**CONFIG, "motion": {"threshold": 30}})
    )
    with pytest.raises(mask_apply.ApplyError) as e:
        _apply(settings, fake, p)
    assert e.value.code == "runtime_motion_differs" and "threshold" in e.value.message
    settings.frigate.config_path.write_text(before)
    fake.live = {}

    settings.tuning.apply_enabled = False
    with pytest.raises(mask_apply.ApplyError) as e:
        _apply(settings, fake, p)
    assert e.value.code == "apply_disabled" and e.value.status == 403
    settings.tuning.apply_enabled = True

    assert fake.calls == []
    assert not (tmp_path / "backups").exists()
    assert Path(settings.frigate.config_path).read_text() == before


def test_frigate_refusal_and_unverified_write(env: tuple[Any, FakeFrigate]) -> None:
    settings, fake = env
    p = _proposal(settings)
    fake.refuse = True
    with pytest.raises(mask_apply.ApplyError) as e:
        _apply(settings, fake, p)
    assert e.value.code == "frigate_refused" and e.value.status == 502
    fake.refuse, fake.ignore_writes = False, True
    with pytest.raises(mask_apply.ApplyError) as e:
        _apply(settings, fake, p)
    assert e.value.code == "not_verified" and "saved at" in e.value.message
    sc = db.open_sidecar(settings.sidecar.db_path)
    assert sc.execute("SELECT COUNT(*) FROM tuning_actions").fetchone()[0] == 0
    sc.close()


def test_disable_enable_remove(env: tuple[Any, FakeFrigate]) -> None:
    settings, fake = env
    row = _apply(settings, fake, _proposal(settings))
    client = {"client": lambda _s: fake, "now": T0 + 60}
    assert mask_apply.set_state(settings, row["id"], "disabled", **client)["state"] == "disabled"
    assert _masks(settings)["marcellus_1"]["enabled"] is False
    assert mask_apply.set_state(settings, row["id"], "active", **client)["state"] == "active"
    assert _masks(settings)["marcellus_1"]["enabled"] is True
    assert mask_apply.set_state(settings, row["id"], "removed", **client)["state"] == "removed"
    assert "marcellus_1" not in _masks(settings)
    with pytest.raises(mask_apply.ApplyError) as e:
        mask_apply.set_state(settings, row["id"], "active", **client)
    assert e.value.code == "already_removed"
    with pytest.raises(mask_apply.ApplyError) as e:
        mask_apply.set_state(settings, row["id"], "bogus", **client)
    assert e.value.code == "bad_state"


def test_followup_flags_fewer_objects(env: tuple[Any, FakeFrigate]) -> None:
    settings, fake = env
    row = _apply(settings, fake, _proposal(settings))
    fr = sqlite3.connect(settings.frigate.db_path)
    h = settings.tuning.followup_h * 3600
    for i in range(10):  # 10 more people before (the seed has 2), 2 after
        fr.execute(
            "INSERT INTO event (id, camera, label, start_time) VALUES (?, 'cam', 'person', ?)",
            (f"b{i}", T0 - h + 60 * i),
        )
    for i in range(2):
        fr.execute(
            "INSERT INTO event (id, camera, label, start_time) VALUES (?, 'cam', 'person', ?)",
            (f"a{i}", T0 + 60 * i),
        )
    for i, (st, motion) in enumerate(((T0 - 600, 100), (T0 + 600, 40))):
        fr.execute(
            "INSERT INTO recordings (id, camera, path, start_time, end_time, duration, "
            "motion, segment_size) VALUES (?, 'cam', '/x', ?, ?, 10, ?, 1)",
            (f"r{i}", st, st + 10, motion),
        )
    fr.commit()
    fr.close()
    sc = db.open_sidecar(settings.sidecar.db_path)
    fro = db.open_frigate_ro(settings.frigate.db_path)
    try:
        action = mask_apply.list_actions(sc, "cam")[0]
        assert mask_apply.followup(settings, sc, fro, action, now=T0 + 60) is None
        f = mask_apply.followup(settings, sc, fro, action, now=T0 + h + 1)
        assert f is not None
        assert (f["before"]["objects"], f["after"]["objects"]) == (12, 2)
        assert f["check"] == ["objects_down"]  # motion did go down (10/s -> 4/s)
        assert mask_apply.list_actions(sc, "cam")[0]["followup"] == f  # stored
    finally:
        sc.close()
        fro.close()
    assert row["id"] == action["id"]


def test_routes(env: tuple[Any, FakeFrigate], monkeypatch: pytest.MonkeyPatch) -> None:
    settings, fake = env
    monkeypatch.setattr(mask_apply, "_client", lambda _s: fake)
    monkeypatch.setattr("time.time", lambda: T0)
    client = TestClient(create_app(settings))
    page = client.get("/tuning/masks", params={"camera": "cam"}).text
    assert 'class="btn mk-apply"' in page
    p = _proposal(settings)
    r = client.post("/tuning/masks/apply", json={
        "camera": "cam", "proposal": p.id, "coordinates": p.coordinates(),
    })
    assert r.status_code == 200, r.text
    action = r.json()["id"]
    page = client.get("/tuning/masks", params={"camera": "cam", "t": "1"}).text
    assert "Applied from this page" in page and "marcellus_1" in page
    r = client.post(f"/tuning/masks/actions/{action}", json={"state": "disabled"})
    assert r.status_code == 200 and r.json()["state"] == "disabled"
    bad = client.post("/tuning/masks/apply", json={"camera": "cam"})
    assert bad.status_code == 422
    stale = client.post("/tuning/masks/apply", json={
        "camera": "cam", "proposal": p.id, "coordinates": ["0,0,1,0,1,1"],
    })
    assert stale.status_code == 409 and stale.json()["detail"]["error"] == "proposal_changed"
    assert client.post("/tuning/masks/actions/999", json={"state": "active"}).status_code == 404


def test_apply_button_hidden_when_disabled(env: tuple[Any, FakeFrigate],
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    settings, _ = env
    settings.tuning.apply_enabled = False
    monkeypatch.setattr("time.time", lambda: T0)
    # Its own URL: the page cache is keyed by URL and shared across apps.
    page = TestClient(create_app(settings)).get(
        "/tuning/masks", params={"camera": "cam", "t": "off"}
    ).text
    assert "mk-apply" not in page and "apply_enabled</code> is off" in page
