"""SpeciesNet's second opinion on Frigate's animal events (wildlife/events.py),
and how it reaches /v1/events/search and /v1/events/species."""

from __future__ import annotations

import io
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from marcellus import db
from marcellus.config import FrigateSection, Settings, SidecarSection, WildlifeSection
from marcellus.models.wire import EventSpeciesResponse, SearchResultItem
from marcellus.server import create_app
from marcellus.wildlife import events
from marcellus.wildlife.engine import Frame

RACCOON = "x;mammalia;carnivora;procyonidae;procyon;lotor;northern raccoon"
RAT = "x;mammalia;rodentia;muridae;rattus;norvegicus;brown rat"
CAT = "x;mammalia;carnivora;felidae;felis;catus;domestic cat"
DOG = "x;mammalia;carnivora;canidae;canis;familiaris;domestic dog"
BLANK = "f185;;;;;;blank"


def _sp(label: str | None, score: float, verdict: str = "animal") -> dict[str, Any]:
    return {"verdict": verdict, "label": label, "score": score}


@pytest.mark.parametrize(
    ("species", "frigate", "agrees", "named"),
    [
        (_sp("raccoon", 0.9), "raccoon", True, True),
        (_sp("rodent", 0.6), "raccoon", False, True),  # night "raccoon" that was a rat
        (_sp("cat", 0.95), "dog", False, False),  # dogs are Frigate's call
        (_sp("dog", 0.9), "dog", True, True),
        (_sp("canid", 0.7), "dog", True, True),  # coarser, not a disagreement
        (_sp("possum", 0.8), "opossum", True, True),  # vocabularies mapped
        (_sp("rodent", 0.3), "raccoon", False, False),  # unsure
        (_sp(None, 0.9, "blank"), "rabbit", False, False),  # the pumpkin
        (_sp("animal", 0.59), "rodent", False, False),  # only got as far as "mammal"
    ],
)
def test_opinion(species: dict[str, Any], frigate: str, agrees: bool, named: bool) -> None:
    got = events.opinion(species, frigate, keep_labels=["dog"])
    assert (got["agrees"], got["named"], got["frigate_label"]) == (agrees, named, frigate)


def _add(path: Path, rows: list[tuple[str, str, str, float, list[float]]]) -> None:
    conn = sqlite3.connect(path)
    for eid, cam, label, start, box in rows:
        conn.execute(
            "INSERT INTO event (id, camera, label, start_time, end_time, has_snapshot, "
            "zones, data) VALUES (?, ?, ?, ?, ?, 1, '[]', ?)",
            (eid, cam, label, start, start + 20, json.dumps({"box": box, "score": 0.7})),
        )
    conn.commit()
    conn.close()


def _jpeg() -> bytes:
    """Red in the top-left quarter, where every test box sits."""
    im = Image.new("RGB", (40, 20), (0, 0, 0))
    im.paste((255, 0, 0), (0, 0, 20, 10))
    buf = io.BytesIO()
    im.save(buf, format="JPEG")
    return buf.getvalue()


class Models:
    """Answers per call from `by_order`, in the order the events are classified."""

    def __init__(self, by_order: list[list[tuple[str, float]]] | None = None) -> None:
        self.by_order = [list(x) for x in by_order or []]
        self.seen: list[tuple[int, int, int]] = []

    def classify(self, frame: Frame, boxes: list[Any]) -> list[list[tuple[str, float]]]:
        im = Image.frombytes("RGB", (frame.width, frame.height), frame.rgb)
        for b in boxes:
            cx, cy = (b.x1 + b.x2) / 2 * frame.width, (b.y1 + b.y2) / 2 * frame.height
            self.seen.append(im.getpixel((int(cx), int(cy))))
        return [self.by_order.pop(0) for _ in boxes]


NOW = time.time()
ROWS = [
    # Newest first, the order they are classified in.
    ("r1", "garden-animal", "raccoon", NOW - 600, [0.05, 0.05, 0.3, 0.3]),
    ("d1", "gate-face", "dog", NOW - 1200, [0.1, 0.1, 0.2, 0.2]),
    ("b1", "garden-animal", "rabbit", NOW - 1800, [0.1, 0.1, 0.2, 0.2]),
    ("gone", "garden-animal", "raccoon", NOW - 2400, [0.1, 0.1, 0.2, 0.2]),
]


# Newest first: r1, e3 (the shared fixture's dog), d1, b1 ("gone" has no snapshot).
ANSWERS = [
    [(RAT, 0.8), (RACCOON, 0.1)],
    [(DOG, 0.9)],
    [(CAT, 0.95), (DOG, 0.03)],
    [(BLANK, 0.9)],
]


@pytest.fixture
def settings(frigate_db_path: Path, sidecar_db_path: Path, tmp_path: Path) -> Settings:
    # The shared fixture times its events from the clock at fixture time, ROWS
    # from NOW (module import). Put the shared rows on NOW's clock too, or the
    # newest-first order (r1 before e3) flips once a long suite reaches this
    # module more than 300 s after collection.
    conn = sqlite3.connect(frigate_db_path)
    conn.execute(
        "UPDATE event SET start_time = start_time - ?1, end_time = end_time - ?1",
        (time.time() - NOW,),
    )
    conn.commit()
    conn.close()
    _add(frigate_db_path, ROWS)
    fake_config = tmp_path / "frigate-config.yml"
    fake_config.write_text("cameras: {}\n")
    return Settings(
        frigate=FrigateSection(
            base_url="http://frigate.test:5000", config_path=fake_config, db_path=frigate_db_path
        ),
        sidecar=SidecarSection(db_path=sidecar_db_path, require_frigate_auth=False),
        wildlife=WildlifeSection(enabled=True),
    )


def _client() -> httpx.Client:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.params["bbox"] == "0" and req.url.params["crop"] == "0"
        if "/gone/" in req.url.path:
            return httpx.Response(404)
        return httpx.Response(200, content=_jpeg())

    return httpx.Client(base_url="http://frigate.test:5000", transport=httpx.MockTransport(handler))


def _run(settings: Settings, models: Models) -> dict[str, int]:
    conn = db.open_joined(settings.frigate.db_path, settings.sidecar.db_path)
    try:
        return events.run(
            settings, conn, lambda: models, now=NOW, deadline=float("inf"),
            client_factory=_client,
        )
    finally:
        conn.close()


def test_run_classifies_snapshot_boxes(settings: Settings) -> None:
    models = Models(by_order=ANSWERS)
    stats = _run(settings, models)
    assert stats == {"due": 5, "done": 4, "no_media": 1, "error": 0, "pruned": 0}
    # Frigate's [x, y, w, h] became corners: every box centre lands on red.
    assert all(r > 200 and g < 60 for r, g, _ in models.seen), models.seen
    sc = db.open_sidecar(settings.sidecar.db_path)
    got = {r[0]: (r[1], r[2]) for r in sc.execute(
        "SELECT event_id, status, named_label FROM event_species")}
    assert got["r1"] == ("done", "rodent")
    assert got["d1"] == ("done", None)  # "cat" never overrules a dog
    assert got["b1"] == ("done", None)
    assert got["gone"] == ("no_media", None)
    # Done once: nothing left, and no models loaded for nothing.
    assert _run(settings, Models())["due"] == 0


def test_errors_retry_then_give_up(settings: Settings) -> None:
    settings.wildlife.event_labels = ["rabbit"]

    def broken() -> httpx.Client:
        return httpx.Client(
            base_url="http://frigate.test:5000",
            transport=httpx.MockTransport(lambda r: httpx.Response(500)),
        )

    def run() -> dict[str, int]:
        conn = db.open_joined(settings.frigate.db_path, settings.sidecar.db_path)
        try:
            return events.run(settings, conn, Models, now=NOW, deadline=float("inf"),
                              client_factory=broken)
        finally:
            conn.close()

    for _ in range(events.MAX_ATTEMPTS):
        assert run()["error"] == 1
    assert run()["due"] == 0
    settings.wildlife.events = False
    assert run() == {"due": 0, "done": 0, "no_media": 0, "error": 0, "pruned": 0}


def test_search_and_lookup(settings: Settings) -> None:
    models = Models(by_order=ANSWERS)
    _run(settings, models)
    client = TestClient(create_app(settings))

    def ids(**params: str) -> list[str]:
        r = client.get("/v1/events/search", params=params)
        assert r.status_code == 200, r.text
        for item in r.json():
            SearchResultItem.model_validate(item)
        return [i["id"] for i in r.json()]

    # The "raccoon" SpeciesNet named a rat is found as a rodent, not a raccoon;
    # the dog it called a cat is still a dog; unclassified events fall back to
    # Frigate's label.
    assert ids(species="rodent") == ["r1"]
    assert ids(species="Rodent") == ["r1"]  # case-insensitive
    assert ids(species="raccoon") == ["gone"]
    assert sorted(ids(species="dog")) == ["d1", "e3"]
    assert ids(species="cat") == []
    assert ids(species="rabbit") == ["b1"]

    by_id = {i["id"]: i for i in client.get("/v1/events/search").json()}
    assert by_id["r1"]["species"]["label"] == "rodent"
    assert by_id["r1"]["species"]["named"] is True
    assert by_id["d1"]["species"]["agrees"] is False
    assert by_id["e1"]["species"] is None  # a person

    r = client.get("/v1/events/species", params={"ids": "r1,d1,e1,nope"})
    assert r.status_code == 200
    body = EventSpeciesResponse.model_validate(r.json())
    assert set(body.species) == {"r1", "d1"}
    assert body.species["d1"].frigate_label == "dog"
    assert body.species["d1"].label == "cat" and not body.species["d1"].named

    too_many = ",".join(f"x{i}" for i in range(201))
    assert client.get("/v1/events/species", params={"ids": too_many}).status_code == 400


def test_prune_drops_rows_frigate_no_longer_has(settings: Settings) -> None:
    sc = db.open_sidecar(settings.sidecar.db_path)
    sc.execute(
        "INSERT INTO event_species (event_id, camera, frigate_label, start_time, status, "
        "classified_at) VALUES ('old', 'c', 'raccoon', ?, 'done', ?), "
        "('recent', 'c', 'raccoon', ?, 'done', ?)",
        (NOW - 30 * 86400, NOW, NOW - 3600, NOW),
    )
    sc.commit()
    settings.wildlife.event_labels = []
    conn = db.open_joined(settings.frigate.db_path, settings.sidecar.db_path)
    try:
        assert events.prune(conn, now=NOW) == 1
    finally:
        conn.close()
    left = [r[0] for r in sc.execute("SELECT event_id FROM event_species")]
    assert left == ["recent"]
