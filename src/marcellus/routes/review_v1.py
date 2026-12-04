"""`/v1` over the review inbox, event labels and the wildlife finder's visits.

The app-facing twin of `/inbox.json`, `/label` and `/wildlife.json`: the same
logic (`triage.inbox`, `triage.recorder`, `triage.outbox`, the finder's
tables), with a stable, fixture-backed shape. Nothing here stores anything the
web pages don't; those routes keep working unchanged.

Conventions, as elsewhere in `/v1`: times are epoch seconds; every response
carries the server's `t`; a bad value is a 422 `invalid`, never a silent
fallback; an unknown id is a 404 `not_found`. Boxes are `[x, y, w, h]`,
normalised 0-1, origin top-left, in the displayed orientation of the frame
they were drawn on (Frigate's snapshot for an event, the saved frame for a
missed-detection hit). The finder stores corners, so its boxes are converted.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from marcellus.config import Settings
from marcellus.db import open_frigate_ro, open_sidecar
from marcellus.errors import error_detail
from marcellus.models.wire import (
    EventLabelClearResponse,
    EventLabelResponse,
    InboxResponse,
    InboxUndoResponse,
    InboxVerdictResponse,
    LabelsResponse,
    MissedResponse,
    MissedSummaryResponse,
    MissedVisitResponse,
)
from marcellus.routes._deps import settings_of as _settings
from marcellus.routes.wildlife import HITS_PER_VISIT, resolve_box_image
from marcellus.triage import inbox, outbox
from marcellus.triage.recorder import EventNotFoundError
from marcellus.triage.recorder import clear as recorder_clear
from marcellus.triage.recorder import record as recorder_record
from marcellus.wildlife import finder
from marcellus.wildlife.sightings import NAME_MIN_SCORE

v1_router = APIRouter(prefix="/v1", tags=["v1"])

REVIEWS = ("pending", "kept", "discarded")
LABELS = ("tp", "fp", "skip")
MAX_LABEL_IDS = 200
#: Frame ids never change content; the file only ever disappears (retention).
_IMAGE_CACHE = "private, max-age=31536000, immutable"


def _invalid(message: str) -> HTTPException:
    return HTTPException(status_code=422, detail=error_detail("invalid", message))


def _not_found(message: str) -> HTTPException:
    return HTTPException(status_code=404, detail=error_detail("not_found", message))


def _plus_enabled(request: Request) -> bool:
    return bool(getattr(request.app.state, "plus_enabled", False))


def _epoch(stamp: Any) -> float | None:
    """The sidecar's ISO-8601 stamps as epoch seconds (naive means UTC)."""
    if not stamp:
        return None
    try:
        dt = datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _csv(value: str | None) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]


def _plus(raw: dict[str, Any]) -> dict[str, Any]:
    """One flat Frigate+ outcome from `inbox.apply_verdict`'s per-status dicts."""
    status = raw.get("status", "none")
    reason = raw.get("reason")
    if status == "off":
        reason = "plus_not_enabled"
    return {
        "status": status,
        "reason": reason if status in ("off", "not_sent") else None,
        "send_in_s": raw.get("send_in_s") if status == "queued" else None,
        "frames": raw.get("frames") if status == "queued" else None,
    }


def _undo_until(plus: dict[str, Any], now: float) -> float | None:
    return now + plus["send_in_s"] if plus["status"] == "queued" else None


def _done_today(settings: Settings, now: float) -> int:
    return inbox.reviewed_since(settings, inbox.local_midnight(settings, now))


# ----- inbox -----


def _ends(settings: Settings, items: list[dict[str, Any]]) -> dict[str, float | None]:
    """Each item's end: the Frigate event's (null while in progress), the visit's."""
    out: dict[str, float | None] = {}
    events = [i["event_id"] for i in items if i["kind"] == "event"]
    visits = [i["visit_id"] for i in items if i["kind"] == "visit"]
    if events:
        conn = open_frigate_ro(settings.frigate.db_path)
        try:
            q = ",".join("?" * len(events))
            for r in conn.execute(f"SELECT id, end_time FROM event WHERE id IN ({q})", events):
                end = r["end_time"]
                out[f"event:{r['id']}"] = float(end) if end is not None else None
        finally:
            conn.close()
    if visits:
        conn = open_sidecar(settings.sidecar.db_path)
        try:
            q = ",".join("?" * len(visits))
            for r in conn.execute(
                f"SELECT id, end_ts FROM wildlife_visits WHERE id IN ({q})", visits
            ):
                out[f"visit:{r['id']}"] = float(r["end_ts"])
        finally:
            conn.close()
    return out


def _inbox_item(item: dict[str, Any], end: float | None) -> dict[str, Any]:
    return {
        "key": item["key"],
        "kind": item["kind"],
        "camera": item["camera"],
        "label": item["label"],
        "start": item["ts"],
        "end": end,
        "light": item["light"],
        "reasons": item["reasons"],
        "priority": item["priority"],
        "score": item["score"],
        "threshold": item["threshold"],
        "box": item["box"],
        "event_id": item["event_id"],
        "has_clip": item["has_clip"],
        "visit_id": item["visit_id"],
        "frames": [
            {
                "id": f["box_id"],
                "t": f["t"],
                "offset_s": f["offset_s"],
                "box": [round(float(v), 6) for v in f["box"]],
                "det_score": f["det_score"],
            }
            for f in item["frames"]
        ],
        "verdict": None,
    }


@v1_router.get("/inbox", response_model=InboxResponse)
def get_inbox(request: Request, more: int = Query(0, ge=0, le=1)) -> dict[str, Any]:
    """Today's picks. `more=1` offers a full batch again after the budget is spent."""
    s = _settings(request)
    now = time.time()
    data = inbox.build(s, more=bool(more), now=now)
    ends = _ends(s, data["items"])
    conn = open_sidecar(s.sidecar.db_path)
    try:
        box = outbox.summary(conn, now=now)
    finally:
        conn.close()
    return {
        "t": now,
        "items": [_inbox_item(i, ends.get(i["key"])) for i in data["items"]],
        "budget": data["budget"],
        "done_today": data["done_today"],
        "candidates": data["candidates"],
        "by_reason": data["by_reason"],
        "outbox": {k: box[k] for k in ("queued", "next_send_in_s", "errors", "sent_30d")},
    }


class InboxVerdictPayload(BaseModel):
    key: str
    verdict: str
    correct_label: str | None = None


class InboxKeyPayload(BaseModel):
    key: str


def _parse_key(key: str) -> tuple[str, str]:
    kind, _, ident = key.partition(":")
    if kind not in ("event", "visit") or not ident or (kind == "visit" and not ident.isdigit()):
        raise _invalid(f"bad item key {key!r}: expected event:<id> or visit:<int>")
    return kind, ident


@v1_router.post("/inbox/verdict", response_model=InboxVerdictResponse)
def post_inbox_verdict(payload: InboxVerdictPayload, request: Request) -> dict[str, Any]:
    """Record a verdict (an upsert) and queue its Frigate+ upload, as /inbox does."""
    s = _settings(request)
    _parse_key(payload.key)
    if payload.verdict not in inbox.VERDICTS:
        raise _invalid(f"verdict must be one of {', '.join(inbox.VERDICTS)}")
    now = time.time()
    try:
        raw = inbox.apply_verdict(
            s, key=payload.key, verdict=payload.verdict, correct_label=payload.correct_label,
            plus_enabled=_plus_enabled(request), now=now,
        )
    except inbox.VerdictError as exc:
        if exc.status == 404:
            raise _not_found(str(exc)) from exc
        raise _invalid(str(exc)) from exc
    plus = _plus(raw)
    return {
        "t": now,
        "key": payload.key,
        "verdict": payload.verdict,
        "undo_until": _undo_until(plus, now),
        "plus": plus,
        "done_today": _done_today(s, now),
        "budget": s.triage.daily_budget,
    }


def _answered(settings: Settings, kind: str, ident: str) -> bool:
    conn = open_sidecar(settings.sidecar.db_path)
    try:
        if kind == "visit":
            row = conn.execute(
                "SELECT 1 FROM wildlife_visits WHERE id = ? AND review != 'pending'",
                (int(ident),),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT 1 FROM triage_labels WHERE event_id = ?", (ident,)
            ).fetchone()
        return row is not None
    finally:
        conn.close()


@v1_router.post("/inbox/undo", response_model=InboxUndoResponse)
def post_inbox_undo(payload: InboxKeyPayload, request: Request) -> dict[str, Any]:
    """Take a verdict back. An upload that already left can't be recalled."""
    s = _settings(request)
    kind, ident = _parse_key(payload.key)
    if not _answered(s, kind, ident):
        raise _not_found("no verdict to undo for that key")
    result = inbox.undo(s, key=payload.key)
    now = time.time()
    return {
        "t": now,
        "key": payload.key,
        "undone": bool(result["ok"]),
        "reason": result.get("reason"),
        "done_today": _done_today(s, now),
    }


# ----- event labels -----


class EventLabelPayload(BaseModel):
    label: str
    correct_label: str | None = None
    submit_plus: bool = False


def _queue_label_upload(
    settings: Settings, *, event_id: str, label: str, submit: bool, plus_enabled: bool,
    now: float,
) -> dict[str, Any]:
    """The same rules as /label: any upload still queued for the event is
    cancelled first, so a relabel or an unticked toggle wins. Never raises --
    a Frigate+ problem must not undo the label write."""
    conn = open_sidecar(settings.sidecar.db_path)
    try:
        outbox.cancel_event(conn, event_id)
        conn.commit()
        if not submit:
            return _plus({"status": "none"})
        if not plus_enabled:
            return _plus({"status": "off"})
        if label not in ("tp", "fp"):
            return _plus({"status": "not_sent", "reason": "label_not_submittable"})
        try:
            q = outbox.enqueue_event(settings, conn, event_id=event_id, kind=label, now=now)
        except outbox.NotSubmittable as exc:
            return _plus({"status": "not_sent", "reason": exc.reason})
        conn.commit()
        return _plus({"status": "queued", "send_in_s": round(q.send_at - now)})
    finally:
        conn.close()


def _label_rows(
    conn: sqlite3.Connection, event_ids: Iterable[str]
) -> dict[str, dict[str, Any]]:
    ids = list(event_ids)
    if not ids:
        return {}
    q = ",".join("?" * len(ids))
    plus: dict[str, str] = {}
    # Newest non-cancelled upload per event; ids ascend with time.
    for r in conn.execute(
        f"SELECT event_id, status FROM plus_outbox WHERE event_id IN ({q}) "
        "AND status IN ('queued', 'sent', 'error') ORDER BY id",
        ids,
    ):
        plus[str(r["event_id"])] = str(r["status"])
    out: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
        f"SELECT event_id, label, correct_label, labeled_at, source FROM triage_labels "
        f"WHERE event_id IN ({q})",
        ids,
    ):
        eid = str(r["event_id"])
        out[eid] = {
            "label": r["label"],
            "correct_label": r["correct_label"],
            "labeled_at": _epoch(r["labeled_at"]) or 0.0,
            "source": "inbox" if r["source"] == "inbox" else "triage",
            "plus_status": plus.get(eid),
        }
    return out


@v1_router.put("/events/{event_id}/label", response_model=EventLabelResponse)
def put_event_label(
    event_id: str, payload: EventLabelPayload, request: Request
) -> dict[str, Any]:
    """Mark any event real (`tp`), a false alarm (`fp`) or not worth judging
    (`skip`). `correct_label` (fp only) names what it really was. With
    `submit_plus`, a tp/fp also queues its Frigate+ upload."""
    s = _settings(request)
    if payload.label not in LABELS:
        raise _invalid(f"label must be one of {', '.join(LABELS)}")
    correct = (payload.correct_label or "").strip() or None
    if correct is not None and payload.label != "fp":
        raise _invalid("correct_label goes with label fp")
    try:
        result = recorder_record(
            frigate_db=s.frigate.db_path, sidecar_db=s.sidecar.db_path, event_id=event_id,
            label=payload.label,  # type: ignore[arg-type]
            note="wrong label" if correct else None, force=True, correct_label=correct,
        )
    except EventNotFoundError as exc:
        raise _not_found("event not found") from exc
    now = time.time()
    plus = _queue_label_upload(
        s, event_id=event_id, label=payload.label, submit=payload.submit_plus,
        plus_enabled=_plus_enabled(request), now=now,
    )
    conn = open_sidecar(s.sidecar.db_path)
    try:
        row = _label_rows(conn, [event_id])[event_id]
    finally:
        conn.close()
    return {
        "t": now,
        "event_id": event_id,
        "label": row["label"],
        "correct_label": row["correct_label"],
        "labeled_at": row["labeled_at"],
        "source": row["source"],
        "before": result.get("before"),
        "undo_until": _undo_until(plus, now),
        "plus": plus,
    }


@v1_router.delete("/events/{event_id}/label", response_model=EventLabelClearResponse)
def delete_event_label(event_id: str, request: Request) -> dict[str, Any]:
    """Remove an event's label and cancel any upload still queued for it."""
    s = _settings(request)
    conn = open_sidecar(s.sidecar.db_path)
    try:
        outbox.cancel_event(conn, event_id)
        conn.commit()
    finally:
        conn.close()
    result = recorder_clear(sidecar_db=s.sidecar.db_path, event_id=event_id)
    return {"t": time.time(), "event_id": event_id, "cleared": bool(result["cleared"])}


@v1_router.get("/labels", response_model=LabelsResponse)
def get_labels(request: Request, event_ids: str = "") -> dict[str, Any]:
    """Labels for up to 200 events at once, for badges on a list of cards.
    Events without a label are absent."""
    ids = list(dict.fromkeys(_csv(event_ids)))
    if not ids or len(ids) > MAX_LABEL_IDS:
        raise _invalid(f"event_ids takes 1-{MAX_LABEL_IDS} comma-separated ids")
    conn = open_sidecar(_settings(request).sidecar.db_path)
    try:
        return {"t": time.time(), "labels": _label_rows(conn, ids)}
    finally:
        conn.close()


# ----- missed by Frigate (wildlife finder visits) -----


def _box_xywh(b: sqlite3.Row) -> list[float]:
    """The finder's corners as [x, y, w, h]."""
    x1, y1, x2, y2 = (float(b[k]) for k in ("x1", "y1", "x2", "y2"))
    # Rounded: a subtraction's float noise (0.15000000000000002) is no detail.
    return [round(v, 6) for v in (x1, y1, x2 - x1, y2 - y1)]


def _box_species(b: sqlite3.Row, model: str) -> dict[str, Any] | None:
    """A hit's classification in the sightings' `species` shape. Only the top
    rolled-up label and SpeciesNet's top class are stored, so each list holds
    at most one entry. The catch-all "animal" is no opinion: null."""
    label = b["suggestion"]
    if b["verdict"] != "animal" or not label or label == "animal":
        return None
    score = float(b["suggestion_score"] or 0.0)
    common = str(b["top_class"] or "")
    common_score = float(b["top_score"] or 0.0)
    return {
        "verdict": "animal",
        "label": label,
        "score": score,
        "common_name": common,
        "common_score": common_score,
        "candidates": [{"label": label, "score": score}],
        "top_classes": [{"name": common, "score": common_score}] if common else [],
        "model": model,
        "named": score >= NAME_MIN_SCORE,
        "boxes": None,
    }


def _frame(b: sqlite3.Row, start: float, model: str) -> dict[str, Any]:
    plus = b["plus_status"]
    return {
        "id": int(b["id"]),
        "t": float(b["frame_ts"]),
        "offset_s": round(float(b["frame_ts"]) - start, 1),
        "box": _box_xywh(b),
        "det_score": float(b["det_score"]),
        "species": _box_species(b, model),
        "has_crop": bool(b["crop_path"]),
        "has_frame": bool(b["frame_path"]),
        "plus_status": plus if plus in ("queued", "sent", "error") else None,
    }


def _strength(b: sqlite3.Row) -> float:
    """Detector confidence times "not rejected" confidence, as /wildlife ranks."""
    return float(b["det_score"] or 0) * (1 - float(b["reject_score"] or 0))


def _visit(
    v: sqlite3.Row, boxes: list[sqlite3.Row], model: str, *, all_frames: bool
) -> dict[str, Any]:
    start = float(v["start_ts"])
    shown = boxes
    if not all_frames and len(boxes) > HITS_PER_VISIT:
        shown = sorted(boxes, key=_strength, reverse=True)[:HITS_PER_VISIT]
    shown = sorted(shown, key=lambda b: float(b["frame_ts"]))
    # The visit's species: the label with the most summed score over every
    # hit, shown with its single strongest hit's classification.
    votes: dict[str, float] = {}
    best: dict[str, sqlite3.Row] = {}
    for b in boxes:
        if _box_species(b, model) is None:
            continue
        lab = str(b["suggestion"])
        votes[lab] = votes.get(lab, 0.0) + float(b["suggestion_score"] or 0.0)
        if lab not in best or float(b["suggestion_score"] or 0) > float(
            best[lab]["suggestion_score"] or 0
        ):
            best[lab] = b
    winner = max(votes, key=lambda k: votes[k]) if votes else None
    return {
        "id": int(v["id"]),
        "camera": v["camera"],
        "start": start,
        "end": float(v["end_ts"]),
        "hits": int(v["hits"]),
        "review": v["review"],
        "reviewed_at": _epoch(v["reviewed_at"]),
        "species": _box_species(best[winner], model) if winner else None,
        "plus_sent": sum(1 for b in boxes if b["plus_status"] == "sent"),
        "frames": [_frame(b, start, model) for b in shown],
    }


def _visits(
    settings: Settings, rows: list[sqlite3.Row], conn: sqlite3.Connection, *, all_frames: bool
) -> list[dict[str, Any]]:
    model = settings.wildlife.classifier_path.stem
    boxes: dict[int, list[sqlite3.Row]] = {int(v["id"]): [] for v in rows}
    if boxes:
        q = ",".join("?" * len(boxes))
        for b in conn.execute(
            f"SELECT * FROM wildlife_boxes WHERE visit_id IN ({q}) ORDER BY frame_ts",
            list(boxes),
        ):
            boxes[int(b["visit_id"])].append(b)
    return [_visit(v, boxes[int(v["id"])], model, all_frames=all_frames) for v in rows]


def _one_visit(settings: Settings, visit_id: int) -> dict[str, Any]:
    conn = open_sidecar(settings.sidecar.db_path)
    try:
        row = conn.execute("SELECT * FROM wildlife_visits WHERE id = ?", (visit_id,)).fetchone()
        if row is None:
            raise _not_found("visit not found")
        return _visits(settings, [row], conn, all_frames=True)[0]
    finally:
        conn.close()


@v1_router.get("/missed", response_model=MissedResponse)
def list_missed(
    request: Request,
    since: float | None = None,
    before: float | None = None,
    limit: int = Query(50, ge=1, le=200),
    camera: str | None = Query(None, description="Comma-separated cameras."),
    review: str = Query("pending", description="pending, kept, discarded or all."),
) -> dict[str, Any]:
    """Animals the wildlife finder found where Frigate tracked nothing, newest
    first by start. Defaults to the last 7 days, pending only."""
    if review not in (*REVIEWS, "all"):
        raise _invalid(f"review must be one of {', '.join((*REVIEWS, 'all'))}")
    s = _settings(request)
    now = time.time()
    clauses = ["start_ts >= ?"]
    args: list[Any] = [now - 7 * 86400 if since is None else since]
    if before is not None:
        clauses.append("start_ts < ?")
        args.append(before)
    if review != "all":
        clauses.append("review = ?")
        args.append(review)
    cameras = _csv(camera)
    if cameras:
        clauses.append(f"camera IN ({','.join('?' * len(cameras))})")
        args.extend(cameras)
    conn = open_sidecar(s.sidecar.db_path)
    try:
        rows = conn.execute(
            f"SELECT * FROM wildlife_visits WHERE {' AND '.join(clauses)} "
            "ORDER BY start_ts DESC, id DESC LIMIT ?",
            [*args, limit],
        ).fetchall()
        visits = _visits(s, rows, conn, all_frames=False)
    finally:
        conn.close()
    return {
        "t": now,
        "next_before": visits[-1]["start"] if len(visits) == limit else None,
        "visits": visits,
    }


@v1_router.get("/missed/summary", response_model=MissedSummaryResponse)
def missed_summary(request: Request, days: float = Query(7.0, ge=1, le=90)) -> dict[str, Any]:
    """Per scanned camera: Frigate's own wild-animal events against the
    finder's visits, as on /wildlife."""
    s = _settings(request)
    now = time.time()
    board = finder.scoreboard(s, days=days, now=now)
    keys = ("camera", "frigate_events", "visits", "pending", "kept", "discarded", "missed_share")
    last = finder.read_last_run(s) or {}
    return {
        "t": now,
        "days": days,
        "cameras": [{k: row[k] for k in keys} for row in board],
        "last_run": float(last["ran_at"]) if last.get("ran_at") else None,
    }


@v1_router.get("/missed/{visit_id}", response_model=MissedVisitResponse)
def get_missed(visit_id: int, request: Request) -> dict[str, Any]:
    """One visit with every frame."""
    return {**_one_visit(_settings(request), visit_id), "t": time.time()}


class MissedReviewPayload(BaseModel):
    review: str


@v1_router.post("/missed/{visit_id}/review", response_model=MissedVisitResponse)
def review_missed(
    visit_id: int, payload: MissedReviewPayload, request: Request
) -> dict[str, Any]:
    """Keep, discard or reset a visit. Idempotent; no Frigate+ upload (that
    is the inbox verdict's job)."""
    if payload.review not in REVIEWS:
        raise _invalid(f"review must be one of {', '.join(REVIEWS)}")
    s = _settings(request)
    now = time.time()
    stamp = (
        None if payload.review == "pending"
        else datetime.fromtimestamp(now, tz=timezone.utc).isoformat(timespec="seconds")
    )
    conn = open_sidecar(s.sidecar.db_path)
    try:
        cur = conn.execute(
            "UPDATE wildlife_visits SET review = ?, reviewed_at = ? WHERE id = ?",
            (payload.review, stamp, visit_id),
        )
        conn.commit()
    finally:
        conn.close()
    if not cur.rowcount:
        raise _not_found("visit not found")
    return {**_one_visit(s, visit_id), "t": now}


def _image(request: Request, frame_id: int, column: str) -> FileResponse:
    path = resolve_box_image(_settings(request), frame_id, column)
    return FileResponse(
        path, media_type="image/jpeg", headers={"Cache-Control": _IMAGE_CACHE}
    )


@v1_router.get("/missed/frames/{frame_id}/frame.jpg", response_class=FileResponse)
def missed_frame_image(frame_id: int, request: Request) -> FileResponse:
    """The frame the hit was found on, at most 960 px on its long edge, with
    the box already drawn on it."""
    return _image(request, frame_id, "frame_path")


@v1_router.get("/missed/frames/{frame_id}/crop.jpg", response_class=FileResponse)
def missed_crop_image(frame_id: int, request: Request) -> FileResponse:
    """The hit's box, cropped."""
    return _image(request, frame_id, "crop_path")
