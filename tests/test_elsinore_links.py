from urllib.parse import parse_qs, urlsplit

import pytest

from marcellus.elsinore_links import elsinore_link

T = 1796551200.0


def _params(url: str) -> dict[str, str]:
    parts = urlsplit(url)
    raw = parts.fragment or parts.query
    return {k: v[0] for k, v in parse_qs(raw).items()}


def test_moment_web_form_keeps_parameters_in_the_fragment() -> None:
    url = elsinore_link("gate-face", T)
    assert url == "https://helicopterrun.github.io/Elsinore/go#v=1&k=m&c=gate-face&t=1796551200"
    assert urlsplit(url).query == ""


def test_app_form_uses_the_query() -> None:
    assert elsinore_link("gate-face", T, web=False) == "elsinore://go?v=1&k=m&c=gate-face&t=1796551200"


def test_event_with_id_and_end() -> None:
    p = _params(elsinore_link("alley-wide", T, end=T + 45, event_id="1796551200.123456-abc123"))
    assert p == {"v": "1", "k": "e", "c": "alley-wide", "t": "1796551200",
                 "e": "1796551245", "id": "1796551200.123456-abc123"}


def test_range_is_capped_at_one_hour() -> None:
    p = _params(elsinore_link("street", T, end=T + 7200))
    assert p["k"] == "r" and p["e"] == "1796554800"


def test_tenth_of_a_second_precision() -> None:
    assert _params(elsinore_link("shed", T + 0.04))["t"] == "1796551200"
    assert _params(elsinore_link("shed", T + 0.26))["t"] == "1796551200.3"


@pytest.mark.parametrize("camera", ["Gate Face", "", "a/b", "x" * 65])
def test_camera_must_be_a_frigate_id(camera: str) -> None:
    with pytest.raises(ValueError):
        elsinore_link(camera, T)


def test_bad_inputs_are_rejected() -> None:
    with pytest.raises(ValueError):
        elsinore_link("gate-face", 1000.0)
    with pytest.raises(ValueError):
        elsinore_link("gate-face", T, end=T - 1, kind="r")
    with pytest.raises(ValueError):
        elsinore_link("gate-face", T, event_id="has space")


def test_event_end_before_start_is_dropped_not_sent() -> None:
    assert "e" not in _params(elsinore_link("gate-face", T, end=T - 5, event_id="abc"))
