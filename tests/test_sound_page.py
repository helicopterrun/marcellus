"""`/sound` renders with external sources on and off; nav and registration."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from marcellus.config import FrigateSection, Settings, SidecarSection
from marcellus.server import create_app


class FakeService:
    def source_names(self) -> dict[str, str]:
        return {"cam1": "Wildlife <camera>"}


@pytest.fixture
def app(frigate_db_path: Path, sidecar_db_path: Path) -> object:
    settings = Settings(
        frigate=FrigateSection(base_url="http://127.0.0.1:1", db_path=frigate_db_path),
        sidecar=SidecarSection(
            db_path=sidecar_db_path, bind_port=5001, require_frigate_auth=False
        ),
    )
    return create_app(settings)


def test_sound_page_with_sources(app: object) -> None:
    app.state.external_sources = FakeService()  # type: ignore[attr-defined]
    r = TestClient(app).get("/sound")  # type: ignore[arg-type]
    assert r.status_code == 200
    assert r.text.count('class="page-title"') == 1
    assert '<h1 class="page-title">Sound</h1>' in r.text
    assert 'aria-current="page"' in r.text  # the nav marks Sound as the active page
    assert "data-snd" in r.text
    assert "cam1" in r.text
    # The source name is data: it must arrive escaped, never as markup.
    assert "<camera>" not in r.text
    assert "Wildlife \\u003ccamera\\u003e" in r.text or "&lt;camera&gt;" in r.text
    for m in re.findall(r'src="(/static/js/[^"]+)"', r.text):
        assert "?v=" in m, f"{m} lacks a cache-buster"


def test_sound_page_with_feature_disabled(app: object) -> None:
    r = TestClient(app).get("/sound")  # type: ignore[arg-type]
    assert r.status_code == 200
    assert '<h1 class="page-title">Sound</h1>' in r.text
    assert "/guide/external-sources" in r.text
    assert "data-snd " not in r.text
