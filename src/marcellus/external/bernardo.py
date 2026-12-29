"""Bernardo wildlife camera adapter (github.com/helicopterrun/wildlife-cam).

Pure translation between Bernardo's wire shapes (HTTP rows, MQTT payloads)
and the generic types in `types.py`. No state, no tasks, no DB.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

import httpx

from marcellus.config import BernardoSourceConfig
from marcellus.external.types import (
    ActivityBand,
    AlertSignal,
    AudioActivity,
    AudioCoverage,
    AudioQuality,
    AudioQualityHourly,
    Availability,
    ChainChange,
    ChainEntry,
    HumLine,
    QualityHour,
    QualitySegment,
    Sighting,
    SightingBox,
    SightingHint,
    SightingStream,
    Signal,
    StateReport,
    StreamRole,
    Subject,
)

logger = logging.getLogger(__name__)

_LABELS: dict[str, Subject] = {
    "animal": "animal",
    "person": "person",
    "vehicle": "vehicle",
    "empty": "none",
}
_CLASSIFIED = frozenset(_LABELS)
_ROLES: dict[str, StreamRole] = {"cam": "ir", "cam2": "color"}
_URL_KEYS = ("poster_url", "clip_url", "page_url")
#: The raw recording starts this long before the clip (its API docs: 4.98-5.00 s).
_AUDIO_LEAD_S = 5.0
#: Both cameras share one mic and cam2's file is the longer one.
_AUDIO_PREFERRED = "cam2"
_MAX_HUM_LINES = 32


def _subject(label: Any) -> Subject:
    return _LABELS.get(label, "unknown") if isinstance(label, str) else "unknown"


def _decode_data(data: Any) -> dict[str, Any]:
    if data is None:
        return {}
    if isinstance(data, (str, bytes)):
        data = json.loads(data)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise TypeError("event data is not an object")
    return data


def _parse_boxes(classification: Mapping[str, Any]) -> tuple[SightingBox, ...]:
    out: list[SightingBox] = []
    for b in classification.get("boxes") or ():
        try:
            box = b["box"]
            still = b.get("still")
            out.append(
                SightingBox(
                    label=str(b["label"]),
                    conf=float(b["conf"]),
                    box=(float(box[0]), float(box[1]), float(box[2]), float(box[3])),
                    still=str(still) if still else None,
                )
            )
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            continue
    return tuple(out)


def _key_time(key: str) -> float:
    return datetime.strptime(key, "%Y%m%d_%H%M%S").timestamp()


def _raw_audio(st: Mapping[str, Any]) -> str | None:
    """`audio.raw` when it is a path; the block may be absent or malformed."""
    audio = st.get("audio")
    if not isinstance(audio, dict):
        return None
    raw = audio.get("raw")
    if isinstance(raw, str) and raw.startswith("/") and not raw.startswith("//"):
        return raw
    return None


def _finite(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _int(v: Any) -> int | None:
    f = _finite(v)
    return int(f) if f is not None and f == int(f) else None


def _str(v: Any) -> str | None:
    return v if isinstance(v, str) else None


def _bool(v: Any) -> bool | None:
    return v if isinstance(v, bool) else None


def _parse_chain(raw: Any) -> tuple[ChainEntry, ...]:
    """The processing chain per time range; malformed entries are dropped."""
    out: list[ChainEntry] = []
    for r in raw if isinstance(raw, list) else ():
        if not isinstance(r, dict):
            continue
        a, b, kind = _finite(r.get("start_ts")), _finite(r.get("end_ts")), _str(r.get("chain"))
        if a is None or b is None or b < a or kind is None:
            continue
        out.append(
            ChainEntry(
                start_ts=a,
                end_ts=b,
                chain=kind,
                codec=_str(r.get("codec")),
                bit_depth=_int(r.get("bit_depth")),
                highpass_hz=_finite(r.get("highpass_hz")),
                digital_gain_db=_finite(r.get("digital_gain_db")),
                limiter=_bool(r.get("limiter")),
                gain_db=_finite(r.get("gain_db")),
            )
        )
    return tuple(out)


def _parse_changes(raw: Any) -> tuple[ChainChange, ...]:
    out: list[ChainChange] = []
    for r in raw if isinstance(raw, list) else ():
        if not isinstance(r, dict):
            continue
        ts, a, b = _finite(r.get("ts")), _str(r.get("from")), _str(r.get("to"))
        if ts is None or a is None or b is None:
            continue
        out.append(ChainChange(ts, a, b, _finite(r.get("level_offset_db"))))
    return tuple(out)


def _parse_quality(body: Any) -> AudioQuality:
    if not isinstance(body, dict):
        raise ValueError("/api/audio/quality did not return an object")
    segs: list[QualitySegment] = []
    for r in body.get("segments") or ():
        start = _finite(r.get("start_ts")) if isinstance(r, dict) else None
        if start is None:
            continue
        segs.append(
            QualitySegment(
                start_ts=start,
                seconds=_finite(r.get("seconds")),
                samples=_int(r.get("samples")),
                bit_depth=_int(r.get("bit_depth")),
                clipped=_int(r.get("clipped")),
                peak_dbfs=_finite(r.get("peak_dbfs")),
                lost_s=_finite(r.get("lost_s")),
                overruns=_int(r.get("overruns")),
                gain_db=_finite(r.get("gain_db")),
                clock_offset_ms=_finite(r.get("clock_offset_ms")),
                clock_synced=_bool(r.get("clock_synced")),
            )
        )
    totals_raw = body.get("totals")
    totals: dict[str, float] = {}
    for k, v in (totals_raw.items() if isinstance(totals_raw, dict) else ()):
        f = _finite(v)
        if isinstance(k, str) and f is not None:
            totals[k] = f
    return AudioQuality(
        segments=tuple(segs),
        clock_ppm=_finite(body.get("clock_ppm")),
        totals=totals,
        server_ts=_finite(body.get("server_ts")),
    )


def _parse_quality_hourly(body: Any) -> AudioQualityHourly:
    if not isinstance(body, dict):
        raise ValueError("/api/audio/quality/hourly did not return an object")
    hours: list[QualityHour] = []
    for r in body.get("hours") or ():
        ts = _finite(r.get("hour_ts")) if isinstance(r, dict) else None
        if ts is None:
            continue
        hours.append(
            QualityHour(
                hour_ts=ts,
                segments=_int(r.get("segments")),
                clipped=_int(r.get("clipped")),
                clipped_segments=_int(r.get("clipped_segments")),
                peak_dbfs=_finite(r.get("peak_dbfs")),
                lost_s=_finite(r.get("lost_s")),
                overruns=_int(r.get("overruns")),
                gain_db=_finite(r.get("gain_db")),
                clock_ppm=_finite(r.get("clock_ppm")),
            )
        )
    return AudioQualityHourly(hours=tuple(hours))


def _best_audio_stream(streams: Sequence[SightingStream]) -> str | None:
    with_audio = [st for st in streams if st.audio]
    for st in with_audio:
        if st.name == _AUDIO_PREFERRED:
            return st.name
    return with_audio[0].name if with_audio else None


def _levels(
    body: Any, bands: Sequence[ActivityBand], n: int
) -> dict[str, tuple[float | None, ...]]:
    """`{band: [dB | null, ...]}`, every band present, all arrays one length."""
    if not isinstance(body, dict):
        raise ValueError("activity levels are not an object")
    out: dict[str, tuple[float | None, ...]] = {}
    for b in bands:
        arr = body.get(b.name)
        if not isinstance(arr, list) or len(arr) != n:
            raise ValueError(f"activity band {b.name!r} is not an array of the same length")
        out[b.name] = tuple(_finite(v) for v in arr)
    return out


def _parse_activity(body: Any) -> AudioActivity:
    if not isinstance(body, dict):
        raise ValueError("/api/audio/activity did not return an object")
    start, step = _finite(body.get("start_ts")), _finite(body.get("step_s"))
    if start is None or step is None or step <= 0 or step != int(step):
        raise ValueError("/api/audio/activity has no usable start_ts / step_s")
    bands: list[ActivityBand] = []
    for b in body.get("bands") or ():
        lo, hi = (
            (_finite(b.get(k)) for k in ("lo_hz", "hi_hz")) if isinstance(b, dict) else (None, None)
        )
        if lo is None or hi is None or not isinstance(b.get("name"), str):
            raise ValueError("/api/audio/activity has a malformed band")
        bands.append(ActivityBand(b["name"], lo, hi))
    if not bands:
        raise ValueError("/api/audio/activity lists no bands")
    first = (
        body.get("level", {}).get(bands[0].name) if isinstance(body.get("level"), dict) else None
    )
    n = len(first) if isinstance(first, list) else 0
    level = _levels(body.get("level"), bands, n)
    peak = _levels(body.get("peak"), bands, n)
    pending = _finite(body.get("pending"))
    return AudioActivity(
        start_ts=start,
        step_s=int(step),
        bands=tuple(bands),
        level=level,
        peak=peak,
        pending=max(0, int(pending)) if pending is not None else 0,
        server_ts=_finite(body.get("server_ts")),
        chain=_parse_chain(body.get("chain")),
        changes=_parse_changes(body.get("changes")),
    )


class BernardoSource:
    kind = "bernardo"
    #: Sent once, always `active: true`, never cleared (its docs/MQTT.md).
    one_shot_alerts = frozenset({"degraded_event", "watchdog_restart"})

    def __init__(
        self, cfg: BernardoSourceConfig, *, clock: Callable[[], float] = time.time
    ) -> None:
        self.id = cfg.id
        self.name = cfg.name
        self.base_url = cfg.base_url.rstrip("/")
        self.max_connections = cfg.max_connections
        self.subjects: tuple[Subject, ...] = (
            "animal",
            "person",
            "vehicle",
            "none",
            "unknown",
        )
        self.media: tuple[str, ...] = ("poster", "stills", "clip", "audio")
        self.mqtt_base_topic = cfg.mqtt_base_topic
        self.settle_after_s = cfg.settle_after_s
        self.mic_history = cfg.mic_history
        self._clock = clock

    # ---- HTTP -----------------------------------------------------------

    async def fetch_recent(self, client: httpx.AsyncClient, limit: int) -> list[Sighting]:
        resp = await client.get("/api/events", params={"limit": limit})
        resp.raise_for_status()
        rows = resp.json()
        if not isinstance(rows, list):
            raise ValueError("/api/events did not return a list")
        out: list[Sighting] = []
        for row in rows:
            try:
                out.append(self.parse_row(row))
            except (ValueError, KeyError, TypeError) as exc:
                rid = row.get("id") if isinstance(row, dict) else None
                logger.warning("bernardo %s: skipping malformed row id=%s: %s", self.id, rid, exc)
        return out

    async def fetch_one(self, client: httpx.AsyncClient, native_id: str) -> Sighting | None:
        resp = await client.get(f"/api/events/{native_id}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return self.parse_row(resp.json())

    # ---- microphone history (types.AudioHistorySource) ------------------

    def audio_history_path(self, start: float, seconds: float) -> str:
        return f"/api/audio/ring.flac?start={start:.3f}&seconds={int(seconds)}"

    async def fetch_audio_coverage(self, client: httpx.AsyncClient) -> AudioCoverage:
        resp = await client.get("/api/audio/ring")
        resp.raise_for_status()
        body = resp.json()
        if not isinstance(body, dict):
            raise ValueError("/api/audio/ring did not return an object")
        ranges: list[tuple[float, float]] = []
        for r in body.get("ranges") or ():
            if not isinstance(r, dict):
                continue
            a, b = _finite(r.get("start_ts")), _finite(r.get("end_ts"))
            if a is not None and b is not None and b >= a:
                ranges.append((a, b))
        max_s = _finite(body.get("max_s"))
        return AudioCoverage(
            start=_finite(body.get("start_ts")),
            end=_finite(body.get("end_ts")),
            ranges=tuple(ranges),
            max_s=max(0.0, max_s) if max_s is not None else 0.0,
            bit_depth=_int(body.get("bit_depth")),
            chain=_parse_chain(body.get("chain")),
            changes=_parse_changes(body.get("changes")),
        )

    async def fetch_audio_activity(
        self,
        client: httpx.AsyncClient,
        start: float | None,
        end: float | None,
        step: int,
        timeout_s: float,
    ) -> AudioActivity | None:
        params: dict[str, Any] = {"step": step}
        if start is not None:
            params["start"] = f"{start:.3f}"
        if end is not None:
            params["end"] = f"{end:.3f}"
        resp = await client.get("/api/audio/activity", params=params, timeout=timeout_s)
        if resp.status_code == 404:  # a device from before the summary existed
            return None
        resp.raise_for_status()
        return _parse_activity(resp.json())

    async def fetch_audio_quality(
        self, client: httpx.AsyncClient, start: float, end: float, timeout_s: float
    ) -> AudioQuality | None:
        params = {"start": f"{start:.3f}", "end": f"{end:.3f}"}
        resp = await client.get("/api/audio/quality", params=params, timeout=timeout_s)
        if resp.status_code == 404:  # a device from before the quality records
            return None
        resp.raise_for_status()
        return _parse_quality(resp.json())

    async def fetch_audio_quality_hourly(
        self, client: httpx.AsyncClient, days: int, timeout_s: float
    ) -> AudioQualityHourly | None:
        resp = await client.get(
            "/api/audio/quality/hourly", params={"days": days}, timeout=timeout_s
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return _parse_quality_hourly(resp.json())

    async def fetch_hum(self, client: httpx.AsyncClient) -> tuple[HumLine, ...]:
        resp = await client.get("/api/settings")
        resp.raise_for_status()
        try:
            body = resp.json()
        except ValueError:
            return ()
        notch = body.get("audio_notch") if isinstance(body, dict) else None
        if isinstance(notch, (str, bytes)):
            try:
                notch = json.loads(notch)
            except ValueError:
                return ()
        if not isinstance(notch, list):
            return ()
        out: list[HumLine] = []
        for n in notch:
            if not isinstance(n, dict):
                continue
            hz = _finite(n.get("f"))
            if hz is None or hz <= 0:
                continue
            width = _finite(n.get("track"))
            out.append(HumLine(hz=hz, width_hz=abs(width) if width is not None else 0.0))
            if len(out) >= _MAX_HUM_LINES:
                break
        return tuple(out)

    async def probe(self, client: httpx.AsyncClient) -> bool:
        try:
            resp = await client.get("/api/health")
            return resp.status_code == 200 and isinstance(resp.json(), dict)
        except (httpx.HTTPError, ValueError):
            return False

    # ---- row parsing ----------------------------------------------------

    def parse_row(self, row: Mapping[str, Any]) -> Sighting:
        data = _decode_data(row.get("data"))
        classification = data.get("classification") or {}
        if not isinstance(classification, dict):
            raise TypeError("classification is not an object")
        raw_label = classification.get("label")
        subject = _subject(raw_label)

        audio_dropped = bool(data.get("audio_dropped"))
        streams: list[SightingStream] = []
        for name, st in (data.get("streams") or {}).items():
            clip = st.get("clip") or None
            audio = None if audio_dropped else _raw_audio(st)
            streams.append(
                SightingStream(
                    name=str(name),
                    role=_ROLES.get(name, "unknown"),
                    stills=tuple(str(s) for s in st.get("stills") or ()),
                    clip=clip,
                    has_audio=bool(clip) and not audio_dropped,
                    audio=audio,
                    audio_offset_s=_AUDIO_LEAD_S if audio else 0.0,
                )
            )

        start = float(row["start_time"])
        end_raw = row.get("end_time")
        has_clip = bool(row.get("has_clip"))
        classified = raw_label in _CLASSIFIED
        terminal = end_raw is not None
        settled = self._clock() - start > self.settle_after_s
        # Bernardo's row has no status; terminal <=> end_time is set, and
        # has_clip separates complete from partial/failed.
        if not terminal:
            status, final = ("failed", True) if settled else ("pending", False)
        elif classified or settled:
            status, final = ("complete" if has_clip else "failed"), True
        else:
            status, final = "pending", False

        conf = classification.get("conf")
        is_dark = data.get("is_dark")
        return Sighting(
            source_id=self.id,
            native_key=str(row["event_key"]),
            native_id=str(row["id"]),
            start=start,
            end=float(end_raw) if end_raw else None,
            trigger=str(row["type"]),
            subject=subject,
            subject_conf=float(conf) if conf is not None else None,
            labels=tuple(str(x) for x in classification.get("labels") or ()),
            model=classification.get("model"),
            status=status,  # type: ignore[arg-type]
            final=final,
            is_dark=None if is_dark is None else bool(is_dark),
            primary_stream=data.get("primary_stream"),
            poster=row.get("thumbnail") or None,
            streams=tuple(streams),
            boxes=_parse_boxes(classification),
            audio_stream=_best_audio_stream(streams),
            raw={**row, "data": data},
        )

    # ---- MQTT -----------------------------------------------------------

    def mqtt_topics(self) -> list[str]:
        b = self.mqtt_base_topic
        return [f"{b}/availability", f"{b}/state", f"{b}/event", f"{b}/alert"]

    def parse_mqtt(self, topic: str, payload: bytes) -> Signal | None:
        try:
            return self._parse_mqtt(topic, payload)
        except Exception as exc:  # never raise out of a message handler
            logger.warning("bernardo %s: bad MQTT payload on %s: %s", self.id, topic, exc)
            return None

    def _parse_mqtt(self, topic: str, payload: bytes) -> Signal | None:
        b = self.mqtt_base_topic
        if topic == f"{b}/availability":
            text = payload.decode("utf-8").strip()
            if text in ("online", "offline"):
                return Availability(source_id=self.id, online=text == "online")
            return None
        if topic not in (f"{b}/state", f"{b}/event", f"{b}/alert"):
            return None
        obj = json.loads(payload)
        if not isinstance(obj, dict):
            raise ValueError("payload is not a JSON object")
        if topic == f"{b}/state":
            return StateReport(
                source_id=self.id,
                payload=obj,
                problems=tuple(str(p) for p in obj.get("problems") or ()),
            )
        if topic == f"{b}/alert":
            return AlertSignal(
                source_id=self.id,
                code=str(obj["code"]),
                active=bool(obj["active"]),
                message=str(obj.get("message") or ""),
            )
        return self._hint(obj)

    def _hint(self, obj: dict[str, Any]) -> SightingHint:
        key = obj.get("key")
        if not key:
            return SightingHint(source_id=self.id)
        key = str(key)
        start: float | None = None
        t = obj.get("time")
        if t:
            try:
                start = datetime.fromisoformat(str(t)).timestamp()
            except ValueError:
                start = None
        if start is None:
            start = _key_time(key)
        conf = obj.get("confidence")
        sighting = Sighting(
            source_id=self.id,
            native_key=key,
            start=start,
            trigger=str(obj.get("sensor") or ""),
            subject=_subject(obj.get("event_type")),
            subject_conf=float(conf) if conf is not None else None,
            status="pending",
            final=False,
            raw={k: v for k, v in obj.items() if k not in _URL_KEYS},
        )
        return SightingHint(source_id=self.id, native_key=key, sighting=sighting)
