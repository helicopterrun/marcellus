"""Species for external sightings (wildlife/sightings.py), and how they reach
the journal reads and the /v1/sources wire."""

from __future__ import annotations

import dataclasses
import io
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from marcellus import db
from marcellus.config import (
    BernardoSourceConfig,
    ExternalSourcesSection,
    Settings,
    SidecarSection,
    WildlifeSection,
)
from marcellus.external import store
from marcellus.external.bernardo import BernardoSource
from marcellus.models.wire import SightingDetail, SightingsResponse
from marcellus.routes.sources import sighting_detail, sighting_summary
from marcellus.wildlife import sightings
from marcellus.wildlife.engine import Detection, Frame

ROWS = json.loads(
    (Path(__file__).parent / "fixtures" / "external" / "bernardo" / "api_events_list.json")
    .read_text()
)
RACCOON = "x;mammalia;carnivora;procyonidae;procyon;lotor;northern raccoon"
BLANK = "f185;;;;;;blank"
NOW = ROWS[0]["start_time"] + 3600


def _jpeg_rotated() -> bytes:
    """A still stored the way Bernardo's IR camera stores them: pixels
    upside down plus EXIF Orientation 3. Red sits top-left in the file, so
    bottom-right as displayed."""
    im = Image.new("RGB", (40, 20), (0, 0, 0))
    im.paste((255, 0, 0), (0, 0, 20, 10))
    exif = Image.Exif()
    exif[0x0112] = 3
    buf = io.BytesIO()
    im.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


class Models:
    def __init__(self, top: list[tuple[str, float]]) -> None:
        self.top = top
        self.seen: list[tuple[int, int, int]] = []

    def classify(self, frame: Frame, boxes: list[Detection]) -> list[list[tuple[str, float]]]:
        im = Image.frombytes("RGB", (frame.width, frame.height), frame.rgb)
        for b in boxes:
            cx, cy = (b.x1 + b.x2) / 2 * frame.width, (b.y1 + b.y2) / 2 * frame.height
            self.seen.append(im.getpixel((int(cx), int(cy))))
        return [self.top for _ in boxes]


@pytest.fixture
def env(tmp_path: Path) -> tuple[Settings, sqlite3.Connection]:
    settings = Settings(
        sidecar=SidecarSection(db_path=tmp_path / "sidecar.db"),
        wildlife=WildlifeSection(enabled=True),
        external_sources=ExternalSourcesSection(
            enabled=True,
            sources=[BernardoSourceConfig(id="bernardo", base_url="http://pi:8000")],
        ),
    )
    conn = db.open_sidecar(settings.sidecar.db_path)
    src = BernardoSource(settings.external_sources.sources[0], clock=lambda: NOW)
    for row in ROWS:
        s = src.parse_row(row)
        if s.subject == "animal":
            # The displayed-orientation box: the bottom-right quarter.
            s = dataclasses.replace(
                s, boxes=(dataclasses.replace(s.boxes[0], box=(0.5, 0.5, 1.0, 1.0)),)
            )
        store.upsert_sighting(conn, s, "poll", NOW)
    return settings, conn


def _client(status: int = 200) -> Any:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path.startswith("/snap/")
        return httpx.Response(status, content=_jpeg_rotated() if status == 200 else b"")

    return lambda base, timeout: httpx.Client(
        base_url=base, transport=httpx.MockTransport(handler)
    )


def _run(settings: Settings, conn: sqlite3.Connection, models: Models, **kw: Any) -> dict:
    return sightings.run(
        settings, conn, lambda: models, now=NOW, deadline=float("inf"),
        client_factory=_client(**kw),
    )


def test_classifies_the_box_as_displayed(env: tuple[Settings, sqlite3.Connection]) -> None:
    settings, conn = env
    models = Models([(RACCOON, 0.9), (BLANK, 0.1)])
    assert _run(settings, conn, models) == {"due": 1, "done": 1, "no_media": 0, "error": 0}
    # EXIF orientation applied before cropping: the box centre lands on red.
    (r, g, b), = models.seen
    assert r > 200 and g < 60 and b < 60
    s = store.get_sighting(conn, "bernardo", ROWS[0]["event_key"])
    assert s is not None and s.species is not None
    assert (s.species["verdict"], s.species["label"]) == ("animal", "raccoon")
    assert s.species["common_name"] == "northern raccoon"
    assert s.species["candidates"] == [{"label": "raccoon", "score": 0.9}]
    assert s.species["top_classes"] == [
        {"name": "northern raccoon", "score": 0.9}, {"name": "blank", "score": 0.1},
    ]
    # Done once: a second run has nothing to do and loads no models.
    assert _run(settings, conn, Models([]))["due"] == 0


def test_species_survives_a_repoll_and_goes_with_prune(
    env: tuple[Settings, sqlite3.Connection],
) -> None:
    settings, conn = env
    _run(settings, conn, Models([(RACCOON, 0.9)]))
    src = BernardoSource(settings.external_sources.sources[0], clock=lambda: NOW + 60)
    row = {**ROWS[0], "end_time": ROWS[0]["end_time"] + 1}  # the source rewrote the row
    store.upsert_sighting(conn, src.parse_row(row), "poll", NOW + 60)
    listed = store.list_sightings(conn, source_id="bernardo")
    assert [x.species is not None for x in listed] == [x.subject == "animal" for x in listed]
    store.prune(conn, NOW + 86400)
    assert conn.execute("SELECT COUNT(*) FROM external_species").fetchone()[0] == 0


def test_gone_media_and_errors(env: tuple[Settings, sqlite3.Connection]) -> None:
    settings, conn = env
    assert _run(settings, conn, Models([]), status=404)["no_media"] == 1
    conn.execute("DELETE FROM external_species")
    for attempt in range(sightings.MAX_ATTEMPTS):
        assert _run(settings, conn, Models([]), status=500)["error"] == 1, attempt
    assert _run(settings, conn, Models([]), status=500)["due"] == 0  # given up
    s = store.get_sighting(conn, "bernardo", ROWS[0]["event_key"])
    assert s is not None and s.species is None  # only `done` rows are attached


def test_off_switch_and_unknown_sources(env: tuple[Settings, sqlite3.Connection]) -> None:
    settings, conn = env
    settings.wildlife.sightings = False
    assert _run(settings, conn, Models([]))["due"] == 0
    settings.wildlife.sightings = True
    settings.external_sources.sources[0].enabled = False
    assert _run(settings, conn, Models([]))["due"] == 0


def test_wire_and_title(env: tuple[Settings, sqlite3.Connection]) -> None:
    settings, conn = env
    _run(settings, conn, Models([(RACCOON, 0.9), (BLANK, 0.1)]))
    s = store.get_sighting(conn, "bernardo", ROWS[0]["event_key"])
    assert s is not None
    summary = sighting_summary(s, "Stairway Low")
    assert summary["title"] == "Raccoon · Stairway Low"
    assert summary["species"]["named"] is True and "boxes" not in summary["species"]
    SightingsResponse.model_validate({"sightings": [summary], "next_before": None})
    detail = sighting_detail(s, "Stairway Low")
    assert detail["species"]["boxes"][0]["index"] == 0
    SightingDetail.model_validate(detail)

    # Unsure: kept on the wire, but the title stays "Animal".
    unsure = dataclasses.replace(s, species={**s.species, "score": 0.3})
    assert sighting_summary(unsure, "Stairway Low")["title"] == "Animal · Stairway Low"
    assert sighting_summary(unsure, "Stairway Low")["species"]["named"] is False
    # Not classified yet: null.
    bare = dataclasses.replace(s, species=None)
    assert sighting_summary(bare, "Stairway Low")["species"] is None


def test_species_filter(env: tuple[Settings, sqlite3.Connection]) -> None:
    settings, conn = env
    _run(settings, conn, Models([(RACCOON, 0.9), (BLANK, 0.1)]))
    key = ROWS[0]["event_key"]
    got = store.list_sightings(conn, species=["raccoon", "cat"])
    assert [s.native_key for s in got] == [key]
    assert store.list_sightings(conn, species=["cat"]) == []
    # Below the naming bar it is not a raccoon yet.
    assert store.list_sightings(conn, species=["raccoon"], species_min_score=0.95) == []
