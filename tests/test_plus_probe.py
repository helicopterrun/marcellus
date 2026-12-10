"""`server._plus_probe_loop`: a probe that fails while Frigate is still
starting must not leave the Plus controls hidden until the next restart."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from marcellus import server
from marcellus.frigate_api import FrigateAPIError


class _FakeClient:
    """Stands in for FrigateClient; replies from a shared script of results."""

    script: list[Any] = []
    calls = 0

    def __init__(self, *_a: Any, **_k: Any) -> None:
        pass

    def __enter__(self) -> _FakeClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def plus_enabled(self) -> bool:
        type(self).calls += 1
        result = type(self).script.pop(0) if type(self).script else type(self).last
        type(self).last = result
        if isinstance(result, Exception):
            raise result
        return bool(result)

    last: Any = False


@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> type[_FakeClient]:
    _FakeClient.script = []
    _FakeClient.calls = 0
    _FakeClient.last = False
    monkeypatch.setattr(server, "FrigateClient", _FakeClient)
    return _FakeClient


def _app() -> Any:
    frigate = SimpleNamespace(base_url="http://frigate.invalid", verify_tls=False)
    state = SimpleNamespace(settings=SimpleNamespace(frigate=frigate), plus_enabled=False)
    return SimpleNamespace(state=state)


async def _run_until(app: Any, cond: Any, **kw: Any) -> None:
    task = asyncio.create_task(server._plus_probe_loop(app, **kw))
    try:
        for _ in range(500):
            if cond():
                return
            await asyncio.sleep(0.005)
        raise AssertionError("condition never met")
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_retries_until_frigate_answers(fake_client: type[_FakeClient]) -> None:
    # Boot race: Frigate's API refuses twice, then reports Plus on.
    fake_client.script = [FrigateAPIError("502"), FrigateAPIError("502"), True]
    app = _app()
    await _run_until(
        app, lambda: app.state.plus_enabled is True, retry_s=(0.001, 0.002), refresh_s=60
    )
    assert fake_client.calls == 3


async def test_failure_keeps_last_known_value(fake_client: type[_FakeClient]) -> None:
    # Plus on, then Frigate goes away: the controls must not disappear.
    fake_client.script = [True, FrigateAPIError("down"), FrigateAPIError("down")]
    app = _app()
    await _run_until(app, lambda: fake_client.calls >= 3, retry_s=(0.001, 0.002), refresh_s=0.001)
    assert app.state.plus_enabled is True


async def test_refresh_picks_up_plus_turned_off(fake_client: type[_FakeClient]) -> None:
    fake_client.script = [True, False]
    app = _app()
    await _run_until(
        app,
        lambda: fake_client.calls >= 2 and app.state.plus_enabled is False,
        retry_s=(0.001, 0.002),
        refresh_s=0.001,
    )
