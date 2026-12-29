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
    AudioQualityHourlyResponse,
    AudioQualityResponse,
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
        self.ring_extra: dict[str, Any] = {}
        self.quality_status = 200
        self.quality_body: Any = None
        self.hourly_status = 200
        self.hourly_body: Any = None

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
                    **self.ring_extra,
                },
            )
        if path == "/api/audio/quality":
            if self.quality_status != 200:
                return httpx.Response(self.quality_status)
            return httpx.Response(200, json=self.quality_body or quality_body())
        if path == "/api/audio/quality/hourly":
            if self.hourly_status != 200:
                return httpx.Response(self.hourly_status)
            return httpx.Response(200, json=self.hourly_body or hourly_body())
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


CHAIN = [
    {
        "start_ts": NOW - 3600,
        "end_ts": NOW - 1800,
        "chain": "legacy",
        "codec": "flac",
        "bit_depth": 16,
        "highpass_hz": 80.0,
        "digital_gain_db": 12.0,
        "limiter": True,
        "gain_db": 20.0,
    },
    {
        "start_ts": NOW - 1800,
        "end_ts": NOW,
        "chain": "raw",
        "codec": "flac",
        "bit_depth": 24,
        "highpass_hz": None,
        "digital_gain_db": 0.0,
        "limiter": False,
        "gain_db": 11.0,
    },
]
CHANGES = [{"ts": NOW - 1800, "from": "legacy", "to": "raw", "level_offset_db": -9.0}]


def quality_body() -> dict[str, Any]:
    return {
        "segments": [
            {
                "start_ts": NOW - 600,
                "seconds": 300.0,
                "samples": 14_400_000,
                "bit_depth": 24,
                "clipped": 0,
                "peak_dbfs": -12.5,
                "lost_s": 0.0,
                "overruns": 0,
                "gain_db": 11.0,
                "clock_offset_ms": 3.5,
                "clock_synced": True,
            },
            {
                "start_ts": NOW - 300,
                "seconds": 300.0,
                "samples": 14_400_000,
                "bit_depth": 16,
                "clipped": None,
                "peak_dbfs": -3.0,
                "lost_s": 0.25,
                "overruns": 1,
                "gain_db": 20.0,
                "clock_offset_ms": None,
                "clock_synced": None,
            },
        ],
        "clock_ppm": 1.5,
        "totals": {"clipped": 0, "lost_s": 0.25, "overruns": 1},
        "server_ts": NOW + 5,
    }


def hourly_body() -> dict[str, Any]:
    return {
        "hours": [
            {
                "hour_ts": NOW - 7200,
                "segments": 12,
                "clipped": 0,
                "clipped_segments": 0,
                "peak_dbfs": -10.0,
                "lost_s": 0.0,
                "overruns": 0,
                "gain_db": 11.0,
                "clock_ppm": 1.5,
            }
        ]
    }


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
        "quality": False,
        "bit_depth": None,
        "chain": [],
        "changes": [],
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
    assert d == {**activity_body(env.up.requests[0]), "chain": [], "changes": []}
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


# ------------------------------------------------- chain and change-over


def test_audio_history_carries_bit_depth_chain_and_changes(env: Env) -> None:
    env.up.ring_extra = {"bit_depth": 24, "chain": CHAIN, "changes": CHANGES}
    h = info(env)["history"]
    assert h["bit_depth"] == 24
    assert h["chain"][0] == {
        "start": NOW - 3600,
        "end": NOW - 1800,
        "chain": "legacy",
        "codec": "flac",
        "bit_depth": 16,
        "highpass_hz": 80.0,
        "digital_gain_db": 12.0,
        "limiter": True,
        "gain_db": 20.0,
    }
    assert h["chain"][1]["highpass_hz"] is None and h["chain"][1]["limiter"] is False
    assert h["changes"] == [
        {"ts": NOW - 1800, "from": "legacy", "to": "raw", "level_offset_db": -9.0}
    ]
    assert "from_" not in h["changes"][0]


def test_audio_history_without_new_fields_is_empty_not_absent(env: Env) -> None:
    h = info(env)["history"]
    assert h["bit_depth"] is None and h["chain"] == [] and h["changes"] == []


def test_audio_history_drops_malformed_chain_and_changes(env: Env) -> None:
    env.up.ring_extra = {
        "bit_depth": "24",
        "chain": [
            CHAIN[0],
            "junk",
            {"start_ts": 5, "end_ts": 1, "chain": "raw"},  # backwards
            {"start_ts": 1, "end_ts": 2},  # no chain
            {"start_ts": 1, "end_ts": 2, "chain": "raw", "codec": 3, "limiter": "yes",
             "gain_db": "x", "bit_depth": 24.5},
        ],
        "changes": [CHANGES[0], {"ts": 1, "from": "a"}, 7, {"ts": 1, "from": "a", "to": "b"}],
    }
    h = info(env)["history"]
    assert h["bit_depth"] is None
    assert len(h["chain"]) == 2
    tolerant = h["chain"][1]
    assert tolerant["codec"] is None and tolerant["limiter"] is None
    assert tolerant["gain_db"] is None and tolerant["bit_depth"] is None
    assert h["changes"][1] == {"ts": 1, "from": "a", "to": "b", "level_offset_db": None}
    assert len(h["changes"]) == 2
    env.up.ring_extra = {"chain": {"not": "a list"}, "changes": "x"}
    h = info(env)["history"]
    assert h["chain"] == [] and h["changes"] == []


def test_audio_history_unavailable_has_empty_chain(env: Env) -> None:
    env.up.fail = True
    h = info(env)["history"]
    assert h["bit_depth"] is None and h["chain"] == [] and h["changes"] == []
    assert h["quality"] is False


def test_activity_carries_chain_and_changes_with_start_ts_naming(env: Env) -> None:
    body = activity_body()
    body["chain"] = CHAIN
    body["changes"] = CHANGES
    env.up.activity_body = body
    d = act(env).json()
    AudioActivityResponse.model_validate(d)
    assert d["chain"][0]["start_ts"] == NOW - 3600 and d["chain"][0]["end_ts"] == NOW - 1800
    assert "start" not in d["chain"][0]
    assert d["changes"] == [
        {"ts": NOW - 1800, "from": "legacy", "to": "raw", "level_offset_db": -9.0}
    ]


def test_activity_without_chain_fields_has_empty_lists(env: Env) -> None:
    d = act(env).json()
    assert d["chain"] == [] and d["changes"] == []


def test_activity_malformed_chain_is_dropped_not_a_502(env: Env) -> None:
    body = activity_body()
    body["chain"] = ["junk", {"start_ts": "x", "end_ts": 1, "chain": "raw"}]
    body["changes"] = {"ts": 1}
    env.up.activity_body = body
    r = act(env)
    assert r.status_code == 200
    assert r.json()["chain"] == [] and r.json()["changes"] == []


def test_change_model_accepts_from_and_serialises_from() -> None:
    from marcellus.models.wire import AudioChainChange

    m = AudioChainChange.model_validate({"ts": 1.0, "from": "legacy", "to": "raw"})
    assert m.from_ == "legacy"
    assert m.model_dump(mode="json", by_alias=True)["from"] == "legacy"


# ------------------------------------------------------------- quality


def qual(env: Env, addr: Any = LAN, **params: Any) -> httpx.Response:
    return env.client(addr).get("/v1/sources/cam1/audio/quality", params=params)


def hourly(env: Env, addr: Any = LAN, **params: Any) -> httpx.Response:
    return env.client(addr).get("/v1/sources/cam1/audio/quality/hourly", params=params)


def test_quality_passes_records_through_typed(env: Env) -> None:
    r = qual(env, start=NOW - 900, end=NOW)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    AudioQualityResponse.model_validate(r.json())
    assert r.json() == quality_body()
    q = env.up.requests[0].url
    assert q.path == "/api/audio/quality"
    assert q.params["start"] == f"{NOW - 900:.3f}" and q.params["end"] == f"{NOW:.3f}"


def test_quality_defaults_to_the_last_hour(env: Env) -> None:
    assert qual(env).status_code == 200
    q = env.up.requests[0].url
    assert q.params["start"] == f"{NOW - 3600:.3f}" and q.params["end"] == f"{NOW:.3f}"
    env.up.requests.clear()
    assert qual(env, start=NOW - 7200).status_code == 200
    q = env.up.requests[0].url
    assert q.params["end"] == f"{NOW - 7200 + 3600:.3f}"
    env.up.requests.clear()
    assert qual(env, end=NOW).status_code == 200
    assert env.up.requests[0].url.params["start"] == f"{NOW - 3600:.3f}"


def test_quality_six_hours_is_the_limit(env: Env) -> None:
    assert qual(env, start=NOW - 6 * 3600, end=NOW).status_code == 200
    r = qual(env, start=NOW - 6 * 3600 - 1, end=NOW)
    assert r.status_code == 422 and r.json()["detail"]["error"] == "range_too_long"


@pytest.mark.parametrize(
    "params,code",
    [
        ({"start": -1}, "bad_start"),
        ({"start": "nan"}, "bad_start"),
        ({"end": "inf"}, "bad_end"),
        ({"end": 0}, "bad_end"),
        ({"start": 200, "end": 100}, "bad_range"),
        ({"start": 100, "end": 100}, "bad_range"),
    ],
)
def test_quality_bad_parameters_never_reach_the_device(
    env: Env, params: dict[str, Any], code: str
) -> None:
    r = qual(env, **params)
    assert r.status_code == 422 and r.json()["detail"]["error"] == code
    assert env.up.requests == []
    assert qual(env, start="x").status_code == 422


def test_quality_tolerates_missing_and_malformed_fields(env: Env) -> None:
    env.up.quality_body = {
        "segments": [
            {"start_ts": NOW - 60},
            {"start_ts": "x", "seconds": 5},
            "junk",
            {"start_ts": NOW, "seconds": "s", "clipped": 1.5,
             "samples": 10, "clock_synced": "yes", "overruns": 2},
        ],
        "clock_ppm": "x",
        "totals": {"a": 1, "b": "x", "c": None, "d": True, "e": 2.5},
    }
    r = qual(env)
    assert r.status_code == 200
    d = AudioQualityResponse.model_validate(r.json())
    assert [g.start_ts for g in d.segments] == [NOW - 60, NOW]
    assert d.segments[0].clipped is None and d.segments[0].seconds is None
    last = d.segments[1]
    assert last.seconds is None and last.clipped is None and last.clock_synced is None
    assert (last.samples, last.overruns) == (10, 2)
    assert d.clock_ppm is None and d.server_ts is None
    assert d.totals == {"a": 1.0, "e": 2.5}
    env.up.quality_body = {"segments": "x", "totals": [1]}
    r = qual(env)
    assert r.status_code == 200 and r.json()["segments"] == [] and r.json()["totals"] == {}


def test_quality_access_rules_match_the_history_cut(env: Env, env_off: Env) -> None:
    r = qual(env_off)
    assert r.status_code == 403 and r.json()["detail"]["error"] == "mic_history_off"
    for addr in (PUBLIC, None, ("testclient", 50000)):
        r = qual(env, addr)
        assert r.status_code == 403 and r.json()["detail"]["error"] == "mic_history_lan_only"
    r = hourly(env_off)
    assert r.status_code == 403 and r.json()["detail"]["error"] == "mic_history_off"
    assert hourly(env, PUBLIC).status_code == 403
    assert env.up.requests == [] and env_off.up.requests == []


def test_quality_unknown_source_unsupported_and_disabled(env: Env) -> None:
    for path in ("quality", "quality/hourly"):
        r = env.client().get(f"/v1/sources/nope/audio/{path}")
        assert r.status_code == 404 and r.json()["detail"]["error"] == "unknown_source"
        app = FastAPI()
        app.include_router(sources.v1_router)
        r = TestClient(app).get(f"/v1/sources/cam1/audio/{path}")
        assert r.status_code == 404 and r.json()["detail"]["error"] == "external_sources_disabled"

    class Svc:
        db_path = env.svc.db_path

        def source_name(self, source_id: str) -> str | None:
            return "Bare" if source_id == "bare" else None

    env.app.state.external_sources = Svc()
    for path in ("quality", "quality/hourly"):
        r = env.client().get(f"/v1/sources/bare/audio/{path}")
        assert r.status_code == 404 and r.json()["detail"]["error"] == "no_audio_history"


def test_quality_old_device_is_not_offered_not_a_502(env: Env) -> None:
    env.up.quality_status = 404
    r = qual(env)
    assert r.status_code == 404 and r.json()["detail"]["error"] == "no_audio_quality"
    env.up.hourly_status = 404
    r = hourly(env)
    assert r.status_code == 404 and r.json()["detail"]["error"] == "no_audio_quality"


def test_quality_device_down_or_broken_is_502_without_the_host(env: Env) -> None:
    env.up.fail = True
    for call in (qual, hourly):
        r = call(env)
        assert r.status_code == 502 and r.json() == {"error": "upstream_unavailable"}
        assert HOST not in r.text and r.headers["cache-control"] == "no-store"
    env.up.fail = False
    env.up.quality_status = env.up.hourly_status = 500
    assert qual(env).status_code == 502 and hourly(env).status_code == 502
    env.up.quality_status = env.up.hourly_status = 200
    env.up.quality_body = ["not", "an", "object"]
    env.up.hourly_body = ["not", "an", "object"]
    assert qual(env).status_code == 502 and hourly(env).status_code == 502


def test_quality_hourly_passes_through_typed(env: Env) -> None:
    r = hourly(env, days=3)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    AudioQualityHourlyResponse.model_validate(r.json())
    assert r.json() == hourly_body()
    q = env.up.requests[0].url
    assert q.path == "/api/audio/quality/hourly" and q.params["days"] == "3"


def test_quality_hourly_default_is_seven_days(env: Env) -> None:
    assert hourly(env).status_code == 200
    assert env.up.requests[0].url.params["days"] == "7"


@pytest.mark.parametrize("days", [0, -1, 31, "x", "1.5"])
def test_quality_hourly_bad_days(env: Env, days: Any) -> None:
    r = hourly(env, days=days)
    assert r.status_code == 422
    assert env.up.requests == []
    if days in (0, -1, 31):
        assert r.json()["detail"]["error"] == "bad_days"


@pytest.mark.parametrize("days", [1, 30])
def test_quality_hourly_day_edges(env: Env, days: int) -> None:
    assert hourly(env, days=days).status_code == 200


def test_quality_hourly_tolerates_malformed_hours(env: Env) -> None:
    env.up.hourly_body = {
        "hours": [
            {"hour_ts": NOW},
            {"segments": 3},
            "junk",
            {"hour_ts": NOW + 3600, "clipped": "x"},
        ]
    }
    d = AudioQualityHourlyResponse.model_validate(hourly(env).json())
    assert [h.hour_ts for h in d.hours] == [NOW, NOW + 3600]
    assert d.hours[1].clipped is None
    env.up.hourly_body = {"hours": "x"}
    assert hourly(env).json() == {"hours": []}


def test_history_info_quality_flag_probes_once_and_remembers(env: Env) -> None:
    assert info(env)["history"]["quality"] is True
    assert info(env)["history"]["quality"] is True
    assert env.up.paths().count("/api/audio/quality/hourly") == 1
    assert env.up.requests[-1].url.path != "/api/audio/quality"  # the probe is the hourly one


def test_history_info_quality_false_on_old_device_then_rechecked(env: Env) -> None:
    env.up.hourly_status = 404
    assert info(env)["history"]["quality"] is False
    assert info(env)["history"]["quality"] is False
    assert env.up.paths().count("/api/audio/quality/hourly") == 1
    env.up.hourly_status = 200
    clock = [NOW + 10_000]
    env.svc._clock = lambda: clock[0]
    assert info(env)["history"]["quality"] is True


def test_history_info_quality_false_when_history_refused_or_down(env: Env, env_off: Env) -> None:
    assert info(env_off)["history"]["quality"] is False
    assert info(env, PUBLIC)["history"]["quality"] is False
    assert "/api/audio/quality/hourly" not in env.up.paths() + env_off.up.paths()


def test_quality_probe_failure_is_not_remembered(env: Env) -> None:
    env.up.hourly_status = 500
    assert info(env)["history"]["quality"] is False
    env.up.hourly_status = 200
    assert info(env)["history"]["quality"] is True
