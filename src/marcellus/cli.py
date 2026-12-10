"""Top-level CLI for Marcellus."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from typing import Annotated, Any

import typer

from marcellus import __version__
from marcellus.config import load_settings
from marcellus.tables import render_table

app = typer.Typer(
    name="fsc",
    help="Marcellus: triage UI + read-only analysis for Frigate NVR.",
    no_args_is_help=True,
    # A crash must never print local variables: `init` holds the MQTT password.
    pretty_exceptions_show_locals=False,
)

triage_app = typer.Typer(help="Sample borderline events and record tp/fp/skip labels.")
analysis_app = typer.Typer(help="Read-only analyses over Frigate's DB and live API.")
face_capture_app = typer.Typer(
    help="High-res cross-camera face capture: grab the ID camera's full-res frame "
    "when a front camera sees a person."
)
wildlife_app = typer.Typer(
    help="Wildlife finder: MegaDetector + SpeciesNet over segments where Frigate "
    "tracked nothing."
)
face_enrich_app = typer.Typer(help="Face enrichment: the identities behind /enrich/clusters.")
scrub_app = typer.Typer(help="Uniform-cadence scrub-cache generation (sprite sheets).")
encounters_app = typer.Typer(help="Encounters: linked chains of Frigate review segments.")
app.add_typer(triage_app, name="triage")
app.add_typer(analysis_app, name="analysis")
app.add_typer(face_capture_app, name="face-capture")
app.add_typer(face_enrich_app, name="face-enrich")
app.add_typer(wildlife_app, name="wildlife")
app.add_typer(scrub_app, name="scrub")
app.add_typer(encounters_app, name="encounters")


@app.command()
def serve() -> None:
    """Run the HTTP server."""
    from marcellus.server import run

    run()


@app.command()
def watchdog() -> None:
    """Run the Frigate health watchdog (restarts the container on a hung backend)."""
    from marcellus.watchdog import run_watchdog

    raise typer.Exit(code=run_watchdog(load_settings()))


@app.command()
def init(
    output: str = typer.Option(
        "config/sidecar.yml", "--output", "-o", help="Where to write the config file."
    ),
    frigate_url: str | None = typer.Option(
        None, help="Frigate's unauthenticated API origin, e.g. http://frigate.lan:5000"
    ),
    proxy_url: str | None = typer.Option(
        None, help="Frigate's AUTHENTICATED origin, e.g. http://frigate.lan:8971"
    ),
    frigate_config: str | None = typer.Option(
        None, help="Path to Frigate's config.yml as seen by the sidecar (found if omitted)."
    ),
    frigate_db: str | None = typer.Option(
        None, help="Path to Frigate's frigate.db as seen by the sidecar (found if omitted)."
    ),
    recordings_path: str | None = typer.Option(
        None,
        help="Host-side copy of Frigate's media folder (the one holding recordings/); "
        "replaces frigate.media_path.",
    ),
    sidecar_db: str | None = typer.Option(None, help="Path for the sidecar's own SQLite DB."),
    bind_host: str | None = typer.Option(None),
    bind_port: int | None = typer.Option(None),
    non_interactive: bool = typer.Option(
        False,
        "--non-interactive",
        help="Never prompt; use flags, then what is found in Frigate, then defaults.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Re-run over an existing config file: its values are offered as defaults and "
        "settings init does not manage are kept.",
    ),
    enable_push: bool = typer.Option(
        False,
        "--enable-push",
        help="Set up push alerts (MQTT) without asking; non-interactively this needs "
        "--mqtt-password-file or $MARCELLUS_INIT_MQTT_PASSWORD when the broker has a login.",
    ),
    mqtt_host: str | None = typer.Option(None, help="MQTT broker host (default: Frigate's)."),
    mqtt_port: int | None = typer.Option(None, help="MQTT broker port (default: Frigate's)."),
    mqtt_user: str | None = typer.Option(None, help="MQTT username (default: Frigate's)."),
    mqtt_password_file: str | None = typer.Option(
        None,
        "--mqtt-password-file",
        help="Read the MQTT password from the first line of this file.",
    ),
    env_file: str | None = typer.Option(
        None,
        "--env-file",
        help="Env file that receives MARCELLUS_PUSH__MQTT_PASSWORD (default: "
        "/etc/marcellus-push.env for systemd, the install directory's .env for Docker).",
    ),
) -> None:
    """Generate a sidecar.yml by finding Frigate's settings and confirming them.

    Reads Frigate's API and config.yml (read-only; nothing in Frigate is ever
    written), shows what it found, and asks you to confirm or edit it. Only the
    host-side recordings folder usually has to be typed. Optionally sets up push
    alerts: the MQTT password goes only into an env file, never into sidecar.yml.
    Every other setting keeps its documented default; see
    config/sidecar.example.yml for the full annotated reference.
    """
    from marcellus.init_cmd import InitOptions, run_init

    run_init(
        InitOptions(
            output=output,
            frigate_url=frigate_url,
            proxy_url=proxy_url,
            frigate_config=frigate_config,
            frigate_db=frigate_db,
            recordings_path=recordings_path,
            sidecar_db=sidecar_db,
            bind_host=bind_host,
            bind_port=bind_port,
            non_interactive=non_interactive,
            force=force,
            env_file=env_file,
            enable_push=enable_push,
            mqtt_host=mqtt_host,
            mqtt_port=mqtt_port,
            mqtt_user=mqtt_user,
            mqtt_password_file=mqtt_password_file,
        )
    )


@app.command()
def doctor(
    config: str | None = typer.Option(
        None, "--config", "-c", help="Config file to check (default: the one `serve` would use)."
    ),
    output_json: bool = typer.Option(
        False, "--json", help="Print the results as a JSON list of {id, status, detail, fix}."
    ),
    timeout: float = typer.Option(
        5.0, "--timeout", min=0.5, help="Seconds each check may take (default 5)."
    ),
    mqtt_wait: float = typer.Option(
        20.0,
        "--mqtt-wait",
        min=0.0,
        help="Seconds to wait for a message from Frigate on the MQTT broker (default 20).",
    ),
    no_color: bool = typer.Option(False, "--no-color", help="Plain output, no colours."),
) -> None:
    """Check the install: one line per check, and a one-line fix for anything wrong.

    Read-only. Exits 0 when nothing failed (warnings are fine), 1 otherwise.
    """
    from marcellus import doctor as doctor_mod

    raise typer.Exit(
        code=doctor_mod.run_cli(
            config,
            output_json=output_json,
            timeout=timeout,
            mqtt_wait=mqtt_wait,
            color=False if no_color else None,
        )
    )


@app.command()
def version() -> None:
    """Print the installed version."""
    typer.echo(__version__)


@app.command()
def backup(
    dest: str = typer.Argument(..., help="Directory to write, or a path ending in .tar.gz."),
) -> None:
    """Back up the sidecar DB, `.session_secret`, and the resolved config file.

    Scrub cache and face-model directories are NOT included -- both are
    regenerable from Frigate's own recordings/DB.
    """
    from pathlib import Path

    from marcellus.backup import BackupError, create_backup

    try:
        manifest = create_backup(load_settings(), Path(dest))
    except BackupError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"Wrote backup to {dest} ({len(manifest.files)} files, version {manifest.version})")


@app.command()
def restore(
    src: str = typer.Argument(..., help="A backup directory or .tar.gz from `fsc backup`."),
    force: bool = typer.Option(
        False,
        "--force",
        help="Confirm marcellus is stopped and proceed with the restore.",
    ),
) -> None:
    """Restore a backup made by `fsc backup`. Stop marcellus first."""
    from pathlib import Path

    from marcellus.backup import BackupError, restore_backup

    try:
        restore_backup(load_settings(), Path(src), force=force)
    except BackupError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"Restored from {src}")


# ----- Triage subcommands -----


@triage_app.command("sample")
def triage_sample(
    days: int = typer.Option(14),
    n: int = typer.Option(30),
    camera: str | None = typer.Option(None),
    label: str | None = typer.Option(None),
    seed: int | None = typer.Option(None),
) -> None:
    """Sample borderline events as JSONL on stdout."""
    from marcellus.triage.sampler import sample

    s = load_settings()
    selected = sample(
        frigate_db=s.frigate.db_path,
        sidecar_db=s.sidecar.db_path,
        api_base_url=s.frigate.base_url,
        days=days,
        n=n,
        camera=camera,
        label=label,
        seed=seed,
    )
    for ev in selected:
        typer.echo(json.dumps(ev))
    typer.echo(f"# selected {len(selected)} of {n} target", err=True)


@triage_app.command("record")
def triage_record(
    event_id: str = typer.Option(..., "--event-id"),
    label: str = typer.Option(..., "--label", help="fp | tp | skip"),
    note: str | None = typer.Option(None),
    session: str | None = typer.Option(None),
    force: bool = typer.Option(False, "--force/--no-force"),
) -> None:
    """Record a triage label for one event."""
    from marcellus.triage.recorder import (
        AlreadyLabeledError,
        EventNotFoundError,
        record,
    )

    s = load_settings()
    try:
        result = record(
            frigate_db=s.frigate.db_path,
            sidecar_db=s.sidecar.db_path,
            event_id=event_id,
            label=label,  # type: ignore[arg-type]
            note=note,
            session=session,
            force=force,
        )
    except EventNotFoundError:
        typer.echo(
            json.dumps({"id": event_id, "ok": False, "error": "event not found in frigate.db"}),
            err=True,
        )
        raise typer.Exit(code=3) from None
    except AlreadyLabeledError as exc:
        typer.echo(
            json.dumps(
                {
                    "id": event_id,
                    "ok": False,
                    "before": exc.existing,
                    "error": f"already labeled '{exc.existing}'; use --force to overwrite",
                }
            ),
            err=True,
        )
        raise typer.Exit(code=4) from None
    typer.echo(json.dumps({**result, "ok": True}))


@triage_app.command("clear")
def triage_clear(event_id: str = typer.Option(..., "--event-id")) -> None:
    """Delete the triage label for one event."""
    from marcellus.triage.recorder import clear

    s = load_settings()
    result = clear(sidecar_db=s.sidecar.db_path, event_id=event_id)
    typer.echo(json.dumps({**result, "ok": True}))


@triage_app.command("stats")
def triage_stats() -> None:
    """Print counts of triage labels."""
    from marcellus.triage.recorder import stats

    s = load_settings()
    typer.echo(json.dumps(stats(sidecar_db=s.sidecar.db_path)))


# ----- Face-capture subcommands -----


@face_capture_app.command("scan")
def face_capture_scan() -> None:
    """Capture the ID camera's full-res frame for every new trigger event."""
    from marcellus.faces import crosscam

    s = load_settings()
    summary = crosscam.scan(s)
    typer.echo(json.dumps(summary))
    if summary.get("problems"):
        raise typer.Exit(code=2)


@face_capture_app.command("regate")
def face_capture_regate(
    dry_run: bool = typer.Option(False, "--dry-run", help="Count only; change nothing."),
) -> None:
    """Apply the face gate to stored captures: drop faceless frames, re-crop the rest."""
    from marcellus.faces import crosscam

    out = crosscam.regate(load_settings(), dry_run=dry_run)
    typer.echo(json.dumps(out))
    if out.get("error"):
        raise typer.Exit(code=2)


@face_enrich_app.command("regate")
def face_enrich_regate(
    dry_run: bool = typer.Option(False, "--dry-run", help="Count only; change nothing."),
) -> None:
    """Apply min_det_score to clustered sightings: detach the ones whose face isn't one."""
    from marcellus.faces import enrich

    typer.echo(json.dumps(enrich.regate(load_settings(), dry_run=dry_run)))


@face_enrich_app.command("propose-merges")
def face_enrich_propose_merges(
    threshold: float | None = typer.Option(
        None, help="Centroid distance; default face_enrich.consolidate_threshold."
    ),
) -> None:
    """Print merge proposals (counts, group sizes, cluster ids; never names).

    Read-only: opens the sidecar DB with mode=ro, writes nothing, and does not
    touch the running service."""
    import sqlite3
    from pathlib import Path

    from marcellus.faces import consolidate

    s = load_settings()
    path = Path(s.sidecar.db_path)
    if not path.exists():
        typer.echo(f"sidecar DB not found: {path}", err=True)
        raise typer.Exit(code=1)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        proposals = consolidate.propose_merges(
            conn,
            threshold=s.face_enrich.consolidate_threshold if threshold is None else threshold,
        )
    finally:
        conn.close()
    typer.echo(
        json.dumps(
            {
                "groups": len(proposals),
                "same_visit_groups": sum(p.same_visit for p in proposals),
                "clusters_involved": sum(len(p.members) for p in proposals),
                "largest_group": max((len(p.members) for p in proposals), default=0),
                "proposals": [
                    {
                        "ids": [m.id for m in p.members],
                        "survivor": p.survivor_id,
                        "max_distance": p.max_distance,
                        "same_visit": p.same_visit,
                    }
                    for p in proposals
                ],
            }
        )
    )


@face_capture_app.command("prune")
def face_capture_prune() -> None:
    """Drop captures past face_capture.retention_days."""
    from marcellus.faces import crosscam

    typer.echo(json.dumps(crosscam.prune(load_settings())))


@encounters_app.command("prune")
def encounters_prune() -> None:
    """Drop sealed encounters (and their members/decisions) past
    encounters.retention_days."""
    import time

    from marcellus import db
    from marcellus.encounters import store

    s = load_settings()
    conn = db.open_sidecar(s.sidecar.db_path)
    try:
        result = store.prune(conn, time.time(), s.encounters.retention_days)
    finally:
        conn.close()
    typer.echo(json.dumps(result))


@encounters_app.command("backfill-direction")
def encounters_backfill_direction(
    limit: int = typer.Option(500, min=1, help="Max membership rows to rewalk this run."),
) -> None:
    """Recompute direction (first_zone/last_zone/direction/heading_deg/
    dir_source) for membership rows that don't have one yet
    (`dir_source == ''`) -- for existing rows written before M1, or ones
    whose Frigate DB was unreachable when they linked."""
    from marcellus import db
    from marcellus.encounters import store
    from marcellus.encounters.observations import DIR_SOURCE_NONE, load_direction

    s = load_settings()
    sidecar_conn = db.open_sidecar(s.sidecar.db_path)
    frigate_conn = db.open_frigate_ro(s.frigate.db_path)
    updated = 0
    none = 0
    rows = []
    try:
        rows = store.members_missing_direction(sidecar_conn, limit)
        for row in rows:
            event_ids = json.loads(row["event_ids_json"] or "[]")
            direction = load_direction(frigate_conn, event_ids)
            store.set_direction(sidecar_conn, row["atom_id"], direction, commit=False)
            updated += 1
            if direction.source == DIR_SOURCE_NONE:
                none += 1
        sidecar_conn.commit()
    finally:
        sidecar_conn.close()
        frigate_conn.close()
    typer.echo(json.dumps({"scanned": len(rows), "updated": updated, "none": none}))


@encounters_app.command("repair")
def encounters_repair(
    dry_run: bool = typer.Option(False, "--dry-run", help="Report counts without writing."),
    limit: int | None = typer.Option(
        None, "--limit", min=1, help="Max suspect membership rows to process this run."
    ),
) -> None:
    """Fix membership rows written with `start_time <= 0` and/or
    `end_time IS NULL` before PR #67's write guard -- looks each atom up in
    Frigate's `reviewsegment` table and repairs or deletes it, then
    recomputes touched encounters' aggregates. Idempotent; safe to rerun.
    See docs/encounters.md "Repair"."""
    import time

    from marcellus import db
    from marcellus.encounters import notability
    from marcellus.encounters import repair as repair_mod
    from marcellus.encounters.service import _linker_config

    s = load_settings()
    sidecar_conn = db.open_sidecar(s.sidecar.db_path)
    frigate_conn = db.open_frigate_ro(s.frigate.db_path)
    try:
        cfg = _linker_config(s, sidecar_conn)
        summary = repair_mod.repair(
            sidecar_conn,
            frigate_conn,
            time.time(),
            cfg,
            dry_run=dry_run,
            limit=limit,
            stamper=notability.stamper_for(s),
        )
    finally:
        sidecar_conn.close()
        frigate_conn.close()
    typer.echo(json.dumps(summary.as_dict()))


@encounters_app.command("restamp")
def encounters_restamp(
    since: float | None = typer.Option(
        None, "--since", help="Only encounters starting at or after this epoch (default: all)."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report counts without writing."),
) -> None:
    """Re-run the background/notable stamp over existing encounters with the
    current alert settings and zones, in batches of 200. Prints counts by tag
    and by reason. Idempotent; stamps otherwise only change when an
    encounter's members do."""
    from marcellus import db
    from marcellus.encounters import notability
    from marcellus.encounters import repair as repair_mod
    from marcellus.push import policy_settings

    s = load_settings()
    # The CLI runs outside the server, so load the user's routing/zone policy
    # exactly when the server's lifespan does (push enabled) -- otherwise the
    # stamp would use the built-in baseline instead of the settings the app
    # edits, and a push-disabled install would stamp differently here than live.
    if s.push.enabled:
        policy_settings.startup(s.push.push_settings_path)
    conn = db.open_sidecar(s.sidecar.db_path)
    try:
        result = repair_mod.restamp(
            conn, notability.stamper_for(s), since=since, dry_run=dry_run
        )
    finally:
        conn.close()
    typer.echo(json.dumps(result))


@face_capture_app.command("stats")
def face_capture_stats(days: int = typer.Option(7, min=1)) -> None:
    """Counts by status/review plus the last-run heartbeat."""
    import time

    from marcellus import db
    from marcellus.faces import crosscam

    s = load_settings()
    conn = db.open_sidecar(s.sidecar.db_path)
    try:
        since = time.time() - days * 86400
        by_status = {
            r["status"]: r["n"]
            for r in conn.execute(
                "SELECT status, COUNT(*) n FROM face_captures "
                "WHERE trigger_start_ts >= ? GROUP BY status",
                (since,),
            )
        }
        by_review = {
            r["review"]: r["n"]
            for r in conn.execute(
                "SELECT review, COUNT(*) n FROM face_captures "
                "WHERE trigger_start_ts >= ? GROUP BY review",
                (since,),
            )
        }
        total_bytes = conn.execute(
            "SELECT COALESCE(SUM(bytes), 0) b FROM face_captures WHERE trigger_start_ts >= ?",
            (since,),
        ).fetchone()["b"]
    finally:
        conn.close()
    typer.echo(
        json.dumps(
            {
                "days": days,
                "by_status": by_status,
                "by_review": by_review,
                "bytes": total_bytes,
                "last_run": crosscam.read_last_run(s),
            },
            indent=2,
        )
    )


# ----- Wildlife finder subcommands -----


def _parse_when(value: str | None) -> float | None:
    """ISO-8601 (`2026-10-17T13:00-07:00`) or a unix timestamp."""
    if value is None:
        return None
    from datetime import datetime

    try:
        return float(value)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError as exc:
        raise typer.BadParameter(f"not an ISO time or unix timestamp: {value!r}") from exc


@wildlife_app.command("scan")
def wildlife_scan(
    start: str | None = typer.Option(
        None, help="Backfill window start (ISO-8601 or unix ts); default: lookback_s ago."
    ),
    end: str | None = typer.Option(
        None, help="Backfill window end; default: now - process_delay_s."
    ),
    camera: Annotated[
        list[str] | None,
        typer.Option("--camera", "-c", help="Limit to these configured cameras (repeatable)."),
    ] = None,
    max_runtime: float | None = typer.Option(
        None, help="Override wildlife.max_runtime_s for this run, in seconds."
    ),
) -> None:
    """Scan due motion-only segments for animals Frigate missed."""
    from marcellus.wildlife import finder

    s = load_settings()
    summary = finder.scan(
        s,
        lower=_parse_when(start),
        upper=_parse_when(end),
        cameras=camera or None,
        max_runtime_s=max_runtime,
    )
    typer.echo(json.dumps(summary))
    if summary.get("problems"):
        raise typer.Exit(code=2)


@wildlife_app.command("prune")
def wildlife_prune() -> None:
    """Drop finder rows and images past wildlife.retention_days."""
    from marcellus.wildlife import finder

    typer.echo(json.dumps(finder.prune(load_settings())))


@wildlife_app.command("stats")
def wildlife_stats(days: int = typer.Option(7, min=1)) -> None:
    """Per-camera scoreboard (Frigate caught vs finder found) plus the last run."""
    from marcellus.wildlife import finder

    s = load_settings()
    typer.echo(
        json.dumps(
            {
                "days": days,
                "scoreboard": finder.scoreboard(s, days=days),
                "last_run": finder.read_last_run(s),
            },
            indent=2,
        )
    )


# ----- Analysis subcommands -----


@analysis_app.command("score-histogram")
def analysis_score_histogram(
    days: int = typer.Option(14),
    camera: str | None = typer.Option(None),
    label: str | None = typer.Option(None),
    min_samples: int = typer.Option(30),
    output_json: bool = typer.Option(False, "--json"),
) -> None:
    """Score distribution + min_score / threshold suggestions per (camera,label)."""
    from marcellus.analysis import score_histogram

    s = load_settings()
    result = score_histogram.analyze(
        frigate_db=s.frigate.db_path,
        sidecar_db=s.sidecar.db_path,
        days=days,
        camera=camera,
        label=label,
        min_samples=min_samples,
    )
    if output_json:
        typer.echo(json.dumps(result, indent=2))
        return
    headers = [
        "camera",
        "label",
        "n",
        "n_tp",
        "n_fp",
        "median_score",
        "p10_top",
        "p25_top",
        "p50_top",
        "p75_top",
        "suggested_min_score",
        "suggested_threshold",
        "confidence",
    ]
    typer.echo(render_table(headers, result["rows"]))


@analysis_app.command("motion-rate")
def analysis_motion_rate(
    days: int = typer.Option(14),
    output_json: bool = typer.Option(False, "--json"),
) -> None:
    """Per-camera event rate + spikiness + suggestions."""
    from marcellus.analysis import motion_rate

    s = load_settings()
    rows = motion_rate.analyze(frigate_db=s.frigate.db_path, days=days)
    if output_json:
        typer.echo(json.dumps(rows, indent=2))
        return
    headers = [
        "camera",
        "events_total",
        "events_per_hr_avg",
        "events_per_hr_p95",
        "peak_hour_count",
        "spikiness",
        "night_ratio",
        "suggestion",
    ]
    typer.echo(render_table(headers, rows))


@analysis_app.command("fps-budget")
def analysis_fps_budget(output_json: bool = typer.Option(False, "--json")) -> None:
    """Detector inference budget vs configured demand."""
    from marcellus.analysis import fps_budget

    s = load_settings()
    result = fps_budget.analyze(
        frigate_base_url=s.frigate.base_url, verify_tls=s.frigate.verify_tls
    )
    if output_json:
        typer.echo(json.dumps(result, indent=2))
        return
    typer.echo("## Detectors")
    typer.echo(
        render_table(
            ["name", "inference_ms", "implied_fps_per_detector", "thermal_flag"],
            result["detectors"],
        )
    )
    typer.echo("\n## Per-camera demand")
    typer.echo(
        render_table(
            [
                "camera",
                "configured_detect_fps",
                "observed_detection_fps",
                "observed_skipped_fps",
                "gap_pct",
            ],
            result["cameras"],
        )
    )
    typer.echo(
        f"\n**Budget:** {result['total_budget_fps']} fps  "
        f"**Demand:** {result['total_demand_fps']} fps  "
        f"**Util:** {result['utilization_pct']}%  "
        f"**Headroom:** {result['headroom_fps']} fps"
    )
    for rec in result["recommendations"]:
        typer.echo(f"- {rec}")


@analysis_app.command("motion-active")
def analysis_motion_active(
    days: int = typer.Option(14),
    output_json: bool = typer.Option(False, "--json"),
) -> None:
    """Per-camera raw motion activity and yield."""
    from marcellus.analysis import motion_active

    s = load_settings()
    result = motion_active.analyze(
        frigate_base_url=s.frigate.base_url, verify_tls=s.frigate.verify_tls, days=days
    )
    if output_json:
        typer.echo(json.dumps(result, indent=2))
        return
    headers = [
        "camera",
        "class",
        "mu_per_hr",
        "events_per_hr",
        "yield_per_kmu",
        "obs_det_fps",
        "cfg_det_fps",
        "motion_threshold",
        "hours_with_data",
    ]
    typer.echo(render_table(headers, result["rows"]))


@analysis_app.command("motion-compare")
def analysis_motion_compare(
    baseline: str = typer.Option(..., "--baseline"),
    target: str = typer.Option(..., "--target"),
    output_json: bool = typer.Option(False, "--json"),
) -> None:
    """A/B motion comparison across two date ranges."""
    from marcellus.analysis import motion_compare

    s = load_settings()
    result = motion_compare.analyze(
        frigate_base_url=s.frigate.base_url,
        verify_tls=s.frigate.verify_tls,
        baseline=baseline,
        target=target,
    )
    if output_json:
        typer.echo(json.dumps(result, indent=2))
        return
    typer.echo(f"# baseline {result['baseline']} vs target {result['target']}\n")
    headers = [
        "camera",
        "class",
        "base_mu_per_hr",
        "tgt_mu_per_hr",
        "ratio",
        "base_yield_per_kmu",
        "tgt_yield_per_kmu",
        "motion_threshold",
        "suggestion",
    ]
    typer.echo(render_table(headers, result["rows"]))


@analysis_app.command("zone-hits")
def analysis_zone_hits(
    days: int = typer.Option(30),
    camera: str | None = typer.Option(None),
    output_json: bool = typer.Option(False, "--json"),
) -> None:
    """Per-camera zone hit-map + mask candidates."""
    from marcellus.analysis import zone_hits

    s = load_settings()
    result = zone_hits.analyze(
        frigate_db=s.frigate.db_path,
        sidecar_db=s.sidecar.db_path,
        days=days,
        camera=camera,
    )
    if output_json:
        typer.echo(json.dumps(result, indent=2))
        return
    typer.echo(f"## Zone hits (last {result['days']} days)\n")
    typer.echo(render_table(["camera", "zone", "label", "n", "fp_in_triage"], result["hits"]))
    typer.echo("\n## Possible mask candidates\n")
    if not result["mask_candidates"]:
        typer.echo("_none_")
    else:
        typer.echo(
            render_table(
                [
                    "camera",
                    "label",
                    "cluster_size",
                    "centroid_x",
                    "centroid_y",
                    "sample_event_id",
                    "reason",
                ],
                result["mask_candidates"],
            )
        )


@analysis_app.command("pull-events")
def analysis_pull_events(
    days: int = typer.Option(14),
    camera: str | None = typer.Option(None),
    label: str | None = typer.Option(None),
) -> None:
    """Dump events as JSONL on stdout."""
    from marcellus.analysis import pull_events

    s = load_settings()
    n = 0
    for ev in pull_events.pull(frigate_db=s.frigate.db_path, days=days, camera=camera, label=label):
        typer.echo(json.dumps(ev))
        n += 1
    typer.echo(f"# wrote {n} events", err=True)


@analysis_app.command("annotation-offset")
def analysis_annotation_offset(
    days: int = typer.Option(7),
    camera: str | None = typer.Option(None),
    output_json: bool = typer.Option(False, "--json"),
) -> None:
    """Measured detect.annotation_offset (ms) per camera via template matching.

    Requires the `[annotation]` extra: `pip install ".[annotation]"`.
    """
    from marcellus.analysis import annotation_offset, clock_offset

    s = load_settings()
    try:
        result = annotation_offset.analyze(
            frigate_db=s.frigate.db_path,
            frigate_base_url=s.frigate.base_url,
            verify_tls=s.frigate.verify_tls,
            days=days,
            camera=camera,
            segment_term=clock_offset.segment_term_fn(s),
        )
    except annotation_offset.AnnotationOffsetUnavailable as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    if output_json:
        typer.echo(json.dumps(result, indent=2))
        return
    headers = [
        "camera",
        "n_contributing_events",
        "n_qualifying_events",
        "p25_ms",
        "median_offset_ms",
        "p75_ms",
        "iqr_ms",
        "suggested_offset_ms",
        "confidence",
    ]
    typer.echo(render_table(headers, result))


# ----- Scrub subcommands (docs/scrub-cache-and-proxy-spec.md §5.7) -----

# Backfill runs the same generator in a loop; this bounds a run that never
# converges (e.g. the live edge outrunning it) instead of looping forever.
_BACKFILL_MAX_CYCLES = 500


@contextlib.contextmanager
def _scrub_cache_lock(settings: Any) -> Iterator[None]:
    """Acquire the scrub cache single-writer lock for a CLI command, exiting 2
    with the holder's identity on stderr if another writer already has it.
    CLI commands never wait for it (`timeout_s=0`) -- the service loop is the
    only holder expected to be slow to release, and it isn't the CLI's job to
    wait it out."""
    from marcellus.scrub.lock import ScrubCacheLock, ScrubLockHeld

    lock = ScrubCacheLock(settings.scrub.cache_dir, timeout_s=0.0)
    try:
        lock.acquire()
    except ScrubLockHeld as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    try:
        yield
    finally:
        lock.release()


@scrub_app.command("generate")
def scrub_generate(
    camera: str | None = typer.Option(None, "--camera"),
    output_json: bool = typer.Option(False, "--json"),
) -> None:
    """Run one generation cycle now (forward edge). Mirrors what the in-process
    ~60s loop does, for a systemd-timer deployment (§5.4 option (b)) or manual
    backfill kickstart."""
    import asyncio

    from marcellus.scrub.generator import generate_cycle

    s = load_settings()
    if camera:
        s = s.model_copy(update={"scrub": s.scrub.model_copy(update={"cameras": [camera]})})
    with _scrub_cache_lock(s):
        results = asyncio.run(generate_cycle(s))
    if output_json:
        typer.echo(json.dumps(results))
        return
    for r in results:
        typer.echo(json.dumps(r))


@scrub_app.command("backfill")
def scrub_backfill(
    camera: str = typer.Option(..., "--camera"),
    days: int = typer.Option(4, help="Capped at scrub.retention_days regardless of this value."),
) -> None:
    """One-time history fill for `camera`, repeatedly cycling until the
    generator catches up to `now` (§5.7). Cadence is still the same
    interval-verified generator -- this just loops it instead of waiting on
    the 60s timer."""
    import asyncio
    import time as _time

    from marcellus.scrub.generator import generate_cycle

    s = load_settings()
    # `--days` bounds the window the generator actually walks: it is the
    # retention horizon for this run, capped by the configured one. Without
    # this the option was inert and every backfill covered full retention.
    days = max(1, min(days, s.scrub.retention_days))
    s = s.model_copy(
        update={"scrub": s.scrub.model_copy(update={"cameras": [camera], "retention_days": days})}
    )
    start = _time.time()
    cutoff = start - days * 86400
    total_frames = 0
    # Safety stop: the live edge keeps producing frames, so "no new frames"
    # is the intended exit but must not be the only one.
    with _scrub_cache_lock(s):
        for _ in range(_BACKFILL_MAX_CYCLES):
            results = asyncio.run(generate_cycle(s))
            new_frames = sum(r.get("new_frames", 0) for r in results)
            total_frames += new_frames
            if new_frames == 0:
                break
        else:
            typer.echo(
                f"# stopped after {_BACKFILL_MAX_CYCLES} cycles; re-run to continue", err=True
            )
    typer.echo(
        json.dumps({"camera": camera, "days": days, "since": cutoff, "new_frames": total_frames})
    )


@scrub_app.command("verify")
def scrub_verify(
    camera: str | None = typer.Option(None, "--camera"),
    interval: float | None = typer.Option(None, "--interval"),
    repair: bool = typer.Option(False, "--repair", help="Republish over-claiming sheets."),
) -> None:
    """Find sheets whose index entry claims more cells than they render.

    Publication can no longer produce one, but sheets written before that fix
    keep their inflated count -- their span has passed, so nothing republishes
    them. `--repair` republishes each at its true count (same pixels, honest
    name) and retires the over-claiming version.
    """
    from marcellus.scrub.repair import verify_and_repair

    s = load_settings()
    if repair:
        with _scrub_cache_lock(s):
            result = verify_and_repair(s, camera=camera, interval=interval, repair=repair)
    else:
        # Read-only: does not take the lock.
        result = verify_and_repair(s, camera=camera, interval=interval, repair=repair)
    typer.echo(json.dumps(result, default=str))


@scrub_app.command("tap-calibrate")
def scrub_tap_calibrate(
    camera: str = typer.Option(..., "--camera"),
    stream: str | None = typer.Option(
        None, "--stream", help="Restream name (default: the tap's first choice for the camera)."
    ),
    seconds: float = typer.Option(150.0, "--seconds", help="How long to capture."),
    settle: float = typer.Option(
        90.0, "--settle", help="Wait before reading recordings, so Frigate has written them."
    ),
) -> None:
    """Check where the live tap's frames land against the recordings.

    Captures the restream the way the live tap does, then matches its frames
    against the same window's recording keyframes. `residual_s` is how far
    the matched recording frame sits from where the generator would put the
    frame (arrival + the camera's detect->record clock shift); ~0 means the
    camera's clock offset is right, and a fleet-wide bias belongs in
    `scrub.live_tap_offset_s`. Needs numpy (the annotation or enrich extras)
    and motion in the scene. Read-only; one extra ffmpeg for a few minutes.
    """
    from pathlib import Path

    from marcellus import db
    from marcellus.analysis import clock_offset
    from marcellus.scrub.generator import SourceProfile, hwaccel_input_args
    from marcellus.scrub.live_tap import NoTapFrames, calibrate, stream_candidates
    from marcellus.scrub.mapping import map_recording_path

    s = load_settings()
    names = [stream] if stream else stream_candidates(s.scrub, camera)
    if not names:
        typer.echo(f"live tap is off for {camera} (scrub.live_tap_streams)", err=True)
        raise typer.Exit(2)

    def _recordings(t0: float, t1: float) -> list[tuple[Path, float]]:
        conn = db.open_frigate_ro(s.frigate.db_path)
        try:
            rows = conn.execute(
                "SELECT path, start_time FROM recordings WHERE camera = ? AND end_time > ? "
                "AND start_time < ? ORDER BY start_time",
                (camera, t0, t1),
            ).fetchall()
        finally:
            conn.close()
        return [
            (map_recording_path(r["path"], s.frigate.media_path, s.frigate.recordings_path),
             float(r["start_time"]))
            for r in rows
        ]

    shift = clock_offset.event_clock_shift(s, camera)
    for i, name in enumerate(names):
        try:
            result = calibrate(
                s.scrub, camera=camera, stream=name, recordings=_recordings,
                predict=lambda t: shift.shift(t) - s.scrub.live_tap_offset_s,
                seconds=seconds, settle_s=settle,
                hwaccel_args=hwaccel_input_args(s.scrub, SourceProfile(), camera),
                log=lambda m: typer.echo(m, err=True),
            )
        except NoTapFrames as exc:
            # The tap's own fallback: a missing `-sub` restream yields nothing.
            typer.echo(str(exc), err=True)
            if i == len(names) - 1:
                raise typer.Exit(1) from exc
            continue
        typer.echo(json.dumps(result))
        return


@scrub_app.command("prune")
def scrub_prune(
    camera: str | None = typer.Option(None, "--camera"),
    drop_interval: list[float] = typer.Option(  # noqa: B008 -- typer's list-option idiom
        [],
        "--drop-interval",
        help="Unconditionally delete every bucket/sheet at exactly this interval_s, "
        "regardless of retention -- e.g. migrating off an old coarse_intervals_s "
        "default (10.0/60.0) that has no successor in scrub.derived_intervals_s. "
        "Repeatable. Runs in addition to the normal retention-based prune below.",
    ),
) -> None:
    """Drop sheets/buckets past scrub.retention_days, oldest-first."""
    from marcellus.scrub.generator import drop_intervals, prune

    s = load_settings()
    result: dict[str, object] = {}
    with _scrub_cache_lock(s):
        if drop_interval:
            result["dropped_intervals"] = drop_intervals(s, drop_interval, camera=camera)
        result.update(prune(s, camera=camera))
    typer.echo(json.dumps(result))


@scrub_app.command("change")
def scrub_change(
    camera: list[str] = typer.Option(  # noqa: B008 -- typer's list-option idiom
        [], "--camera", help="Limit to this camera. Repeatable."
    ),
    budget_s: float | None = typer.Option(
        None, "--budget-s", help="Wall-clock budget; default change.run_budget_s."
    ),
) -> None:
    """Extend per-frame change grids over newly published sheets
    (docs/motion-visibility-spec.md §3). Run every minute by
    contrib/marcellus-change.timer; a no-op while change.enabled is false."""
    from marcellus.scrub.change_pass import LOCK_NAME, run_change_pass
    from marcellus.scrub.lock import ScrubCacheLock, ScrubLockHeld

    s = load_settings()
    if not s.change.enabled:
        typer.echo(json.dumps({"enabled": False}))
        return
    lock = ScrubCacheLock(s.scrub.cache_dir, name=LOCK_NAME)
    try:
        lock.acquire()
    except ScrubLockHeld as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from exc
    try:
        stats = run_change_pass(s, cameras=camera or None, budget_s=budget_s)
    finally:
        lock.release()
    typer.echo(json.dumps(stats.as_dict()))


@scrub_app.command("coverage")
def scrub_coverage_cmd(camera: str = typer.Option(..., "--camera")) -> None:
    """Print what's generated for `camera` (debug)."""
    import time as _time

    from marcellus import db

    s = load_settings()
    conn = db.open_sidecar(s.sidecar.db_path)
    try:
        buckets = db.list_scrub_buckets(conn, camera, 0, _time.time())
        generated_through = db.latest_generated_through(conn, camera)
    finally:
        conn.close()
    typer.echo(
        json.dumps(
            {"camera": camera, "buckets": buckets, "generated_through": generated_through},
            default=str,
        )
    )


if __name__ == "__main__":
    app()
