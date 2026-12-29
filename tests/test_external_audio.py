"""Sound as a media kind: adapter parsing, journal round trip, the history
protocol, and the cut relay's lock."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from marcellus import db
from marcellus.config import BernardoSourceConfig
from marcellus.external import store
from marcellus.external.bernardo import BernardoSource
from marcellus.external.media import SourceHttp
from marcellus.external.types import (
    AudioHistorySource,
    ExternalEventSource,
    MediaRef,
    Sighting,
    SightingStream,
    media_upstream_path,
    sighting_from_json,
    sighting_to_json,
)

FIX = Path(__file__).parent / "fixtures" / "external" / "bernardo"
ROWS: list[dict[str, Any]] = json.loads((FIX / "api_events_list.json").read_text())
NOW = 1792123600.0

RAW = "/media/_events/cam/evt_20261015_210520.mic.flac"
RAW2 = "/media/_events/cam2/evt_20261015_210520.mic.flac"


def make(**kw: Any) -> BernardoSource:
    cfg = BernardoSourceConfig(id="cam1", base_url="http://pi:8000", **kw)
    return BernardoSource(cfg, clock=lambda: NOW)


def row_with(audio: dict[str, Any] | None, *, dropped: bool = False, which: str = "cam") -> Any:
    """The animal fixture row with `audio` on one stream."""
    row = copy.deepcopy(ROWS[0])
    data = json.loads(row["data"]) if isinstance(row["data"], str) else row["data"]
    for name, st in data["streams"].items():
        st.pop("audio", None)
        if audio is not None and name == which:
            st["audio"] = audio
    data.pop("audio_dropped", None)
    if dropped:
        data["audio_dropped"] = True
    row["data"] = data
    return row


def both_audio() -> Any:
    row = row_with({"raw": RAW}, which="cam")
    row["data"]["streams"]["cam2"]["audio"] = {"raw": RAW2}
    return row


# ---------------------------------------------------------------- adapter


def test_audio_raw_present() -> None:
    s = make().parse_row(row_with({"raw": RAW, "gain_db": 24.0}))
    cam = s.stream("cam")
    assert cam is not None and cam.audio == RAW and cam.audio_offset_s == 5.0
    cam2 = s.stream("cam2")
    assert cam2 is not None and cam2.audio is None and cam2.audio_offset_s == 0.0
    assert s.audio_stream == "cam"


def test_audio_absent_and_malformed() -> None:
    src = make()
    for audio in (None, {}, {"raw": None}, {"raw": 7}, {"raw": ""}, {"raw": "no/slash"},
                  {"raw": "//host/x"}, {"gain_db": 3}):
        s = src.parse_row(row_with(audio))
        assert all(st.audio is None and st.audio_offset_s == 0.0 for st in s.streams), audio
        assert s.audio_stream is None
    # A non-object audio block must not break the row either.
    row = row_with(None)
    row["data"]["streams"]["cam"]["audio"] = "garbage"
    row["data"]["streams"]["cam2"]["audio"] = ["x"]
    s = src.parse_row(row)
    assert s.audio_stream is None and s.stream("cam") is not None


def test_audio_dropped_clears_audio_and_has_audio() -> None:
    s = make().parse_row(row_with({"raw": RAW}, dropped=True))
    assert all(st.audio is None and not st.has_audio for st in s.streams)
    assert s.audio_stream is None


def test_audio_stream_choice() -> None:
    src = make()
    assert src.parse_row(both_audio()).audio_stream == "cam2"  # same mic, longer file
    assert src.parse_row(row_with({"raw": RAW}, which="cam")).audio_stream == "cam"
    assert src.parse_row(row_with({"raw": RAW2}, which="cam2")).audio_stream == "cam2"


def test_media_upstream_path_audio() -> None:
    s = make().parse_row(both_audio())
    assert media_upstream_path(s, MediaRef("audio", "cam")) == RAW
    assert media_upstream_path(s, MediaRef("audio", "cam2")) == RAW2
    assert media_upstream_path(s, MediaRef("audio", "nope")) is None
    assert media_upstream_path(s, MediaRef("audio")) is None
    plain = make().parse_row(row_with(None))
    assert media_upstream_path(plain, MediaRef("audio", "cam")) is None


def test_journal_round_trip_and_old_rows() -> None:
    s = make().parse_row(both_audio())
    back = sighting_from_json(json.loads(json.dumps(sighting_to_json(s))))
    assert back.audio_stream == "cam2"
    assert [(st.audio, st.audio_offset_s) for st in back.streams] == [(RAW, 5.0), (RAW2, 5.0)]
    old = sighting_to_json(s)
    old.pop("audio_stream")
    for st in old["streams"]:
        st.pop("audio")
        st.pop("audio_offset_s")
    loaded = sighting_from_json(old)
    assert loaded.audio_stream is None
    assert all(st.audio is None and st.audio_offset_s == 0.0 for st in loaded.streams)


def test_poll_gaining_audio_dropped_clears_stored_path(tmp_path: Path) -> None:
    src = make()
    conn = db.open_sidecar(str(tmp_path / "s.db"))
    with_audio = src.parse_row(row_with({"raw": RAW}))
    assert with_audio.final
    store.upsert_sighting(conn, with_audio, "poll", 1.0)
    got = store.get_sighting(conn, "cam1", with_audio.native_key)
    assert got is not None and got.audio_stream == "cam" and got.stream("cam").audio == RAW  # type: ignore[union-attr]
    dropped = src.parse_row(row_with({"raw": RAW}, dropped=True))
    assert store.upsert_sighting(conn, dropped, "poll", 2.0) == "updated"
    got = store.get_sighting(conn, "cam1", with_audio.native_key)
    assert got is not None and got.audio_stream is None
    assert all(st.audio is None for st in got.streams)
    conn.close()


# ------------------------------------------------------- history protocol


def client_for(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://pi:8000")


def test_protocols() -> None:
    src = make(mic_history=True)
    assert isinstance(src, AudioHistorySource) and isinstance(src, ExternalEventSource)
    assert src.mic_history is True and make().mic_history is False

    class Plain:
        id = "x"

    assert not isinstance(Plain(), AudioHistorySource)


def test_history_path() -> None:
    p = make().audio_history_path(1792123456.78, 120)
    assert p == "/api/audio/ring.flac?start=1792123456.780&seconds=120"


async def test_fetch_coverage() -> None:
    def h(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/audio/ring"
        return httpx.Response(
            200,
            json={
                "start_ts": 100.0,
                "end_ts": 900.5,
                "ranges": [
                    {"start_ts": 100, "end_ts": 400},
                    {"start_ts": 500, "end_ts": 900.5},
                    {"start_ts": 5, "end_ts": 1},  # backwards: dropped
                    {"start_ts": "x", "end_ts": 2},
                    "junk",
                ],
                "max_s": 600,
                "server_ts": 910,
            },
        )

    async with client_for(h) as c:
        cov = await make().fetch_audio_coverage(c)
    assert (cov.start, cov.end, cov.max_s) == (100.0, 900.5, 600.0)
    assert cov.ranges == ((100.0, 400.0), (500.0, 900.5))


async def test_fetch_coverage_errors_and_empty() -> None:
    async with client_for(lambda r: httpx.Response(200, json=[1])) as c:
        with pytest.raises(ValueError):
            await make().fetch_audio_coverage(c)
    async with client_for(lambda r: httpx.Response(500)) as c:
        with pytest.raises(httpx.HTTPStatusError):
            await make().fetch_audio_coverage(c)
    async with client_for(lambda r: httpx.Response(200, json={"ranges": []})) as c:
        cov = await make().fetch_audio_coverage(c)
    assert cov.start is None and cov.end is None and cov.ranges == () and cov.max_s == 0.0


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({"audio_notch": json.dumps([{"f": 27.1, "track": 4.2, "x": 1}, {"f": 162}])},
         [(27.1, 4.2), (162.0, 0.0)]),
        ({"audio_notch": [{"f": 59, "track": -2}]}, [(59.0, 2.0)]),
        (
            {"audio_notch": json.dumps([{"f": "a"}, {"f": 0}, {"f": -3}, 5, {"f": float("nan")}])},
            [],
        ),
        ({"audio_notch": "not json"}, []),
        ({"audio_notch": json.dumps({"f": 1})}, []),
        ({"audio_notch": None}, []),
        ({}, []),
    ],
)
async def test_fetch_hum(settings: Any, expected: list[tuple[float, float]]) -> None:
    async with client_for(lambda r: httpx.Response(200, json=settings)) as c:
        hum = await make().fetch_hum(c)
    assert [(h.hz, h.width_hz) for h in hum] == expected


async def test_fetch_hum_non_json_and_not_object() -> None:
    async with client_for(lambda r: httpx.Response(200, content=b"<html>")) as c:
        assert await make().fetch_hum(c) == ()
    async with client_for(lambda r: httpx.Response(200, json=[1, 2])) as c:
        assert await make().fetch_hum(c) == ()


# ------------------------------------------------------------ cut relay


class FakeSource:
    id = "bernardo"
    base_url = "http://pi.internal:8000"
    max_connections = 2


def cut_http(handler: Any) -> SourceHttp:
    return SourceHttp([FakeSource()], transport=httpx.MockTransport(handler))  # type: ignore[list-item]


async def test_cut_headers_and_no_range_forwarded() -> None:
    seen: list[httpx.Request] = []

    def h(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            content=b"fLaC",
            headers={
                "content-type": "audio/flac",
                "x-audio-start": "1792123456.0",
                "x-audio-missing-s": "0.4",
                "accept-ranges": "bytes",
                "content-range": "bytes 0-3/4",
                "set-cookie": "x=1",
                "x-secret": "no",
            },
        )

    http = cut_http(h)
    r = await http.relay_cut("bernardo", "/api/audio/ring.flac?start=1.000&seconds=5")
    assert r.status_code == 200
    assert r.headers["x-audio-start"] == "1792123456.0"
    assert r.headers["x-audio-missing-s"] == "0.4"
    for bad in ("accept-ranges", "content-range", "set-cookie", "x-secret"):
        assert bad not in r.headers
    assert "range" not in seen[0].headers and "if-none-match" not in seen[0].headers
    await http.aclose()


async def test_cut_one_at_a_time_per_source() -> None:
    active = 0
    peak = 0
    gate = asyncio.Event()

    async def h(req: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await gate.wait()
            return httpx.Response(200, content=b"x")
        finally:
            active -= 1

    http = cut_http(h)
    tasks = [asyncio.create_task(http.relay_cut("bernardo", "/c?start=1")) for _ in range(3)]
    await asyncio.sleep(0.05)
    assert peak == 1 and active == 1
    gate.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 2)
    assert peak == 1
    await http.aclose()


async def test_cut_lock_released_after_upstream_error() -> None:
    calls = 0

    def h(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("down")
        return httpx.Response(200, content=b"x")

    http = cut_http(h)
    r = await http.relay_cut("bernardo", "/c?start=1")
    assert r.status_code == 502
    assert not http._cut_locks["bernardo"].locked()
    r = await asyncio.wait_for(http.relay_cut("bernardo", "/c?start=2"), 2)
    assert r.status_code == 200
    await http.aclose()


async def test_cut_lock_released_after_cancel() -> None:
    gate = asyncio.Event()
    started = asyncio.Event()
    calls = 0

    async def h(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await gate.wait()
        return httpx.Response(200, content=b"x")

    http = cut_http(h)
    t = asyncio.create_task(http.relay_cut("bernardo", "/c?start=1"))
    await started.wait()
    assert http._cut_locks["bernardo"].locked()
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert not http._cut_locks["bernardo"].locked()
    r = await asyncio.wait_for(http.relay_cut("bernardo", "/c?start=2"), 2)
    assert r.status_code == 200
    await http.aclose()


async def test_cut_uses_long_timeout_and_404_is_media_gone() -> None:
    seen: list[Any] = []

    def h(req: httpx.Request) -> httpx.Response:
        seen.append(req.extensions.get("timeout"))
        return httpx.Response(404)

    http = cut_http(h)
    r = await http.relay_cut("bernardo", "/c?start=1")
    assert r.status_code == 404 and json.loads(bytes(r.body)) == {"error": "media_gone"}  # type: ignore[attr-defined]
    assert seen[0]["read"] == 60.0
    # The ordinary relay keeps the client's own timeout.
    seen.clear()
    await http.relay("bernardo", "/clip.mp4", {})
    assert seen[0]["read"] == 10.0
    await http.aclose()


def test_stream_defaults() -> None:
    st = SightingStream(name="cam", role="ir")
    assert st.audio is None and st.audio_offset_s == 0.0
    assert Sighting(source_id="a", native_key="k", start=1.0).audio_stream is None


async def test_fetch_coverage_reads_bit_depth_chain_and_changes() -> None:
    def h(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "start_ts": 100.0,
                "end_ts": 200.0,
                "ranges": [],
                "max_s": 600,
                "bit_depth": 24,
                "chain": [
                    {"start_ts": 100, "end_ts": 150, "chain": "legacy", "codec": "aac"},
                    {"start_ts": 150, "end_ts": 200, "chain": "raw", "limiter": False,
                     "gain_db": 11.5},
                ],
                "changes": [{"ts": 150, "from": "legacy", "to": "raw", "level_offset_db": -9.0}],
            },
        )

    async with client_for(h) as c:
        cov = await make().fetch_audio_coverage(c)
    assert cov.bit_depth == 24
    assert [e.chain for e in cov.chain] == ["legacy", "raw"]
    assert cov.chain[0].codec == "aac" and cov.chain[0].gain_db is None
    assert cov.chain[1].limiter is False and cov.chain[1].gain_db == 11.5
    assert (cov.changes[0].from_, cov.changes[0].to) == ("legacy", "raw")
    assert cov.changes[0].level_offset_db == -9.0


async def test_fetch_quality_and_hourly_404_is_none() -> None:
    async with client_for(lambda r: httpx.Response(404)) as c:
        assert await make().fetch_audio_quality(c, 1.0, 2.0, 5.0) is None
        assert await make().fetch_audio_quality_hourly(c, 7, 5.0) is None
    async with client_for(lambda r: httpx.Response(500)) as c:
        with pytest.raises(httpx.HTTPStatusError):
            await make().fetch_audio_quality(c, 1.0, 2.0, 5.0)
        with pytest.raises(httpx.HTTPStatusError):
            await make().fetch_audio_quality_hourly(c, 7, 5.0)


def test_quality_protocol() -> None:
    from marcellus.external.types import AudioQualitySource

    assert isinstance(make(), AudioQualitySource)
