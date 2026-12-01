"""Apply, disable, re-enable and remove motion masks (docs/motion-visibility-spec.md §7.6).

Every write goes through Frigate's own `PUT /api/config/set`
(`FrigateClient.set_motion_masks`), never by editing config.yml from here:
Frigate takes its config lock, writes the file in place (it is a single-file
bind mount), validates the whole config and restores the old file on
failure, and applies the camera's motion section live.

Before any write:

* `tuning.apply_enabled` must be on;
* the proposal is recomputed from fresh data and must still match what the
  page showed (so the guard runs again at apply time);
* the camera's *live* motion settings must match config.yml. Frigate
  publishes the motion section as parsed from YAML, so a threshold tuned live
  over MQTT and never saved would silently revert -- refuse instead;
* a copy of config.yml is saved to `tuning.backup_dir`.

After it, the config file is read back to confirm the change landed, and a
`tuning_actions` row records what was done. Nothing is ever undone
automatically; the follow-up only reports.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from marcellus import db
from marcellus.analysis import mask_proposals as mp
from marcellus.frigate_api import FrigateAPIError, FrigateClient

#: Motion settings compared live vs config.yml before a write (see module doc).
_RUNTIME_KEYS = ("threshold", "contour_area", "improve_contrast", "lightning_threshold")
STATES = ("active", "disabled", "removed")


class ApplyError(Exception):
    def __init__(self, code: str, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


ClientFactory = Callable[[Any], FrigateClient]


def _client(settings: Any) -> FrigateClient:
    return FrigateClient(settings.frigate.base_url, verify_tls=settings.frigate.verify_tls)


def _client_factory() -> ClientFactory:
    """Looked up at call time so tests can substitute a fake Frigate."""
    return _client


def backup_dir(settings: Any) -> Path:
    configured = settings.tuning.backup_dir
    return Path(configured) if configured else (
        Path(settings.sidecar.db_path).parent / "frigate-config-backups"
    )


def _load_yaml(config_path: Any) -> dict[str, Any]:
    with Path(config_path).open() as f:
        data = yaml.safe_load(f) or {}
    return data if isinstance(data, dict) else {}


def _raw_masks(config_path: Any, camera: str) -> dict[str, Any]:
    """Every named motion mask on the camera, enabled or not."""
    cam = (_load_yaml(config_path).get("cameras") or {}).get(camera) or {}
    raw = (cam.get("motion") or {}).get("mask")
    return raw if isinstance(raw, dict) else {}


def _runtime_differences(fc: FrigateClient, config_path: Any, camera: str) -> dict[str, Any]:
    cfg = _load_yaml(config_path)
    yaml_motion = {
        **(cfg.get("motion") or {}),
        **(((cfg.get("cameras") or {}).get(camera) or {}).get("motion") or {}),
    }
    try:
        live = fc.config()["cameras"][camera]["motion"]
    except (KeyError, TypeError) as exc:
        raise ApplyError("camera_unknown", f"Frigate has no camera {camera!r}", 404) from exc
    return {
        k: {"live": live.get(k), "config": yaml_motion.get(k)}
        for k in _RUNTIME_KEYS
        if k in yaml_motion and live.get(k) != yaml_motion.get(k)
    }


def _require_runtime_matches(fc: FrigateClient, config_path: Any, camera: str) -> None:
    diffs = _runtime_differences(fc, config_path, camera)
    if diffs:
        detail = ", ".join(
            f"{k} live {v['live']} vs config {v['config']}" for k, v in diffs.items()
        )
        raise ApplyError(
            "runtime_motion_differs",
            f"{camera}'s live motion settings differ from config.yml ({detail}). Writing a "
            "mask would reset them to the config values. Save or revert the live change "
            "in Frigate first.",
        )


def _backup(settings: Any, camera: str, now: float) -> Path:
    folder = backup_dir(settings)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(now))
    dest = folder / f"{stamp}-{camera}.yml"
    n = 1
    while dest.exists():
        n += 1
        dest = folder / f"{stamp}-{camera}-{n}.yml"
    shutil.copy2(settings.frigate.config_path, dest)
    return dest


def _next_names(existing: set[str], n: int) -> list[str]:
    used = {
        int(name.rsplit("_", 1)[-1])
        for name in existing
        if name.startswith("marcellus_") and name.rsplit("_", 1)[-1].isdigit()
    }
    out: list[str] = []
    k = 1
    while len(out) < n:
        if k not in used:
            out.append(f"marcellus_{k}")
        k += 1
    return out


def _row(conn: sqlite3.Connection, action_id: int) -> dict[str, Any]:
    r = conn.execute("SELECT * FROM tuning_actions WHERE id = ?", (action_id,)).fetchone()
    if r is None:
        raise ApplyError("not_found", f"no action {action_id}", 404)
    d = dict(r)
    d["masks"] = json.loads(d["masks"])
    d["payload"] = json.loads(d["payload"])
    d["preview"] = json.loads(d["preview"]) if d["preview"] else None
    d["followup"] = json.loads(d["followup"]) if d["followup"] else None
    return d


def list_actions(conn: sqlite3.Connection, camera: str) -> list[dict[str, Any]]:
    ids = [
        r[0] for r in conn.execute(
            "SELECT id FROM tuning_actions WHERE camera = ? ORDER BY ts DESC", (camera,)
        )
    ]
    return [_row(conn, i) for i in ids]


def apply_proposal(
    settings: Any,
    camera: str,
    proposal_id: str,
    coordinates: list[str],
    *,
    applied_by: str = "web",
    client: ClientFactory | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    client = client or _client_factory()
    if not settings.tuning.apply_enabled:
        raise ApplyError("apply_disabled", "tuning.apply_enabled is off", 403)
    now = now if now is not None else time.time()
    sidecar = db.open_sidecar(settings.sidecar.db_path)
    frigate = db.open_frigate_ro(settings.frigate.db_path)
    try:
        fresh = mp.propose(settings, sidecar, frigate, camera, now=now)
        match = next((p for p in fresh.proposals if p.id == proposal_id), None)
        if match is None or match.coordinates() != list(coordinates):
            raise ApplyError(
                "proposal_changed",
                "This proposal changed since the page loaded (new history or a new "
                "sighting). Reload the page and check it again.",
            )
        preview = mp.preview(settings, sidecar, frigate, fresh, now=now)
    finally:
        frigate.close()

    config_path = settings.frigate.config_path
    try:
        with client(settings) as fc:
            _require_runtime_matches(fc, config_path, camera)
            names = _next_names(set(_raw_masks(config_path, camera)), len(coordinates))
            masks: dict[str, dict[str, Any] | None] = {
                name: {
                    "friendly_name": f"marcellus: always-changing area ({proposal_id})",
                    "enabled": True,
                    "coordinates": coords,
                }
                for name, coords in zip(names, coordinates, strict=True)
            }
            backup = _backup(settings, camera, now)
            fc.set_motion_masks(camera, masks)
    except FrigateAPIError as exc:
        sidecar.close()
        raise ApplyError(
            "frigate_refused", f"Frigate did not accept the change: {exc}", 502
        ) from exc

    written = _raw_masks(config_path, camera)
    missing = [
        n for n, m in masks.items()
        if not isinstance(written.get(n), dict)
        or str(written[n].get("coordinates")) != (m or {}).get("coordinates")
    ]
    if missing:
        sidecar.close()
        raise ApplyError(
            "not_verified",
            f"Frigate reported success but config.yml does not show {', '.join(missing)}. "
            f"The config from before is saved at {backup}.",
            502,
        )
    try:
        cur = sidecar.execute(
            "INSERT INTO tuning_actions (ts, camera, kind, masks, payload, preview, backup_path, "
            "state, state_ts, applied_by) VALUES (?, ?, 'mask', ?, ?, ?, ?, 'active', ?, ?)",
            (now, camera, json.dumps(names),
             json.dumps({n: (m or {}).get("coordinates") for n, m in masks.items()}),
             json.dumps(preview), str(backup), now, applied_by),
        )
        sidecar.commit()
        return _row(sidecar, int(cur.lastrowid or 0))
    finally:
        sidecar.close()


def set_state(
    settings: Any,
    action_id: int,
    state: str,
    *,
    client: ClientFactory | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Disable, re-enable or remove the masks one apply created."""
    client = client or _client_factory()
    if not settings.tuning.apply_enabled:
        raise ApplyError("apply_disabled", "tuning.apply_enabled is off", 403)
    if state not in STATES:
        raise ApplyError("bad_state", f"state must be one of {', '.join(STATES)}", 400)
    now = now if now is not None else time.time()
    sidecar = db.open_sidecar(settings.sidecar.db_path)
    try:
        row = _row(sidecar, action_id)
        if row["state"] == "removed":
            raise ApplyError("already_removed", "These masks were already removed.")
        if row["state"] == state:
            return row
        camera = row["camera"]
        config_path = settings.frigate.config_path
        present = _raw_masks(config_path, camera)
        names = [n for n in row["masks"] if n in present]
        if not names and state != "removed":
            raise ApplyError(
                "masks_gone",
                "These masks are no longer in Frigate's config (removed outside "
                "marcellus).",
            )
        masks: dict[str, dict[str, Any] | None]
        if state == "removed":
            masks = {n: None for n in names}
        else:
            masks = {n: {"enabled": state == "active"} for n in names}
        if masks:
            try:
                with client(settings) as fc:
                    _require_runtime_matches(fc, config_path, camera)
                    _backup(settings, camera, now)
                    fc.set_motion_masks(camera, masks)
            except FrigateAPIError as exc:
                raise ApplyError(
                    "frigate_refused", f"Frigate did not accept the change: {exc}", 502
                ) from exc
            after = _raw_masks(config_path, camera)
            bad = [
                n for n in names
                if (state == "removed" and n in after)
                or (state != "removed" and (after.get(n) or {}).get("enabled", True)
                    is not (state == "active"))
            ]
            if bad:
                raise ApplyError(
                    "not_verified",
                    f"Frigate reported success but config.yml still shows {', '.join(bad)} "
                    "unchanged.",
                    502,
                )
        sidecar.execute(
            "UPDATE tuning_actions SET state = ?, state_ts = ? WHERE id = ?",
            (state, now, action_id),
        )
        sidecar.commit()
        return _row(sidecar, action_id)
    finally:
        sidecar.close()


def _motion_rate(conn: sqlite3.Connection, camera: str, a: float, b: float) -> float | None:
    row = conn.execute(
        "SELECT SUM(motion), SUM(duration) FROM recordings WHERE camera = ? "
        "AND start_time >= ? AND start_time < ?",
        (camera, a, b),
    ).fetchone()
    if not row or not row[1]:
        return None
    return float(row[0] or 0) / float(row[1])


def followup(
    settings: Any,
    sidecar: sqlite3.Connection,
    frigate: sqlite3.Connection,
    action: dict[str, Any],
    *,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Once `tuning.followup_h` has passed: Frigate's motion per recorded
    second and tracked objects of the guarded labels, the same span before
    vs after the apply. Stored on the action the first time it is measured.

    `check` lists what looks wrong: tracked objects down by 30% or more (5+
    before) -- a mask may be hiding something -- or motion not down at all.
    It is a notice; nothing is undone automatically.
    """
    if action.get("followup"):
        return dict(action["followup"])
    now = now if now is not None else time.time()
    h = settings.tuning.followup_h * 3600
    ts = action["ts"]
    if now < ts + h:
        return None
    camera = action["camera"]
    cfg = mp.camera_config(settings.frigate.config_path, camera)
    labels = set(mp.CORE_GUARD_LABELS) | set(cfg.explicit_track if cfg else ()) | set(
        settings.tuning.extra_guard_labels
    )
    marks = ",".join("?" * len(labels))

    def objects(a: float, b: float) -> int:
        row = frigate.execute(
            f"SELECT COUNT(*) FROM event WHERE camera = ? AND start_time >= ? "  # noqa: S608
            f"AND start_time < ? AND label IN ({marks})",
            (camera, a, b, *sorted(labels)),
        ).fetchone()
        return int(row[0]) if row else 0

    rate_before = _motion_rate(frigate, camera, ts - h, ts)
    rate_after = _motion_rate(frigate, camera, ts, ts + h)
    obj_before, obj_after = objects(ts - h, ts), objects(ts, ts + h)
    before = {"motion_rate": rate_before, "objects": obj_before}
    after = {"motion_rate": rate_after, "objects": obj_after}
    check = []
    if obj_before >= 5 and obj_after < 0.7 * obj_before:
        check.append("objects_down")
    if rate_before is not None and rate_after is not None and rate_after >= rate_before:
        check.append("motion_not_down")
    result = {"hours": settings.tuning.followup_h, "before": before, "after": after, "check": check}
    sidecar.execute(
        "UPDATE tuning_actions SET followup = ? WHERE id = ?", (json.dumps(result), action["id"])
    )
    sidecar.commit()
    return result
