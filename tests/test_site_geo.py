"""`GET /v1/site/model` optional `geo`: resolution, rounding, ETag, validators.

All coordinates are synthetic.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from marcellus.config import (
    FrigateSection,
    PushSection,
    Settings,
    SidecarSection,
    SiteGeoSection,
    SiteModelSection,
)
from marcellus.push import site_pack
from marcellus.server import create_app
from tests.site_api_support import write_model_dir


@pytest.fixture(autouse=True)
def _isolated():
    site_pack.reset_for_tests()
    yield
    site_pack.reset_for_tests()


def _client(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path, *,
    geo: SiteGeoSection | None = None, enc: tuple[float | None, float | None] = (None, None),
) -> TestClient:
    config = tmp_path / "frigate-config.yml"
    config.write_text(yaml.safe_dump({"cameras": {}}))
    settings = Settings(
        frigate=FrigateSection(
            base_url="http://frigate.test:5000", config_path=config, db_path=frigate_db_path,
        ),
        sidecar=SidecarSection(db_path=sidecar_db_path, bind_port=5001, require_frigate_auth=False),
        push=PushSection(enabled=False, push_settings_path=str(tmp_path / "push_settings.json")),
        site_model=SiteModelSection(
            model_dir=str(write_model_dir(tmp_path / "m")), geo=geo or SiteGeoSection()
        ),
    )
    settings.encounters.latitude, settings.encounters.longitude = enc
    return TestClient(create_app(settings))


def test_geo_from_site_model_block_rounded(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path
) -> None:
    c = _client(tmp_path, frigate_db_path, sidecar_db_path, geo=SiteGeoSection(
        latitude=45.123456, longitude=-120.987654, north_offset_deg=-30.5))
    assert c.get("/v1/site/model").json()["geo"] == {
        "lat": 45.1235, "lon": -120.9877, "north_offset_deg": -30.5}


def test_geo_falls_back_to_encounters_and_offset_defaults_to_zero(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path
) -> None:
    c = _client(tmp_path, frigate_db_path, sidecar_db_path, enc=(45.0, -120.0))
    assert c.get("/v1/site/model").json()["geo"] == {
        "lat": 45.0, "lon": -120.0, "north_offset_deg": 0.0}


def test_each_coordinate_resolves_on_its_own_and_geo_wins(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path
) -> None:
    c = _client(tmp_path, frigate_db_path, sidecar_db_path,
                geo=SiteGeoSection(latitude=10.0), enc=(45.0, -120.0))
    assert c.get("/v1/site/model").json()["geo"]["lat"] == 10.0
    assert c.get("/v1/site/model").json()["geo"]["lon"] == -120.0


@pytest.mark.parametrize(
    ("geo", "enc"),
    [
        (SiteGeoSection(), (None, None)),
        (SiteGeoSection(latitude=45.0), (None, None)),
        (SiteGeoSection(longitude=-120.0), (None, None)),
        (SiteGeoSection(), (45.0, None)),
        (SiteGeoSection(north_offset_deg=10.0), (None, None)),
    ],
)
def test_geo_absent_unless_both_resolve(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
    geo: SiteGeoSection, enc: tuple[float | None, float | None],
) -> None:
    c = _client(tmp_path, frigate_db_path, sidecar_db_path, geo=geo, enc=enc)
    r = c.get("/v1/site/model")
    assert r.status_code == 200 and "geo" not in r.json()  # absent, not null


def test_etag_is_a_body_hash_that_changes_with_geo(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path
) -> None:
    c = _client(tmp_path, frigate_db_path, sidecar_db_path)
    without = c.get("/v1/site/model").headers["etag"]
    c.app.state.settings.site_model.geo = SiteGeoSection(latitude=45.0, longitude=-120.0)
    with_geo = c.get("/v1/site/model")
    assert with_geo.headers["etag"] != without
    c.app.state.settings.site_model.geo = SiteGeoSection(
        latitude=45.0, longitude=-120.0, north_offset_deg=5.0)
    assert c.get("/v1/site/model").headers["etag"] != with_geo.headers["etag"]
    assert c.get("/v1/site/model", headers={"If-None-Match": with_geo.headers["etag"]}
                 ).status_code == 200  # the old validator no longer matches


@pytest.mark.parametrize(
    "kw",
    [{"latitude": 90.1}, {"latitude": -90.1}, {"longitude": 180.1}, {"longitude": -180.1},
     {"north_offset_deg": 180.1}, {"north_offset_deg": -181.0}],
)
def test_validators_reject_out_of_range(kw: dict[str, float]) -> None:
    with pytest.raises(ValidationError):
        SiteGeoSection(**kw)


def test_validators_accept_bounds_and_defaults() -> None:
    g = SiteGeoSection(latitude=-90, longitude=180, north_offset_deg=-180)
    assert (g.latitude, g.longitude, g.north_offset_deg) == (-90, 180, -180)
    assert Settings().site_model.geo == SiteGeoSection(north_offset_deg=0.0)
    assert Settings().site_model.geo.latitude is None


def test_coordinates_are_not_logged(
    tmp_path: Path, frigate_db_path: Path, sidecar_db_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    c = _client(tmp_path, frigate_db_path, sidecar_db_path, enc=(45.4321, -120.1234))
    with caplog.at_level("DEBUG"):
        c.get("/v1/site/model")
    assert "45.4321" not in caplog.text and "120.1234" not in caplog.text
