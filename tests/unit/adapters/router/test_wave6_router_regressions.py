"""Router regressions for Wave 4-5 and F-14 hardening."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, cast

import pytest

from fakes.clock import FrozenClock
from skm.adapters.http_client.router_upstream import RouterUpstream
from skm.adapters.runtimes.pool.failover import FailoverPolicy
from skm.adapters.runtimes.pool.provider_pool import ProviderSlot, SlotModel
from skm.adapters.runtimes.router.scheduler import Route, Scheduler
from skm.bootstrap.router import RouterState
from skm.entrypoints.api.router.exchange import _MAX_REPLAY_FRAMES, Exchange, Reply
from skm.entrypoints.api.router.inference import Invocation, dispatch
from skm.kernel.errors import ValidationFailed

from .conftest import AUTH


def test_exchange_mark_unjoinable_and_slow_subscriber_eviction() -> None:
    async def exercise() -> tuple[bool, bool, bool]:
        produced = asyncio.Event()

        async def produce(ex: Exchange) -> None:
            ex.reply(Reply(200, {"content-type": "text/event-stream"}))
            for _idx in range(_MAX_REPLAY_FRAMES + 1):
                await ex.push(b"data: ok\n\n")
            produced.set()

        exchange = Exchange(produce)
        exchange.mark_unjoinable()
        joinable_after_mark = exchange.joinable
        slow_sub = exchange.subscribe()
        fast_sub = exchange.subscribe()
        exchange._positions[fast_sub] = 1  # keep fast subscriber ahead of offset 0
        await produced.wait()
        await exchange.task
        return joinable_after_mark, slow_sub in exchange._evicted, fast_sub in exchange._positions

    joinable_after_mark, slow_evicted, fast_kept = asyncio.run(exercise())
    assert joinable_after_mark is False
    assert slow_evicted is True
    assert fast_kept is True


def test_scheduler_cooldown_failure_and_cli_400_fallback() -> None:
    clock = FrozenClock()
    scheduler = Scheduler(FailoverPolicy(enabled=False), hold_max_s=1.0, clock=clock)
    slot = ProviderSlot(runtime_id="anthropic", slot_id="s1", tier=1, transport="http_api")
    route = Route(slot, SlotModel("m"))
    scheduler.cooldown_failure(route, 503, None, seconds=15)
    assert scheduler.eligible(route) is False
    clock.advance(timedelta(seconds=16))
    assert scheduler.eligible(route) is True

    # Failover preserves first HTTP 400 Reply instead of replacing with generic 502.
    class _Upstream:
        protocol = "anthropic"

        def prepare(self) -> _Upstream:
            return self

        def request(self, *_args: object, **_kwargs: object) -> Any:
            class _Resp:
                async def __aenter__(self) -> _Resp:
                    return self

                async def __aexit__(self, *_a: object) -> None:
                    return None

                status = 400
                headers: ClassVar[Mapping[str, str]] = {"content-type": "application/json"}

                async def chunks(self) -> Any:
                    yield b'{"error":"bad request"}'

            return _Resp()

    gen = SimpleNamespace(
        routes=(route,),
        path_for=lambda _r, p: p,
        scheduler=scheduler,
        floor_model=None,
        upstream=lambda _route: _Upstream(),
        usage=None,
        cli=None,
    )
    req = Invocation("c1", "/v1/messages", "m", {}, b"{}", {}, False, None)

    async def run() -> Reply | None:
        async def noop(_ex: Exchange) -> None:
            return None

        ex = Exchange(noop)
        await ex.task
        await dispatch(cast("Any", gen), req, ex)
        return ex._reply

    reply = asyncio.run(run())
    assert reply is not None
    assert reply.status == 400
    assert reply.body == b'{"error":"bad request"}'


def test_router_forbids_skm_hop_prefix_and_pools_async_client(tmp_path: Path) -> None:
    cfg = tmp_path / "router.toml"
    cfg.write_text(
        """
port = 18080
management_key = "skm-hop-reserved"
[client_keys]
c = "skm-hop-client"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValidationFailed):
        RouterState(cfg, tmp_path / "state", {}, tmp_path)

    upstream = RouterUpstream(
        "http://127.0.0.1:9",
        credential=AUTH["Authorization"],
        protocol="openai",
        bridge_url=None,
        provider_routing={},
    )

    async def pool_check() -> tuple[bool, bool]:
        c1 = upstream._http_client()
        c2 = upstream._http_client()
        return c1 is c2, c1.is_closed

    same, was_closed = asyncio.run(pool_check())
    assert same is True
    assert was_closed is False
    upstream.close()
    assert upstream._clients == {}


def test_exchange_backpressures_when_all_subscribers_need_the_oldest_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("skm.entrypoints.api.router.exchange._MAX_REPLAY_FRAMES", 1)

    async def exercise() -> None:
        async def produce(ex: Exchange) -> None:
            ex.reply(Reply(200))
            await ex.push(b"first")
            await ex.push(b"second")

        exchange = Exchange(produce)
        subscribers = [exchange.subscribe(), exchange.subscribe()]
        await asyncio.sleep(0)
        assert not exchange.task.done()
        delivered: list[bytes] = []

        async def collect(event: Any) -> None:
            if event.get("body"):
                delivered.append(event["body"])

        await asyncio.gather(*(exchange.send(sub, collect) for sub in subscribers))
        await exchange.task
        assert delivered.count(b"first") == delivered.count(b"second") == 2

    asyncio.run(asyncio.wait_for(exercise(), timeout=3))
