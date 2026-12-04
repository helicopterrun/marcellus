"""`/v1` review inbox, event labels and missed detections (routes/review_v1.py)."""

from __future__ import annotations

import io
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from marcellus import db
from marcellus.config import (
    FrigateSection,
    Settings,
    SidecarSection,
    TriageSection,
    WildlifeCamera,
    WildlifeSection,
)
from marcellus.server import create_app
from marcellus.triage import plusmeta


def _jpeg() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (40, 30), (10, 20, 30)).save(buf, format="JPEG")
    return buf.getvalue()


def _meta() -> plusmeta.PlusMeta:
    return plusmeta.PlusMeta(
        ok=True,
        default_thresholds={"person": 0.6, "dog": 0.7, "car": 0.7},
        cameras=["alley-overview", "alley-east", "street-overview"],
        model_name="yolov9s",
        train_date="2026-01-01T00:00:00Z",
        labels={"person", "dog", "car", "squirrel"},
        verified_images={"alley-overview": 500, "alley-east": 500, "street-overview": 20},
    )


@pytest.fixture
def settings(
    frigate_db_path: Path, sidecar_db_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Settings:
    monkeypatch.setattr(plusmeta, "get", lambda s, refresh=False: _meta())
    return Settings(
        frigate=FrigateSection(base_url="http://frigate.test:5000", db_path=frigate_db_path),
        sidecar=SidecarSection(db_path=sidecar_db_path, bind_port=5001,
                               require_frigate_auth=False),
        triage=TriageSection(plus_delay_s=60.0, timezone="UTC"),
        wildlife=WildlifeSection(
            enabled=False,  # startup check_inputs would flag the missing models
            cameras={"alley-east": WildlifeCamera()},
            output_dir=tmp_path / "wildlife",
        ),
    )


@pytest.fixture
def client(settings: Settings) -> TestClient:
    app = create_app(settings)
    tc = TestClient(app)
    app.state.plus_enabled = True
    return tc


#: Off-centre and far from square, so a flipped or x1y1x2y2 box shows.
_CORNERS = (0.6, 0.1, 0.9, 0.25)
_XYWH = [0.6, 0.1, 0.3, 0.15]


def _seed_visit(
    settings: Settings, *, n: int = 3, suggestion: str = "squirrel", start: float | None = None,
) -> tuple[int, list[int]]:
    out = Path(settings.wildlife.output_dir) / "d"
    out.mkdir(parents=True, exist_ok=True)
    (out / "c.jpg").write_bytes(_jpeg())
    (out / "f.jpg").write_bytes(_jpeg())
    start = time.time() - 600 if start is None else start
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        vid = int(conn.execute(
            "INSERT INTO wildlife_visits (camera, start_ts, end_ts, hits, created_at) "
            "VALUES ('alley-east', ?, ?, ?, 'now')", (start, start + 40, n),
        ).lastrowid or 0)
        ids = []
        for i in range(n):
            ids.append(int(conn.execute(
                "INSERT INTO wildlife_boxes (camera, segment_ts, frame_ts, x1, y1, x2, y2, "
                "det_score, verdict, reject_score, suggestion, suggestion_score, top_class, "
                "top_score, visit_id, crop_path, frame_path, created_at) "
                "VALUES ('alley-east', ?, ?, ?, ?, ?, ?, ?, 'animal', .05, ?, .8, "
                "'eastern gray squirrel', .7, ?, 'd/c.jpg', 'd/f.jpg', 'now')",
                (start, start + i, *_CORNERS, 0.9 - i * 0.01, suggestion, vid),
            ).lastrowid or 0))
        conn.commit()
        return vid, ids
    finally:
        conn.close()


def _sql(settings: Settings, query: str, args: tuple[Any, ...] = ()) -> None:
    conn = db.open_sidecar(settings.sidecar.db_path)
    try:
        conn.execute(query, args)
        conn.commit()
    finally:
        conn.close()


# ----- capabilities -----


def test_capabilities_advertise_the_three_features(client: TestClient) -> None:
    caps = client.get("/v1/capabilities").json()
    assert caps["inbox"] == {
        "enabled": True, "daily_budget": 15, "plus": True, "undo_window_s": 60.0,
    }
    assert caps["labels"] == {"enabled": True}
    assert caps["missed"] == {"enabled": False, "cameras": ["alley-east"], "retention_days": 30}


# ----- inbox -----


def test_inbox_lists_events_and_visits_in_v1_shape(
    client: TestClient, settings: Settings
) -> None:
    vid, ids = _seed_visit(settings)
    body = client.get("/v1/inbox").json()
    assert body["t"] > 0
    assert set(body["outbox"]) == {"queued", "next_send_in_s", "errors", "sent_30d"}
    items = {i["key"]: i for i in body["items"]}
    ev = items["event:e2"]
    assert ev["kind"] == "event" and ev["event_id"] == "e2"
    assert ev["end"] == pytest.approx(ev["start"] + 30)
    assert ev["box"] == [0.1, 0.2, 0.3, 0.4] and ev["frames"] == []
    assert ev["verdict"] is None and "when" not in ev
    visit = items[f"visit:{vid}"]
    assert visit["visit_id"] == vid and visit["end"] == pytest.approx(visit["start"] + 40)
    assert [f["id"] for f in visit["frames"]] == ids  # strongest first
    frame = visit["frames"][0]
    assert frame["box"] == pytest.approx(_XYWH)
    assert frame["t"] == pytest.approx(visit["start"]) and frame["det_score"] == 0.9


def test_inbox_more_must_be_0_or_1(client: TestClient) -> None:
    assert client.get("/v1/inbox", params={"more": 2}).status_code == 422


def test_verdict_queues_with_an_undo_deadline_and_undo_takes_it_back(
    client: TestClient,
) -> None:
    r = client.post("/v1/inbox/verdict", json={"key": "event:e2", "verdict": "tp"})
    assert r.status_code == 200
    body = r.json()
    assert body["plus"] == {"status": "queued", "reason": None, "send_in_s": 60, "frames": None}
    assert body["undo_until"] == pytest.approx(body["t"] + 60)
    assert body["done_today"] == 1 and body["budget"] == 15
    r = client.post("/v1/inbox/undo", json={"key": "event:e2"})
    assert r.json()["undone"] is True and r.json()["reason"] is None
    assert r.json()["done_today"] == 0
    # Nothing left to undo.
    assert client.post("/v1/inbox/undo", json={"key": "event:e2"}).status_code == 404


def test_skip_needs_no_upload(client: TestClient) -> None:
    body = client.post("/v1/inbox/verdict", json={"key": "event:e2", "verdict": "skip"}).json()
    assert body["plus"]["status"] == "none" and body["undo_until"] is None


def test_verdict_with_plus_off_says_so(client: TestClient) -> None:
    client.app.state.plus_enabled = False  # type: ignore[attr-defined]
    body = client.post("/v1/inbox/verdict", json={"key": "event:e2", "verdict": "fp"}).json()
    assert body["plus"] == {
        "status": "off", "reason": "plus_not_enabled", "send_in_s": None, "frames": None,
    }


def test_keeping_a_visit_queues_its_frames(client: TestClient, settings: Settings) -> None:
    vid, _ = _seed_visit(settings)
    body = client.post("/v1/inbox/verdict", json={"key": f"visit:{vid}", "verdict": "tp"}).json()
    assert body["plus"]["status"] == "queued"
    assert body["plus"]["frames"] == settings.triage.wildlife_frames_per_visit


def test_undo_after_the_upload_left_says_already_sent(
    client: TestClient, settings: Settings
) -> None:
    client.post("/v1/inbox/verdict", json={"key": "event:e2", "verdict": "tp"})
    _sql(settings, "UPDATE plus_outbox SET status = 'sent', sent_at = ?", (time.time(),))
    body = client.post("/v1/inbox/undo", json={"key": "event:e2"}).json()
    assert body["undone"] is False and body["reason"] == "already_sent"


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        ({"key": "nope", "verdict": "tp"}, 422),
        ({"key": "visit:abc", "verdict": "tp"}, 422),
        ({"key": "event:e2", "verdict": "maybe"}, 422),
        ({"key": "event:zz", "verdict": "tp"}, 404),
        ({"key": "visit:999", "verdict": "tp"}, 404),
    ],
)
def test_bad_verdicts_are_refused(
    client: TestClient, payload: dict[str, str], status: int
) -> None:
    r = client.post("/v1/inbox/verdict", json=payload)
    assert r.status_code == status
    assert r.json()["detail"]["error"] == ("invalid" if status == 422 else "not_found")


def test_undo_of_an_unknown_or_unanswered_key_is_404(
    client: TestClient, settings: Settings
) -> None:
    vid, _ = _seed_visit(settings)
    assert client.post("/v1/inbox/undo", json={"key": "event:e2"}).status_code == 404
    assert client.post("/v1/inbox/undo", json={"key": f"visit:{vid}"}).status_code == 404
    assert client.post("/v1/inbox/undo", json={"key": "bad"}).status_code == 422


def test_old_inbox_routes_still_work(client: TestClient) -> None:
    assert client.get("/inbox.json").status_code == 200
    r = client.post("/inbox/verdict", json={"key": "event:e2", "verdict": "tp"})
    assert r.json()["ok"] is True
    assert client.post("/inbox/undo", json={"key": "event:e2"}).json()["ok"] is True


# ----- event labels -----


def test_label_put_get_delete(client: TestClient) -> None:
    r = client.put("/v1/events/e3/label", json={"label": "tp", "submit_plus": True})
    assert r.status_code == 200
    body = r.json()
    assert body["label"] == "tp" and body["source"] == "triage" and body["before"] is None
    assert body["plus"]["status"] == "queued"
    assert body["undo_until"] == pytest.approx(body["t"] + 60)
    assert body["labeled_at"] == pytest.approx(time.time(), abs=60)

    r = client.put("/v1/events/e3/label", json={"label": "fp", "correct_label": "cat"})
    body = r.json()
    assert body["before"] == "tp" and body["correct_label"] == "cat"
    assert body["plus"]["status"] == "none"  # not asked; the queued tp was cancelled

    labels = client.get("/v1/labels", params={"event_ids": "e3,e1,nope"}).json()["labels"]
    assert list(labels) == ["e3"]
    assert labels["e3"]["label"] == "fp" and labels["e3"]["plus_status"] is None

    assert client.delete("/v1/events/e3/label").json()["cleared"] is True
    assert client.delete("/v1/events/e3/label").json()["cleared"] is False
    assert client.get("/v1/labels", params={"event_ids": "e3"}).json()["labels"] == {}


def test_labels_carry_the_upload_status(client: TestClient, settings: Settings) -> None:
    client.put("/v1/events/e3/label", json={"label": "tp", "submit_plus": True})
    assert client.get("/v1/labels", params={"event_ids": "e3"}).json()["labels"]["e3"][
        "plus_status"] == "queued"
    _sql(settings, "UPDATE plus_outbox SET status = 'sent', sent_at = ?", (time.time(),))
    assert client.get("/v1/labels", params={"event_ids": "e3"}).json()["labels"]["e3"][
        "plus_status"] == "sent"


def test_inbox_verdicts_show_as_inbox_labels(client: TestClient) -> None:
    client.post("/v1/inbox/verdict", json={"key": "event:e2", "verdict": "wrong",
                                           "correct_label": "dog"})
    entry = client.get("/v1/labels", params={"event_ids": "e2"}).json()["labels"]["e2"]
    assert entry["source"] == "inbox" and entry["label"] == "fp"
    assert entry["correct_label"] == "dog"


@pytest.mark.parametrize(
    ("event_id", "payload", "status"),
    [
        ("e3", {"label": "maybe"}, 422),
        ("e3", {"label": "tp", "correct_label": "cat"}, 422),
        ("nope", {"label": "tp"}, 404),
    ],
)
def test_bad_labels_are_refused(
    client: TestClient, event_id: str, payload: dict[str, Any], status: int
) -> None:
    assert client.put(f"/v1/events/{event_id}/label", json=payload).status_code == status


def test_labels_take_one_to_two_hundred_ids(client: TestClient) -> None:
    assert client.get("/v1/labels").status_code == 422
    many = ",".join(f"e{i}" for i in range(201))
    assert client.get("/v1/labels", params={"event_ids": many}).status_code == 422
    ok = ",".join(f"e{i}" for i in range(200))
    assert client.get("/v1/labels", params={"event_ids": ok}).status_code == 200


def test_old_label_routes_still_work(client: TestClient) -> None:
    assert client.post("/label", json={"event_id": "e2", "label": "tp"}).json()["ok"] is True
    assert client.post("/clear-label", json={"event_id": "e2"}).json()["ok"] is True


# ----- missed by Frigate -----


def test_missed_lists_visits_with_xywh_boxes_and_species(
    client: TestClient, settings: Settings
) -> None:
    vid, ids = _seed_visit(settings)
    body = client.get("/v1/missed").json()
    assert body["next_before"] is None
    (visit,) = body["visits"]
    assert visit["id"] == vid and visit["review"] == "pending" and visit["reviewed_at"] is None
    assert visit["end"] - visit["start"] == pytest.approx(40)
    assert visit["species"]["label"] == "squirrel"
    assert visit["species"]["common_name"] == "eastern gray squirrel"
    assert visit["species"]["named"] is True and visit["species"]["boxes"] is None
    assert [f["id"] for f in visit["frames"]] == ids  # time order
    frame = visit["frames"][0]
    assert frame["box"] == pytest.approx(_XYWH)
    assert frame["has_crop"] and frame["has_frame"] and frame["plus_status"] is None


def test_catch_all_animal_is_no_species(client: TestClient, settings: Settings) -> None:
    _seed_visit(settings, suggestion="animal")
    (visit,) = client.get("/v1/missed").json()["visits"]
    assert visit["species"] is None and visit["frames"][0]["species"] is None


def test_missed_filters_pages_and_rejects_bad_values(
    client: TestClient, settings: Settings
) -> None:
    now = time.time()
    older, _ = _seed_visit(settings, n=1, start=now - 7200)
    newer, _ = _seed_visit(settings, n=1, start=now - 3600)
    page = client.get("/v1/missed", params={"limit": 1}).json()
    assert [v["id"] for v in page["visits"]] == [newer]
    assert page["next_before"] == pytest.approx(now - 3600)
    page = client.get(
        "/v1/missed", params={"limit": 1, "before": page["next_before"]}
    ).json()
    assert [v["id"] for v in page["visits"]] == [older]
    assert client.get("/v1/missed", params={"camera": "gate"}).json()["visits"] == []
    assert client.get("/v1/missed", params={"since": now - 5000}).json()["visits"][0][
        "id"] == newer
    r = client.get("/v1/missed", params={"review": "bogus"})
    assert r.status_code == 422 and r.json()["detail"]["error"] == "invalid"
    assert client.get("/v1/missed", params={"limit": 0}).status_code == 422


def test_missed_list_shows_the_strongest_twelve_detail_shows_all(
    client: TestClient, settings: Settings
) -> None:
    vid, ids = _seed_visit(settings, n=15)
    (visit,) = client.get("/v1/missed").json()["visits"]
    assert [f["id"] for f in visit["frames"]] == ids[:12]  # det_score falls with i
    assert len(client.get(f"/v1/missed/{vid}").json()["frames"]) == 15


def test_review_is_idempotent_and_moves_the_visit(
    client: TestClient, settings: Settings
) -> None:
    vid, _ = _seed_visit(settings)
    for _ in range(2):
        r = client.post(f"/v1/missed/{vid}/review", json={"review": "kept"})
        assert r.status_code == 200
        assert r.json()["review"] == "kept"
        assert r.json()["reviewed_at"] == pytest.approx(r.json()["t"], abs=1)
    assert client.get("/v1/missed").json()["visits"] == []
    assert client.get("/v1/missed", params={"review": "kept"}).json()["visits"][0]["id"] == vid
    back = client.post(f"/v1/missed/{vid}/review", json={"review": "pending"}).json()
    assert back["review"] == "pending" and back["reviewed_at"] is None
    assert client.post(f"/v1/missed/{vid}/review", json={"review": "x"}).status_code == 422
    assert client.post("/v1/missed/999/review", json={"review": "kept"}).status_code == 404
    assert client.get("/v1/missed/999").status_code == 404


def test_missed_images_cache_forever_and_404_when_gone(
    client: TestClient, settings: Settings
) -> None:
    _, ids = _seed_visit(settings, n=1)
    r = client.get(f"/v1/missed/frames/{ids[0]}/frame.jpg")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert client.get(f"/v1/missed/frames/{ids[0]}/crop.jpg").status_code == 200
    (Path(settings.wildlife.output_dir) / "d" / "c.jpg").unlink()
    assert client.get(f"/v1/missed/frames/{ids[0]}/crop.jpg").status_code == 404
    assert client.get("/v1/missed/frames/999/frame.jpg").status_code == 404


def test_missed_summary(client: TestClient, settings: Settings) -> None:
    _seed_visit(settings)
    body = client.get("/v1/missed/summary").json()
    assert body["days"] == 7.0 and body["last_run"] is None
    (cam,) = body["cameras"]
    assert cam["camera"] == "alley-east" and cam["visits"] == 1 and cam["pending"] == 1


def test_old_wildlife_routes_still_work(client: TestClient, settings: Settings) -> None:
    vid, ids = _seed_visit(settings, n=1)
    assert client.get("/wildlife.json").json()["visits"][0]["id"] == vid
    assert client.get(f"/wildlife/boxes/{ids[0]}/crop.jpg").status_code == 200
    r = client.post(f"/wildlife/visits/{vid}/review", json={"review": "kept"})
    assert r.json()["ok"] is True
