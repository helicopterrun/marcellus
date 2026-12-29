"""Sound routes in `routes/sources.py`: the sighting recording relay, the
history coverage + cut routes with their LAN/config gates, and the /sound page."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from marcellus import db
from marcellus.config import BernardoSourceConfig, ExternalSourcesSection, Settings
from marcellus.external import store
from marcellus.external.bernardo import BernardoSource
from marcellus.external.media import SourceHttp
from marcellus.external.service import ExternalSourceService
from marcellus.models.wire import (
    AudioActivityResponse,
    SightingDetail,
    SightingSummary,
    SourceAudioResponse,
)
from marcellus.routes import sources

FIX = Path(__file__).parent / "fixtures" / "external" / "bernardo"
ROWS: list[dict[str, Any]] = json.loads((FIX / "api_events_list.json").read_text())
NOW = 1792123600.0
RAW = "/media/_events/cam/evt_20261015_210520.mic.flac"
RAW2 = "/media/_events/cam2/evt_20261015_210520.mic.flac"
LAN = ("10.1.2.3", 51000)  # any RFC 1918 address; 192.0.2.x is documentation, not LAN
PUBLIC = ("203.0.113.9", 51000)
HOST = "secret-pi.internal"


class Upstream:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.ring_status = 200
        self.media_status = 200
        self.cut_status = 200
        self.settings: Any = {"audio_notch": json.dumps([{"f": 27.1, "track": 4.2}])}
        self.media_headers = {"cache-control": "public, max-age=3600", "accept-ranges": "bytes"}
        self.fail = False
        self.activity_status = 200
        self.activity_body: Any = None

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if self.fail:
            raise httpx.ConnectError("down")
        path = req.url.path
        if path == "/api/audio/ring":
            if self.ring_status != 200:
                return httpx.Response(self.ring_status)
            return httpx.Response(
                200,
                json={
                    "start_ts": NOW - 3600,
                    "end_ts": NOW,
                    "ranges": [
                        {"start_ts": NOW - 3600, "end_ts": NOW - 1800},
                        {"start_ts": NOW - 1700, "end_ts": NOW},
                    ],
                    "max_s": 600,
                    "server_ts": NOW + 5,
                },
            )
        if path == "/api/settings":
            return httpx.Response(200, json=self.settings)
        if path == "/api/audio/activity":
            if self.activity_status != 200:
                return httpx.Response(self.activity_status)
            if self.activity_body is not None:
                return httpx.Response(200, json=self.activity_body)
            return httpx.Response(200, json=activity_body(req))
        if path == "/api/audio/ring.flac":
            if self.cut_status != 200:
                return httpx.Response(self.cut_status)
            return httpx.Response(
                200,
                content=b"fLaC-cut",
                headers={
                    "content-type": "audio/flac",
                    "x-audio-start": req.url.params["start"],
                    "x-audio-missing-s": "0.0",
                    "accept-ranges": "bytes",
                    "cache-control": "public, max-age=3600",
                },
            )
        if path.startswith("/media/"):
            if self.media_status != 200:
                return httpx.Response(self.media_status)
            rng = req.headers.get("range")
            if rng:
                return httpx.Response(
                    206,
                    content=b"cde",
                    headers={
                        **self.media_headers,
                        "content-type": "audio/flac",
                        "content-range": "bytes 2-4/10",
                    },
                )
            headers = {**self.media_headers, "content-type": "audio/flac"}
            return httpx.Response(200, content=b"0123456789", headers=headers)
        return httpx.Response(404)


BANDS = [
    {"name": "low", "lo_hz": 100, "hi_hz": 1000},
    {"name": "mid", "lo_hz": 1000, "hi_hz": 4000},
    {"name": "high", "lo_hz": 4000, "hi_hz": 10000},
    {"name": "all", "lo_hz": 100, "hi_hz": 20000},
]


def activity_body(req: httpx.Request | None = None) -> dict[str, Any]:
    step = int(req.url.params.get("step", 60)) if req else 60
    start = float(req.url.params["start"]) if req and "start" in req.url.params else NOW - 180
    start = start // step * step
    return {
        "start_ts": start,
        "step_s": step,
        "bands": BANDS,
        "level": {
            "low": [-61.2, None, -40.0],
            "mid": [-70.0, None, -55.5],
            "high": [-80.1, None, -75.0],
            "all": [-60.0, None, -39.9],
        },
        "peak": {
            "low": [-48.0, None, -30.0],
            "mid": [-60.0, None, -45.5],
            "high": [-70.1, None, -65.0],
            "all": [-47.0, None, -29.9],
        },
        "pending": 2,
        "server_ts": NOW + 5,
    }


def audio_row(key_suffix: str = "", *, dropped: bool = False, final: bool = True) -> dict[str, Any]:
    row = copy.deepcopy(ROWS[0])
    data = json.loads(row["data"]) if isinstance(row["data"], str) else row["data"]
    data["streams"]["cam"]["audio"] = {"raw": RAW}
    data["streams"]["cam2"]["audio"] = {"raw": RAW2}
    if dropped:
        data["audio_dropped"] = True
    if not final:
        data.pop("classification", None)
        row["end_time"] = None
    row["data"] = data
    return row


class Env:
    def __init__(self, tmp_path: Path, *, mic_history: bool, kind_plain: bool = False) -> None:
        self.up = Upstream()
        cfg = BernardoSourceConfig(
            id="cam1", base_url=f"http://{HOST}:8000", name="Cam One", mic_history=mic_history
        )
        s = Settings()
        s.sidecar.db_path = tmp_path / "side.db"
        s.external_sources = ExternalSourcesSection(enabled=True, sources=[cfg])
        self.src = BernardoSource(cfg, clock=lambda: NOW)
        http = SourceHttp([self.src], transport=httpx.MockTransport(self.up.handler))
        self.svc = ExternalSourceService(s, sources=[self.src], http=http, clock=lambda: NOW)
        self.app = FastAPI()
        self.app.include_router(sources.v1_router)
        self.app.state.external_sources = self.svc

    def put(self, row: dict[str, Any]) -> str:
        sg = self.src.parse_row(row)
        conn = db.open_sidecar(self.svc.db_path)
        store.upsert_sighting(conn, sg, "poll", 1.0)
        conn.close()
        return sg.native_key

    def client(self, addr: tuple[str, int] | None = LAN) -> TestClient:
        return TestClient(self.app, client=addr) if addr else TestClient(self.app)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path, mic_history=True)


@pytest.fixture
def env_off(tmp_path: Path) -> Env:
    return Env(tmp_path, mic_history=False)


# ----------------------------------------------------------- wire shape


def test_wire_audio_fields_when_final(env: Env) -> None:
    key = env.put(audio_row())
    c = env.client()
    base = f"/v1/sources/cam1/sightings/{key}"
    d = c.get(base).json()
    SightingDetail.model_validate(d)
    assert d["audio_url"] == base + "/audio/cam2"  # cam2: same mic, longer file
    # The offset only holds within one stream, so the summary has none.
    assert "audio_offset_s" not in d
    assert [(s["name"], s["audio_url"], s["audio_offset_s"]) for s in d["streams"]] == [
        ("cam", base + "/audio/cam", 5.0),
        ("cam2", base + "/audio/cam2", 5.0),
    ]
    lst = c.get("/v1/sightings").json()["sightings"][0]
    SightingSummary.model_validate(lst)
    assert lst["audio_url"] == base + "/audio/cam2"


def test_wire_audio_null_until_final_and_when_dropped(env: Env) -> None:
    pending = env.put(audio_row(final=False))
    d = env.client().get(f"/v1/sources/cam1/sightings/{pending}").json()
    assert d["final"] is False
    assert d["audio_url"] is None
    assert all(s["audio_url"] is None for s in d["streams"])

    env2 = env
    dropped_row = audio_row(dropped=True)
    dropped_row["event_key"] = "20261015_999999"
    dropped_row["id"] = 9999
    key = env2.put(dropped_row)
    d = env2.client().get(f"/v1/sources/cam1/sightings/{key}").json()
    assert d["audio_url"] is None
    assert d["has_audio"] is False


def test_no_upstream_path_in_any_json(env: Env) -> None:
    key = env.put(audio_row())
    c = env.client()
    bodies = [
        c.get(f"/v1/sources/cam1/sightings/{key}").text,
        c.get("/v1/sightings").text,
        c.get("/v1/sources/cam1/audio").text,
    ]
    for text in bodies:
        for bad in ("/media/", ".mic.flac", HOST, "/api/audio", "ring.flac"):
            assert bad not in text


# ------------------------------------------------------ recording relay


def test_audio_404_while_not_final(env: Env) -> None:
    key = env.put(audio_row(final=False))
    r = env.client().get(f"/v1/sources/cam1/sightings/{key}/audio/cam")
    assert r.status_code == 404 and r.json()["detail"]["error"] == "no_media"
    assert env.up.requests == []


def test_audio_404_unknown_stream_dropped_missing(env: Env) -> None:
    key = env.put(audio_row())
    c = env.client()
    assert c.get(f"/v1/sources/cam1/sightings/{key}/audio/nope").status_code == 404
    assert c.get("/v1/sources/cam1/sightings/missing/audio/cam").status_code == 404
    assert c.get("/v1/sources/zzz/sightings/x/audio/cam").status_code == 404
    row = audio_row(dropped=True)
    row["event_key"], row["id"] = "20261015_888888", 8888
    k2 = env.put(row)
    assert c.get(f"/v1/sources/cam1/sightings/{k2}/audio/cam").status_code == 404
    assert env.up.requests == []


def test_audio_no_store_replaces_upstream_cache_control(env: Env) -> None:
    key = env.put(audio_row())
    r = env.client().get(f"/v1/sources/cam1/sightings/{key}/audio/cam2")
    assert r.status_code == 200 and r.content == b"0123456789"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["content-type"] == "audio/flac"
    assert env.up.requests[0].url.path == RAW2


def test_audio_range_works(env: Env) -> None:
    key = env.put(audio_row())
    r = env.client().get(
        f"/v1/sources/cam1/sightings/{key}/audio/cam", headers={"Range": "bytes=2-4"}
    )
    assert r.status_code == 206 and r.content == b"cde"
    assert r.headers["content-range"] == "bytes 2-4/10"
    assert r.headers["cache-control"] == "no-store"
    assert env.up.requests[0].headers["range"] == "bytes=2-4"


def test_audio_upstream_errors_are_no_store_too(env: Env) -> None:
    key = env.put(audio_row())
    env.up.media_status = 404
    r = env.client().get(f"/v1/sources/cam1/sightings/{key}/audio/cam")
    assert r.status_code == 404 and r.json() == {"error": "media_gone"}
    assert r.headers["cache-control"] == "no-store"
    env.up.fail = True
    r = env.client().get(f"/v1/sources/cam1/sightings/{key}/audio/cam")
    assert r.status_code == 502 and HOST not in r.text


# --------------------------------------------------------- history info


def info(env: Env, addr: tuple[str, int] | None = LAN, **kw: Any) -> dict[str, Any]:
    r = env.client(addr).get("/v1/sources/cam1/audio", **kw)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    SourceAudioResponse.model_validate(r.json())
    out: dict[str, Any] = r.json()
    return out


def test_history_happy_path(env: Env) -> None:
    d = info(env)
    assert d["source"] == "cam1" and d["source_name"] == "Cam One"
    h = d["history"]
    assert h["available"] is True and h["reason"] is None
    assert (h["start"], h["end"], h["max_s"]) == (NOW - 3600, NOW, 600.0)
    assert h["ranges"] == [
        {"start": NOW - 3600, "end": NOW - 1800},
        {"start": NOW - 1700, "end": NOW},
    ]
    assert d["hum"] == [{"hz": 27.1, "width_hz": 4.2}]


def test_history_off_does_not_call_ring(env_off: Env) -> None:
    d = info(env_off)
    h = d["history"]
    assert h == {
        "available": False,
        "reason": "off",
        "start": None,
        "end": None,
        "ranges": [],
        "max_s": 0.0,
        "activity": False,
    }
    assert "/api/audio/ring" not in env_off.up.paths()
    assert d["hum"] == [{"hz": 27.1, "width_hz": 4.2}]  # hum is not private


@pytest.mark.parametrize("addr", [PUBLIC, None, ("testclient", 50000)])
def test_history_lan_only(env: Env, addr: Any) -> None:
    d = info(env, addr)
    assert d["history"]["reason"] == "lan_only" and d["history"]["available"] is False
    assert d["history"]["ranges"] == [] and d["history"]["max_s"] == 0.0
    assert "/api/audio/ring" not in env.up.paths()


def test_history_lan_only_with_public_forwarded_for(env: Env) -> None:
    d = info(env, LAN, headers={"X-Forwarded-For": "198.51.100.7"})
    assert d["history"]["reason"] == "lan_only"
    assert "/api/audio/ring" not in env.up.paths()


def test_history_unavailable_and_hum_empty(env: Env) -> None:
    env.up.fail = True
    d = info(env)
    assert d["history"]["reason"] == "unavailable" and d["history"]["available"] is False
    assert d["hum"] == []
    env.up.fail = False
    env.up.ring_status = 500
    d = info(env)
    assert d["history"]["reason"] == "unavailable" and d["hum"] == []


def test_history_hum_malformed_is_empty_but_history_ok(env: Env) -> None:
    env.up.settings = {"audio_notch": "{{{"}
    d = info(env)
    assert d["history"]["available"] is True and d["hum"] == []


def test_history_unsupported_source(env: Env) -> None:
    class Bare:
        id = "bare"
        name = "Bare"

    class Svc:
        db_path = env.svc.db_path

        def source_name(self, source_id: str) -> str | None:
            return "Bare" if source_id == "bare" else None

    env.app.state.external_sources = Svc()
    c = env.client()
    d = c.get("/v1/sources/bare/audio").json()
    assert d["history"]["reason"] == "unsupported" and d["hum"] == []
    r = c.get("/v1/sources/bare/audio/history", params={"start": NOW})
    assert r.status_code == 404 and r.json()["detail"]["error"] == "no_audio_history"


def test_history_info_unknown_source_and_disabled(env: Env) -> None:
    r = env.client().get("/v1/sources/nope/audio")
    assert r.status_code == 404 and r.json()["detail"]["error"] == "unknown_source"
    app = FastAPI()
    app.include_router(sources.v1_router)
    r = TestClient(app).get("/v1/sources/cam1/audio")
    assert r.status_code == 404 and r.json()["detail"]["error"] == "external_sources_disabled"
    r = TestClient(app).get("/v1/sources/cam1/audio/history", params={"start": 1})
    assert r.status_code == 404


# ---------------------------------------------------------- history cut


def cut(env: Env, addr: Any = LAN, **kw: Any) -> httpx.Response:
    params = kw.pop("params", {"start": NOW - 120})
    return env.client(addr).get("/v1/sources/cam1/audio/history", params=params, **kw)


def test_cut_happy_path_and_headers(env: Env) -> None:
    r = cut(env, params={"start": 1792123456.5, "seconds": 90})
    assert r.status_code == 200 and r.content == b"fLaC-cut"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["x-audio-start"] == "1792123456.500"
    assert r.headers["x-audio-missing-s"] == "0.0"
    assert r.headers["content-type"] == "audio/flac"
    assert "accept-ranges" not in r.headers
    up = env.up.requests[0]
    assert up.url.path == "/api/audio/ring.flac"
    assert up.url.params["start"] == "1792123456.500" and up.url.params["seconds"] == "90"


def test_cut_default_seconds_is_60(env: Env) -> None:
    assert cut(env).status_code == 200
    assert env.up.requests[0].url.params["seconds"] == "60"


def test_cut_does_not_forward_range_or_conditionals(env: Env) -> None:
    conditional = {
        "Range": "bytes=5-",
        "If-None-Match": '"x"',
        "If-Modified-Since": "Mon, 1 Jan 2000",
    }
    r = cut(env, headers=conditional)
    assert r.status_code == 200 and r.content == b"fLaC-cut"
    sent = env.up.requests[0].headers
    for h in ("range", "if-none-match", "if-modified-since"):
        assert h not in sent


@pytest.mark.parametrize("seconds", [0, 0.5, 601, -5, "x"])
def test_cut_seconds_bounds(env: Env, seconds: Any) -> None:
    r = cut(env, params={"start": NOW, "seconds": seconds})
    assert r.status_code == 422
    assert env.up.requests == []


@pytest.mark.parametrize("seconds", [1, 600])
def test_cut_seconds_edges_ok(env: Env, seconds: int) -> None:
    assert cut(env, params={"start": NOW, "seconds": seconds}).status_code == 200


@pytest.mark.parametrize("start", ["nan", "inf", "-inf", "0", "-3", "abc"])
def test_cut_bad_start(env: Env, start: str) -> None:
    assert cut(env, params={"start": start}).status_code == 422
    assert env.up.requests == []
    assert cut(env, params={}).status_code == 422


def test_cut_refused_off_lan_unknown_unsupported(env: Env, env_off: Env) -> None:
    r = cut(env_off)
    assert r.status_code == 403 and r.json()["detail"]["error"] == "mic_history_off"
    assert env_off.up.requests == []

    r = cut(env, PUBLIC)
    assert r.status_code == 403 and r.json()["detail"]["error"] == "mic_history_lan_only"
    r = cut(env, LAN, headers={"X-Forwarded-For": "203.0.113.1"})
    assert r.status_code == 403 and r.json()["detail"]["error"] == "mic_history_lan_only"
    r = cut(env, ("testclient", 50000))
    assert r.status_code == 403
    assert env.up.requests == []  # the ring is never called when refused

    r = env.client().get("/v1/sources/zzz/audio/history", params={"start": NOW})
    assert r.status_code == 404 and r.json()["detail"]["error"] == "unknown_source"


def test_cut_off_is_reported_before_lan(env_off: Env) -> None:
    r = cut(env_off, PUBLIC)
    assert r.json()["detail"]["error"] == "mic_history_off"


def test_cut_media_gone_and_unavailable(env: Env) -> None:
    env.up.cut_status = 404
    r = cut(env)
    assert r.status_code == 404 and r.json() == {"error": "media_gone"}
    assert r.headers["cache-control"] == "no-store"
    env.up.cut_status = 400
    assert cut(env).status_code == 502
    env.up.fail = True
    r = cut(env)
    assert r.status_code == 502 and HOST not in r.text


def test_cut_lock_released_after_upstream_error(env: Env) -> None:
    env.up.fail = True
    assert cut(env).status_code == 502
    assert not env.svc.http._cut_locks["cam1"].locked()
    env.up.fail = False
    assert cut(env).status_code == 200


async def test_cut_lock_released_after_cancelled_request(tmp_path: Path) -> None:
    env = Env(tmp_path, mic_history=True)
    gate = asyncio.Event()
    started = asyncio.Event()

    async def handler(req: httpx.Request) -> httpx.Response:
        started.set()
        await gate.wait()
        return httpx.Response(200, content=b"x")

    env.svc.http = SourceHttp([env.src], transport=httpx.MockTransport(handler))
    t = asyncio.create_task(env.svc.relay_audio_history("cam1", NOW, 60))
    await started.wait()
    assert env.svc.http._cut_locks["cam1"].locked()
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert not env.svc.http._cut_locks["cam1"].locked()
    gate.set()
    r = await asyncio.wait_for(env.svc.relay_audio_history("cam1", NOW, 60), 2)
    assert r.status_code == 200


# --------------------------------------------------------- capabilities


def test_capabilities_audio_history(tmp_path: Path) -> None:
    on = Env(tmp_path / "on", mic_history=True) if (tmp_path / "on").mkdir() is None else None
    off = Env(tmp_path / "off", mic_history=False) if (tmp_path / "off").mkdir() is None else None
    assert on is not None and off is not None
    assert on.svc.capabilities()["sources"][0]["audio_history"] is True
    assert off.svc.capabilities()["sources"][0]["audio_history"] is False


# ------------------------------------------------------ sound activity


def act(env: Env, addr: Any = LAN, **params: Any) -> httpx.Response:
    return env.client(addr).get("/v1/sources/cam1/audio/activity", params=params)


def test_activity_passes_the_device_summary_through_typed(env: Env) -> None:
    r = act(env, start=NOW - 180, end=NOW, step=60)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    AudioActivityResponse.model_validate(r.json())
    d = r.json()
    assert d == activity_body(env.up.requests[0])
    assert d["level"]["low"] == [-61.2, None, -40.0] and d["pending"] == 2
    q = env.up.requests[0].url
    assert q.path == "/api/audio/activity"
    assert q.params["step"] == "60" and q.params["start"] == f"{NOW - 180:.3f}"
    assert q.params["end"] == f"{NOW:.3f}"


def test_activity_defaults_send_only_the_step(env: Env) -> None:
    assert act(env).status_code == 200
    assert dict(env.up.requests[0].url.params) == {"step": "60"}


@pytest.mark.parametrize(
    "params,code",
    [
        ({"step": 30}, "bad_step"),
        ({"step": 0}, "bad_step"),
        ({"start": -1}, "bad_start"),
        ({"start": "nan"}, "bad_start"),
        ({"end": "inf"}, "bad_end"),
        ({"start": 200, "end": 100}, "bad_range"),
        ({"start": 100, "end": 100}, "bad_range"),
    ],
)
def test_activity_bad_parameters_never_reach_the_device(
    env: Env, params: dict[str, Any], code: str
) -> None:
    r = act(env, **params)
    assert r.status_code == 422 and r.json()["detail"]["error"] == code
    assert env.up.requests == []
    assert act(env, step="x").status_code == 422


def test_activity_access_rules_match_the_history_cut(env: Env, env_off: Env) -> None:
    r = act(env_off)
    assert r.status_code == 403 and r.json()["detail"]["error"] == "mic_history_off"
    for addr in (PUBLIC, None, ("testclient", 50000)):
        r = act(env, addr)
        assert r.status_code == 403 and r.json()["detail"]["error"] == "mic_history_lan_only"
    r = env.client(LAN).get(
        "/v1/sources/cam1/audio/activity", headers={"X-Forwarded-For": "198.51.100.7"}
    )
    assert r.status_code == 403
    assert env.up.requests == [] and env_off.up.requests == []


def test_activity_unknown_source_and_unsupported_and_disabled(env: Env) -> None:
    r = env.client().get("/v1/sources/nope/audio/activity")
    assert r.status_code == 404 and r.json()["detail"]["error"] == "unknown_source"

    class Svc:
        db_path = env.svc.db_path

        def source_name(self, source_id: str) -> str | None:
            return "Bare" if source_id == "bare" else None

    env.app.state.external_sources = Svc()
    r = env.client().get("/v1/sources/bare/audio/activity")
    assert r.status_code == 404 and r.json()["detail"]["error"] == "no_audio_history"
    app = FastAPI()
    app.include_router(sources.v1_router)
    r = TestClient(app).get("/v1/sources/cam1/audio/activity")
    assert r.status_code == 404 and r.json()["detail"]["error"] == "external_sources_disabled"


def test_activity_old_device_is_not_offered_not_a_502(env: Env) -> None:
    env.up.activity_status = 404
    r = act(env)
    assert r.status_code == 404 and r.json()["detail"]["error"] == "no_audio_activity"


def test_activity_device_down_or_broken_is_502_without_the_host(env: Env) -> None:
    env.up.fail = True
    r = act(env)
    assert r.status_code == 502 and r.json() == {"error": "upstream_unavailable"}
    assert HOST not in r.text and r.headers["cache-control"] == "no-store"
    env.up.fail = False
    env.up.activity_status = 500
    assert act(env).status_code == 502
    env.up.activity_status = 200
    env.up.activity_body = {"start_ts": 1, "step_s": 60, "bands": BANDS, "level": {}, "peak": {}}
    assert act(env).status_code == 502
    env.up.activity_body = ["not", "an", "object"]
    assert act(env).status_code == 502


def test_activity_nonfinite_levels_become_null(env: Env) -> None:
    body = activity_body()
    body["level"]["low"] = [-61.2, "x", None]
    env.up.activity_body = body
    assert act(env).json()["level"]["low"] == [-61.2, None, None]


def test_history_info_activity_flag_probes_once_and_remembers(env: Env) -> None:
    assert info(env)["history"]["activity"] is True
    assert info(env)["history"]["activity"] is True
    assert env.up.paths().count("/api/audio/activity") == 1  # one probe, then remembered


def test_history_info_activity_false_on_old_device_then_rechecked(env: Env) -> None:
    env.up.activity_status = 404
    assert info(env)["history"]["activity"] is False
    assert info(env)["history"]["activity"] is False
    assert env.up.paths().count("/api/audio/activity") == 1
    env.up.activity_status = 200
    clock = [NOW + 10_000]
    env.svc._clock = lambda: clock[0]  # past the "no" memory
    assert info(env)["history"]["activity"] is True


def test_history_info_activity_false_when_history_refused_or_down(
    env: Env, env_off: Env
) -> None:
    assert info(env_off)["history"]["activity"] is False
    assert info(env, PUBLIC)["history"]["activity"] is False
    assert "/api/audio/activity" not in env.up.paths() + env_off.up.paths()
    env.up.fail = True
    h = info(env)["history"]
    assert h["activity"] is False and h["reason"] == "unavailable"


def test_activity_probe_failure_is_not_remembered(env: Env) -> None:
    env.up.activity_status = 500
    assert info(env)["history"]["activity"] is False
    env.up.activity_status = 200
    assert info(env)["history"]["activity"] is True
