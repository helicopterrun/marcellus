"""Encounters (docs/encounters.md): HTML browsing pages, the human-decision
POST routes (split/pin/merge/undo -- `encounters/store.py`'s
`split_atom`/`pin_atom`/`merge_encounters`/`undo_decisions`), and the `/v1`
JSON read + write surface. Auth is the same `FrigateAuthMiddleware` that
gates every non-exempt route (see `auth.EXEMPT_PATHS`) -- no per-route
decorator, no CSRF token, matching every other admin POST route in this repo
(e.g. `routes/tuning.py`, `routes/push_settings.py`)."""

from __future__ import annotations

import json
import time
from datetime import timezone
from typing import Any, Literal
from urllib.parse import parse_qsl, quote, urlencode

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from marcellus import db, zones
from marcellus.encounters import geometry, notability, store, title, visits
from marcellus.encounters.adjacency import Adjacency, build_adjacency
from marcellus.encounters.notability import Stamper
from marcellus.errors import error_detail
from marcellus.faces import people
from marcellus.models.wire import (
    EncounterPeopleResponse,
    EncountersPeopleResponse,
    GeometrySummaryResponse,
)
from marcellus.push import policy_settings
from marcellus.routes._deps import settings_of as _settings
from marcellus.routes._deps import templates_of as _templates
from marcellus.routes.people import _resolve, _tz
from marcellus.routes.sources import sightings_page_context

router = APIRouter(tags=["encounters"])
v1_router = APIRouter(prefix="/v1", tags=["v1"])

#: HTML page default window.
_DEFAULT_WINDOW_S = 48 * 3600.0
_MAX_LIMIT = 500
#: HTML list: first batch, and how much each "Show more" adds.
_PAGE_BATCH = 25


def _csv(value: str | None) -> list[str]:
    """`a,b, c` -> ["a", "b", "c"]; blanks dropped."""
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def _stamper(request: Request) -> Stamper:
    return notability.stamper_for(_settings(request))


def _adjacency_for(request: Request) -> Adjacency:
    """The live service's adjacency graph when running, else one built fresh
    from config -- the adjacency endpoint and page work even before the
    background service has started (or when `encounters.enabled` is false)."""
    service = getattr(request.app.state, "encounters", None)
    if service is not None:
        adjacency: Adjacency = service.adjacency
        return adjacency
    settings = _settings(request)
    zones_by_camera = zones.load_camera_zones(settings.frigate.config_path)
    return build_adjacency(
        zones_by_camera,
        extra=settings.encounters.adjacency,
        removed=settings.encounters.not_adjacent,
    )


def _stops_of(member_rows: list[dict[str, Any]]) -> list[visits.MemberStop]:
    return [
        visits.MemberStop(
            camera=m["camera"],
            start=m["start_time"],
            end=m["end_time"],
            first_zone=m.get("first_zone") or "",
            zones=json.loads(m["zones_json"]),
            joined_at=m.get("joined_at") or 0.0,
            event_ids=[str(e) for e in json.loads(m.get("event_ids_json") or "[]") if e],
            severity=m.get("severity") or "detection",
            labels=json.loads(m.get("labels_json") or "[]"),
            lead_label=m.get("lead_label") or None,
        )
        for m in member_rows
    ]


def _person_labels(people_: list[dict[str, Any]] | None) -> list[str]:
    """The words recognized people go by in a title: the name when set, else
    the handle ("Alder Wren"); a person with neither is skipped. Order as given
    (`people.people_for_events` sorts named first)."""
    out: list[str] = []
    for p in people_ or []:
        label = (p.get("name") or "").strip() or (p.get("handle") or "").strip()
        if label:
            out.append(label)
    return out


def _merged_identities(stored: list[str], people_: list[dict[str, Any]] | None) -> list[str]:
    """Stored identity strings plus the NAMES (never handles) of named
    recognized people, de-duplicated case-insensitively, stored order first."""
    out = list(stored)
    seen = {s.strip().lower() for s in stored}
    for p in people_ or []:
        name = (p.get("name") or "").strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out


def _title_and_stops(
    row: dict[str, Any],
    member_rows: list[dict[str, Any]],
    people_: list[dict[str, Any]] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """The encounter's "who + route" title (`encounters/title.py`) and its
    `stops` (`encounters/visits.py`), computed at read time from the encounter
    row and its members, both through the real zone display-name lookup.

    `people_` (the read-time `people.people_for_events` result) puts recognized
    faces first among the identity words -- name, else handle -- ahead of the
    stored sub_label strings, which go stale (face recognition lands minutes
    after the encounter is stamped). None/empty leaves the stored-only title."""
    members = _stops_of(member_rows)
    text = title.encounter_title(
        json.loads(row["labels_json"]),
        [*_person_labels(people_), *json.loads(row["identities_json"])],
        title.route_places(members, policy_settings.zone_display_name),
    )
    stops = [
        {
            "camera": s.camera,
            "zone": s.zone,
            "start": s.start,
            "end": s.end,
            "event_id": s.event_id,
            "label": s.label,
        }
        for s in visits.build_stops(members, policy_settings.zone_display_name)
    ]
    return text, stops


def _summary(
    row: dict[str, Any],
    member_rows: list[dict[str, Any]],
    people_: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    text, stops = _title_and_stops(row, member_rows, people_)
    return {
        "id": row["id"],
        "title": text,
        "start": row["start_time"],
        "end": row["end_time"],
        "sealed": row["sealed_at"] is not None,
        "cameras": json.loads(row["cameras_json"]),
        "labels": json.loads(row["labels_json"]),
        "identities": _merged_identities(json.loads(row["identities_json"]), people_),
        "primary_event_id": row["primary_event_id"],
        "peak_severity": row["peak_severity"],
        "atom_count": row["atom_count"],
        "stops": stops,
        "tag": row.get("tag"),
        "place": row.get("place"),
        "outcome": row.get("outcome"),
    }


def summaries(
    conn: Any, rows: list[dict[str, Any]], *, with_people: bool = False
) -> list[dict[str, Any]]:
    """`_summary` for many encounter rows, fetching every member in one
    query (no per-row lookups). With `with_people` the titles/identities use
    recognized faces (callers pass `settings.face_enrich.enabled`); the people
    themselves are not attached. Run inside `db.with_sidecar`."""
    by_encounter = store.members_for(conn, [r["id"] for r in rows])
    found = _found_people(conn, by_encounter) if with_people else {}
    return [_summary(r, by_encounter[r["id"]], found.get(r["id"])) for r in rows]


def _found_people(
    conn: Any, by_encounter: dict[str, list[dict[str, Any]]]
) -> dict[str, list[dict[str, Any]]]:
    """Batched `people_for_events`. Names and handles do not depend on the
    time zone (only the people's rhythm does), so UTC serves every caller that
    only wants titles."""
    return people.people_for_events(conn, timezone.utc, by_encounter)


def _member(row: dict[str, Any]) -> dict[str, Any]:
    out = _member_base(row)
    g = row.get("geometry_row")
    if g is not None:
        out["geometry"] = {
            "verdict": g["verdict"], "phrase": geometry.phrase(g["verdict"], g["detail"]),
        }
    return out


def _member_base(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "atom_id": row["atom_id"],
        "camera": row["camera"],
        "start": row["start_time"],
        "end": row["end_time"],
        "severity": row["severity"],
        "labels": json.loads(row["labels_json"]),
        "zones": json.loads(row["zones_json"]),
        "event_ids": json.loads(row["event_ids_json"]),
        "sub_labels": json.loads(row["sub_labels_json"]),
        "link_reason": row["link_reason"],
        "confidence": row["confidence"],
        "first_zone": row.get("first_zone", ""),
        "last_zone": row.get("last_zone", ""),
        "direction": row.get("direction", ""),
        "heading_deg": row.get("heading_deg"),
        "dir_source": row.get("dir_source", ""),
    }


def _geometry_summary(conn: Any, mode: str, days: int) -> dict[str, Any]:
    """Shadow-mode review data: counts by (link_reason, verdict) and the latest
    contradictions / missed links, over the last `days` days."""
    now = time.time()
    since = now - days * 86400.0
    flags = [
        {
            "atom_id": g["atom_id"], "encounter_id": g["encounter_id"],
            "link_reason": g["link_reason"], "verdict": g["verdict"],
            "phrase": geometry.phrase(g["verdict"], g["detail"]),
            "evaluated_at": g["evaluated_at"], "detail": g["detail"],
        }
        for g in store.recent_geometry_flags(conn, since, 50)
    ]
    return {
        "t": now, "mode": mode, "days": days,
        "counts": store.geometry_summary(conn, since), "flags": flags,
    }


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------


async def _urlencoded_form(request: Request) -> dict[str, str]:
    """Parse an `application/x-www-form-urlencoded` POST body without
    pulling in `python-multipart` (Starlette's `Request.form()` requires it
    even for the urlencoded case) -- the only forms these routes accept."""
    body = await request.body()
    return {k: v for k, v in parse_qsl(body.decode("utf-8"))}


def _flash_redirect(path: str, msg: str) -> RedirectResponse:
    """PRG redirect carrying a one-shot flash message in the querystring --
    this repo has no session/flash-cookie machinery, so the message just
    rides the URL like the rest of the HTML pages' filter state (`camera`/
    `since`)."""
    return RedirectResponse(url=f"{path}?msg={quote(msg)}", status_code=303)


@router.get("/encounters", response_class=HTMLResponse)
async def encounters_page(
    request: Request,
    camera: str | None = None,
    since: float | None = None,
    msg: str | None = None,
    limit: int = _PAGE_BATCH,
) -> Any:
    settings = _settings(request)
    with_people = bool(settings.face_enrich.enabled)
    window_since = since if since is not None else time.time() - _DEFAULT_WINDOW_S
    # Out-of-range values are clamped, not rejected: this is a page, and a
    # hand-edited URL should still render something.
    limit = max(1, min(int(limit), _MAX_LIMIT))

    def _load(
        conn: Any,
    ) -> tuple[
        list[tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]],
        int,
        list[dict[str, Any]],
    ]:
        # One extra row tells us whether "Show more" has anything to show and
        # which row it should land on.
        rows = store.list_recent(conn, since=window_since, limit=limit + 1, camera=camera)
        total = store.count_recent(conn, since=window_since, camera=camera)
        by_encounter = store.members_for(conn, [r["id"] for r in rows[:limit]])
        for _members in by_encounter.values():
            store.attach_geometry(conn, _members)
        kept = {r["id"]: by_encounter[r["id"]] for r in rows[:limit]}
        found = _found_people(conn, kept) if with_people else {}
        return (
            [(row, by_encounter[row["id"]], found.get(row["id"], [])) for row in rows[:limit]],
            total,
            rows[limit:],
        )

    loaded, total, extra = await db.with_sidecar(settings.sidecar.db_path, _load)
    geo_mode = settings.encounters.geometry
    geo_summary = (
        await db.with_sidecar(
            settings.sidecar.db_path, lambda conn: _geometry_summary(conn, geo_mode, 14)
        )
        if geo_mode != "off"
        else None
    )
    encounters = [
        dict(_summary(row, member_rows, who), members=[_member(m) for m in member_rows])
        for row, member_rows, who in loaded
    ]
    more_href = None
    if extra and limit < _MAX_LIMIT:
        query: dict[str, Any] = {}
        if camera:
            query["camera"] = camera
        if since is not None:
            query["since"] = since
        query["limit"] = min(limit + _PAGE_BATCH, _MAX_LIMIT)
        more_href = f"/encounters?{urlencode(query)}#enc-{extra[0]['id']}"
    external_sightings = await _external_sightings(request, window_since)
    return _templates(request).TemplateResponse(
        request,
        "encounters.html",
        {
            "encounters": encounters,
            "total": total,
            "more_href": more_href,
            "camera": camera or "",
            "since": window_since,
            "enabled": settings.encounters.enabled,
            "active_page": "encounters",
            "adjacency": _adjacency_for(request).to_json(),
            "msg": msg,
            "external_sightings": external_sightings,
            "geometry": geo_summary,
        },
    )


async def _external_sightings(request: Request, since: float) -> dict[str, Any] | None:
    """Recent external-source sightings for the page's "Wildlife camera"
    gallery (guide_content's external-sources.md). Shown beside encounters,
    never linked into them -- an external device has no zones/adjacency.
    None when the feature is off, its service failed to start, or nothing
    is in the window."""
    service = getattr(request.app.state, "external_sources", None)
    if service is None:
        return None
    names = service.source_names()
    now = time.time()

    def _load(conn: Any) -> dict[str, Any] | None:
        return sightings_page_context(conn, since=since, now=now, source_names=names)

    ctx: dict[str, Any] | None = await db.with_sidecar(service.db_path, _load)
    return ctx


@router.get("/encounters/{encounter_id}", response_class=HTMLResponse)
async def encounter_detail_page(encounter_id: str, request: Request, msg: str | None = None) -> Any:
    settings = _settings(request)

    def _load(
        conn: Any,
    ) -> tuple[
        dict[str, Any] | None,
        list[dict[str, Any]],
        dict[str, list[dict[str, Any]]],
        list[dict[str, Any]],
    ]:
        row = store.get(conn, encounter_id)
        if row is None:
            return None, [], {}, []
        member_rows = store.members(conn, encounter_id)
        store.attach_geometry(conn, member_rows)
        decisions = {m["atom_id"]: store.decisions_for(conn, m["atom_id"]) for m in member_rows}
        found = (
            _found_people(conn, {encounter_id: member_rows}) if settings.face_enrich.enabled else {}
        )
        return row, member_rows, decisions, found.get(encounter_id, [])

    row, member_rows, decisions, who = await db.with_sidecar(settings.sidecar.db_path, _load)
    if row is None:
        raise HTTPException(status_code=404, detail=error_detail("not_found", "no such encounter"))
    return _templates(request).TemplateResponse(
        request,
        "encounter_detail.html",
        {
            "encounter": _summary(row, member_rows, who),
            "members": [_member(m) for m in member_rows],
            "decisions": decisions,
            "active_page": "encounters",
            "msg": msg,
        },
    )


# --------------------------------------------------------------------------
# /v1 JSON
# --------------------------------------------------------------------------


@v1_router.get("/encounters/adjacency")
async def encounters_adjacency(request: Request) -> dict[str, Any]:
    return _adjacency_for(request).to_json()


@v1_router.get("/encounters/geometry/summary", response_model=GeometrySummaryResponse)
async def encounters_geometry_summary(
    request: Request, days: int = Query(14, ge=1, le=30),
) -> dict[str, Any]:
    """Shadow-mode review: counts by (link_reason, verdict) plus the latest
    `contradict_*` and `missed_link` items (up to 50) over the last `days`."""
    settings = _settings(request)
    mode = settings.encounters.geometry
    return await db.with_sidecar(
        settings.sidecar.db_path, lambda conn: _geometry_summary(conn, mode, days)
    )


@v1_router.get("/encounters", response_model=EncountersPeopleResponse)
async def encounters_list(
    request: Request,
    since: float | None = None,
    before: float | None = None,
    limit: int = Query(200, ge=1, le=_MAX_LIMIT),
    camera: str | None = None,
    severity: Literal["alert", "detection"] | None = None,
    tag: Literal["notable", "background"] | None = None,
    label: str | None = None,
    place: str | None = None,
    person: int | None = None,
    tz: str = "UTC",
) -> dict[str, Any]:
    """Newest first. Page by passing the last row's `start` as `before`. The
    48 h default window applies only when neither `since` nor `before` is
    given; with `before` alone there is no lower bound. `camera`, `label`
    and `place` take comma-separated lists (any-of); all filters AND. `person`
    is a person id (merged-away ids resolve; unknown is 404): only encounters
    with a live sighting of that person; 400 while face_enrich is disabled."""
    settings = _settings(request)
    zone = _tz(tz)
    with_people = bool(settings.face_enrich.enabled)
    cameras = _csv(camera)
    labels = _csv(label)
    places = _csv(place)
    # Ladder v3 retired `private` into `yard`: accept it, and match both
    # spellings either way -- encounters stamped before v3 still say private.
    unknown = [p for p in places if p not in policy_settings.LEGACY_PLACES]
    if places and ("yard" in places or "private" in places):
        places = [*dict.fromkeys([*places, "yard", "private"])]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=error_detail(
                "invalid",
                f"unknown place {unknown[0]!r}; expected one of {list(policy_settings.PLACES)}",
            ),
        )
    if person is not None and not with_people:
        raise HTTPException(
            status_code=400,
            detail=error_detail("invalid", "person filter needs face_enrich.enabled"),
        )
    window_since = since
    if since is None and before is None:
        window_since = time.time() - _DEFAULT_WINDOW_S

    def _load(conn: Any) -> list[dict[str, Any]]:
        cluster = _resolve(conn, person) if person is not None else None
        rows = store.list_recent(
            conn,
            since=window_since,
            before=before,
            limit=limit,
            camera=cameras,
            severity=severity,
            tag=tag,
            labels=labels,
            places=places,
            person_cluster=cluster,
        )
        by_encounter = store.members_for(conn, [r["id"] for r in rows])
        found = people.people_for_events(conn, zone, by_encounter) if with_people else {}
        out = [_summary(r, by_encounter[r["id"]], found.get(r["id"])) for r in rows]
        for item in out:
            item["people"] = found.get(item["id"], [])
        return out

    out = await db.with_sidecar(settings.sidecar.db_path, _load)
    return {"t": time.time(), "encounters": out}


@v1_router.get("/encounters/{encounter_id}", response_model=EncounterPeopleResponse)
async def encounter_detail(encounter_id: str, request: Request, tz: str = "UTC") -> dict[str, Any]:
    settings = _settings(request)
    zone = _tz(tz)

    def _load(
        conn: Any,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
        row = store.get(conn, encounter_id)
        if row is None:
            return None, [], []
        member_rows = store.members(conn, encounter_id)
        store.attach_geometry(conn, member_rows)
        found = (
            people.people_for_events(conn, zone, {encounter_id: member_rows})
            if settings.face_enrich.enabled
            else {}
        )
        return row, member_rows, found.get(encounter_id, [])

    row, member_rows, who = await db.with_sidecar(settings.sidecar.db_path, _load)
    if row is None:
        raise HTTPException(status_code=404, detail=error_detail("not_found", "no such encounter"))
    return {
        "encounter": {**_summary(row, member_rows, who), "people": who},
        "members": [_member(m) for m in member_rows],
    }


# --------------------------------------------------------------------------
# Human decisions: split / pin / merge / undo (docs/encounters.md
# "Correcting encounters"). HTML routes do the browser form + PRG redirect;
# the `/v1` twins below do the same store calls and return the resulting
# encounter as JSON, same auth as the rest of `/v1/encounters`.
# --------------------------------------------------------------------------


async def _load_encounter_json(settings: Any, encounter_id: str) -> dict[str, Any]:
    def _load(
        conn: Any,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
        row = store.get(conn, encounter_id)
        if row is None:
            return None, [], []
        member_rows = store.members(conn, encounter_id)
        store.attach_geometry(conn, member_rows)
        found = (
            _found_people(conn, {encounter_id: member_rows}) if settings.face_enrich.enabled else {}
        )
        return row, member_rows, found.get(encounter_id, [])

    row, member_rows, who = await db.with_sidecar(settings.sidecar.db_path, _load)
    if row is None:
        raise HTTPException(status_code=404, detail=error_detail("not_found", "no such encounter"))
    return {
        "encounter": _summary(row, member_rows, who),
        "members": [_member(m) for m in member_rows],
    }


@router.post("/encounters/{encounter_id}/atoms/{atom_id}/split")
async def split_atom_page(encounter_id: str, atom_id: str, request: Request) -> Any:
    settings = _settings(request)
    stamper = _stamper(request)

    def _do(conn: Any) -> str:
        return store.split_atom(conn, atom_id, time.time(), stamper=stamper)

    try:
        new_encounter_id = await db.with_sidecar(settings.sidecar.db_path, _do)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=error_detail("not_found", str(exc))) from exc
    return _flash_redirect(
        f"/encounters/{new_encounter_id}", f"Split {atom_id} into a new encounter"
    )


@router.post("/encounters/{encounter_id}/atoms/{atom_id}/pin")
async def pin_atom_page(encounter_id: str, atom_id: str, request: Request) -> Any:
    settings = _settings(request)
    stamper = _stamper(request)
    form = await _urlencoded_form(request)
    target = form.get("target") or ""
    if not target:
        raise HTTPException(status_code=400, detail=error_detail("invalid", "target is required"))

    def _do(conn: Any) -> str:
        return store.pin_atom(conn, atom_id, target, time.time(), stamper=stamper)

    try:
        target_encounter_id = await db.with_sidecar(settings.sidecar.db_path, _do)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=error_detail("invalid", str(exc))) from exc
    return _flash_redirect(f"/encounters/{target_encounter_id}", f"Pinned {atom_id} here")


@router.post("/encounters/{encounter_id}/merge")
async def merge_encounters_page(encounter_id: str, request: Request) -> Any:
    settings = _settings(request)
    stamper = _stamper(request)
    form = await _urlencoded_form(request)
    source = form.get("source") or ""
    if not source:
        raise HTTPException(status_code=400, detail=error_detail("invalid", "source is required"))

    def _do(conn: Any) -> int:
        return store.merge_encounters(conn, source, encounter_id, time.time(), stamper=stamper)

    try:
        count = await db.with_sidecar(settings.sidecar.db_path, _do)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=error_detail("invalid", str(exc))) from exc
    return _flash_redirect(
        f"/encounters/{encounter_id}", f"Merged {count} sighting(s) from {source}"
    )


@router.post("/encounters/{encounter_id}/atoms/{atom_id}/undo")
async def undo_decisions_page(encounter_id: str, atom_id: str, request: Request) -> Any:
    settings = _settings(request)

    def _do(conn: Any) -> None:
        store.undo_decisions(conn, atom_id, time.time())

    await db.with_sidecar(settings.sidecar.db_path, _do)
    return _flash_redirect(f"/encounters/{encounter_id}", f"Cleared decisions for {atom_id}")


@v1_router.post("/encounters/{encounter_id}/atoms/{atom_id}/split")
async def v1_split_atom(encounter_id: str, atom_id: str, request: Request) -> dict[str, Any]:
    settings = _settings(request)
    stamper = _stamper(request)

    def _do(conn: Any) -> str:
        return store.split_atom(conn, atom_id, time.time(), stamper=stamper)

    try:
        new_encounter_id = await db.with_sidecar(settings.sidecar.db_path, _do)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=error_detail("not_found", str(exc))) from exc
    return await _load_encounter_json(settings, new_encounter_id)


@v1_router.post("/encounters/{encounter_id}/atoms/{atom_id}/pin")
async def v1_pin_atom(encounter_id: str, atom_id: str, request: Request) -> dict[str, Any]:
    settings = _settings(request)
    stamper = _stamper(request)
    body = await request.json()
    target = body.get("target") if isinstance(body, dict) else None
    if not target:
        raise HTTPException(status_code=400, detail=error_detail("invalid", "target is required"))

    def _do(conn: Any) -> str:
        return store.pin_atom(conn, atom_id, target, time.time(), stamper=stamper)

    try:
        target_encounter_id = await db.with_sidecar(settings.sidecar.db_path, _do)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=error_detail("invalid", str(exc))) from exc
    return await _load_encounter_json(settings, target_encounter_id)


@v1_router.post("/encounters/{encounter_id}/merge")
async def v1_merge_encounters(encounter_id: str, request: Request) -> dict[str, Any]:
    settings = _settings(request)
    stamper = _stamper(request)
    body = await request.json()
    source = body.get("source") if isinstance(body, dict) else None
    if not source:
        raise HTTPException(status_code=400, detail=error_detail("invalid", "source is required"))

    def _do(conn: Any) -> int:
        return store.merge_encounters(conn, source, encounter_id, time.time(), stamper=stamper)

    try:
        await db.with_sidecar(settings.sidecar.db_path, _do)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=error_detail("invalid", str(exc))) from exc
    return await _load_encounter_json(settings, encounter_id)


@v1_router.post("/encounters/{encounter_id}/atoms/{atom_id}/undo")
async def v1_undo_decisions(encounter_id: str, atom_id: str, request: Request) -> dict[str, Any]:
    settings = _settings(request)

    def _do(conn: Any) -> None:
        store.undo_decisions(conn, atom_id, time.time())

    await db.with_sidecar(settings.sidecar.db_path, _do)
    return await _load_encounter_json(settings, encounter_id)
