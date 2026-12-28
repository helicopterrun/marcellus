"""Media relay for external event sources.

One `httpx.AsyncClient` per source (separate from Frigate's pool) serves two
jobs: the service polls through `client()`, and `relay()` streams a stored
sighting's media (poster / still / clip) to the client without ever buffering
a whole clip. Upstream paths come from the stored sighting, never from client
input, and the upstream URL/host never appears in a response.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

import httpx
from starlette.responses import JSONResponse, Response

from marcellus.external.types import ExternalEventSource
from marcellus.routes.proxy import _IDLE_CHUNK_TIMEOUT_S, _BoundedStreamingResponse

logger = logging.getLogger(__name__)

_REQ_FORWARD = ("range", "if-none-match", "if-modified-since")
_RESP_PASS = (
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
    "etag",
    "last-modified",
    "cache-control",
)
_PASSTHROUGH_STATUS = frozenset({200, 206, 304, 416})
#: A microphone-history cut is rendered by the device on request; it can take
#: far longer than a file read, so this one request gets a longer timeout.
AUDIO_CUT_TIMEOUT_S = 60.0
_CUT_RESP_PASS = (
    "content-type",
    "content-length",
    "etag",
    "last-modified",
    "x-audio-start",
    "x-audio-missing-s",
)


class SourceHttp:
    """Owns one AsyncClient per external source."""

    def __init__(
        self,
        sources: Sequence[ExternalEventSource],
        *,
        timeout_s: float | Mapping[str, float] = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._clients: dict[str, httpx.AsyncClient] = {}
        #: One microphone-history cut at a time per source.
        self._cut_locks: dict[str, asyncio.Lock] = {}
        for source in sources:
            self._cut_locks[source.id] = asyncio.Lock()
            timeout = (
                timeout_s if isinstance(timeout_s, (int, float)) else timeout_s.get(source.id, 10.0)
            )
            self._clients[source.id] = httpx.AsyncClient(
                base_url=source.base_url,
                limits=httpx.Limits(
                    max_connections=source.max_connections,
                    max_keepalive_connections=source.max_connections,
                ),
                timeout=timeout,
                transport=transport,
            )

    def client(self, source_id: str) -> httpx.AsyncClient:
        return self._clients[source_id]

    async def relay_cut(self, source_id: str, upstream_path: str) -> Response:
        """Relay one freshly rendered microphone-history cut. Range and
        conditional headers are never forwarded (each cut is a new render),
        the device's `X-Audio-*` headers are passed through, and only one cut
        per source is in flight until its response headers arrive, so a run
        of cuts cannot starve polling."""
        return await self.relay(
            source_id,
            upstream_path,
            {},
            lock=self._cut_locks[source_id],
            timeout_s=AUDIO_CUT_TIMEOUT_S,
            resp_pass=_CUT_RESP_PASS,
        )

    async def relay(
        self,
        source_id: str,
        upstream_path: str,
        request_headers: Mapping[str, str],
        *,
        lock: asyncio.Lock | None = None,
        timeout_s: float | None = None,
        resp_pass: Sequence[str] = _RESP_PASS,
    ) -> Response:
        if not upstream_path.startswith("/") or upstream_path.startswith("//"):
            raise ValueError("upstream_path must be a relative path starting with '/'")
        client = self._clients[source_id]
        lowered = {k.lower(): v for k, v in request_headers.items()}
        fwd = {k: lowered[k] for k in _REQ_FORWARD if k in lowered}
        fwd["accept-encoding"] = "identity"

        try:
            extra: dict[str, Any] = {} if timeout_s is None else {"timeout": timeout_s}
            request = client.build_request("GET", upstream_path, headers=fwd, **extra)
            if lock is None:
                resp = await client.send(request, stream=True)
            else:
                # Held only until the response headers arrive; released on
                # error and on cancellation too (`async with`).
                async with lock:
                    resp = await client.send(request, stream=True)
        except httpx.HTTPError:
            logger.warning("external media: source %s unavailable", source_id)
            return JSONResponse({"error": "upstream_unavailable"}, status_code=502)

        status = resp.status_code
        if status not in _PASSTHROUGH_STATUS:
            await resp.aclose()
            if status == 404:
                return JSONResponse({"error": "media_gone"}, status_code=404)
            if status >= 400:
                return JSONResponse({"error": "upstream_error", "status": status}, status_code=502)
            return JSONResponse({"error": "upstream_error", "status": status}, status_code=502)

        headers = {k: resp.headers[k] for k in resp_pass if k in resp.headers}

        # Already-read responses (non-streaming transports) are buffered and
        # decoded; same handling as the Frigate proxy.
        buffered = getattr(resp, "is_stream_consumed", False)
        if buffered:
            headers.pop("content-length", None)

        async def body() -> AsyncIterator[bytes]:
            try:
                if buffered:
                    yield resp.content
                    return
                chunks = resp.aiter_raw()
                while True:
                    try:
                        chunk = await asyncio.wait_for(
                            chunks.__anext__(), timeout=_IDLE_CHUNK_TIMEOUT_S
                        )
                    except StopAsyncIteration:
                        break
                    except (asyncio.TimeoutError, httpx.HTTPError):
                        break
                    yield chunk
            finally:
                try:
                    await resp.aclose()
                except Exception:
                    logger.debug("external media: aclose raised", exc_info=True)

        return _BoundedStreamingResponse(
            body(),
            status_code=status,
            headers=headers,
            media_type=resp.headers.get("content-type"),
            log_path=f"external/{source_id}",
        )

    async def aclose(self) -> None:
        for client in self._clients.values():
            await client.aclose()
