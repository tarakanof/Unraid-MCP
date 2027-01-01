"""Call budgets and the cap on simultaneous Unraid requests (#240)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from functools import partial

import httpx
import pytest
import respx
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.types import ElicitResult, InputRequiredResult

from unraid_mcp import queries, server, subscriptions
from unraid_mcp.client import UnraidClient
from unraid_mcp.errors import UnraidBusyError, UnraidConnectionError
from unraid_mcp.limits import CallLimiter
from unraid_mcp.server import build_server, http_app
from unraid_mcp.tools import docker
from unraid_mcp.tools.misc import fetch_health, fetch_plugins

from .conftest import KEY, URL
from .test_confirmation import OK_DATA, error_text
from .test_tools_stats import _ack, _fake_connect, _FakeTransport, _next, _settings

MODES = pytest.mark.parametrize("mode", ["auto", "legacy"])


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    """Freeze the budgets of every server built in the test."""
    fake = FakeClock()
    monkeypatch.setattr(server, "CallLimiter", partial(CallLimiter, clock=fake))
    return fake


@pytest.fixture
def api():
    with respx.mock:
        yield respx.post(URL).mock(return_value=httpx.Response(200, json={"data": OK_DATA}))


@contextlib.asynccontextmanager
async def connect(mcp, api, **kwargs):
    async with Client(mcp, **kwargs) as client:
        api.calls.clear()  # the startup probes
        yield client


async def accept(context, params):
    return ElicitResult(action="accept", content={"proceed": True})


# ── Budgets ──────────────────────────────────────────────────────────────────


def test_burst_then_even_refill():
    clock = FakeClock()
    limiter = CallLimiter(6, 6, clock=clock)
    assert [limiter.charge(mutating=False) for _ in range(6)] == [None] * 6
    assert "6 tool calls per minute" in limiter.charge(mutating=False)
    assert "Retry in 10 s" in limiter.charge(mutating=False)
    clock.now += 9.9
    assert "Retry in 1 s" in limiter.charge(mutating=False)
    clock.now += 0.1
    assert limiter.charge(mutating=False) is None
    assert limiter.charge(mutating=False) is not None
    clock.now += 3600  # an idle hour never saves up more than one burst
    assert [limiter.charge(mutating=False) for _ in range(7)].count(None) == 6


@pytest.mark.parametrize("per_minute", [1, 7, 90, 119])
def test_waiting_the_advised_time_is_enough(per_minute):
    clock = FakeClock()
    limiter = CallLimiter(per_minute, 1, clock=clock)
    for _ in range(per_minute):
        limiter.charge(mutating=False)
    for _ in range(200):
        refusal = limiter.charge(mutating=False)
        while refusal is not None:
            clock.now += int(refusal.split("Retry in ")[1].split(" s")[0])
            refusal = limiter.charge(mutating=False)
            assert refusal is None


def test_refused_mutation_charges_neither_budget():
    limiter = CallLimiter(3, 1, clock=FakeClock())
    assert limiter.charge(mutating=True) is None
    for _ in range(5):
        assert "1 calls to tools that change" in limiter.charge(mutating=True)
    assert limiter.charge(mutating=False) is None
    assert limiter.charge(mutating=False) is None
    assert "3 tool calls per minute" in limiter.charge(mutating=False)


def test_pass_works_once_and_expires():
    clock = FakeClock()
    limiter = CallLimiter(1, 1, clock=clock)
    first, second = limiter.issue_pass(), limiter.issue_pass()
    assert limiter.redeem_pass(first) is True
    assert limiter.redeem_pass(first) is False
    assert limiter.redeem_pass("unknown") is False
    clock.now += 661
    limiter.issue_pass()
    assert len(limiter._passes) == 1  # expired passes do not pile up
    assert limiter.redeem_pass(second) is False


# ── tools/call ───────────────────────────────────────────────────────────────


@MODES
async def test_excess_calls_are_refused_before_io(settings_factory, clock, api, mode):
    mcp = build_server(settings_factory(calls_per_minute=3))
    async with connect(mcp, api, mode=mode) as client:
        results = await asyncio.gather(*(client.call_tool("whoami", {}) for _ in range(8)))
        refused = [r for r in results if r.is_error]
        assert len(refused) == 5
        assert api.call_count == 3
        assert all("Retry in 20 s" in error_text(r) for r in refused)
        assert all("Nothing was sent to Unraid" in error_text(r) for r in refused)
        # Listing tools is free, and calls come back at the refill rate.
        assert (await client.list_tools()).tools
        clock.now += 20
        assert not (await client.call_tool("whoami", {})).is_error
        assert (await client.call_tool("whoami", {})).is_error
        assert api.call_count == 4


@MODES
async def test_mutation_budget_leaves_reads_alone(settings_factory, clock, api, mode):
    mcp = build_server(settings_factory(allow_mutations=True, mutations_per_minute=2))
    async with connect(mcp, api, mode=mode) as client:
        # A call refused for a missing confirm is still an attempt.
        assert "confirm=true" in error_text(await client.call_tool("start_array", {}))
        assert not (await client.call_tool("start_array", {"confirm": True})).is_error
        refusal = error_text(await client.call_tool("stop_array", {"confirm": True}))
        assert "2 calls to tools that change the server per minute" in refusal
        assert api.call_count == 1
        assert not (await client.call_tool("whoami", {})).is_error


@MODES
async def test_approved_call_is_charged_once(settings_factory, clock, api, mode):
    asked = []

    async def elicit(context, params):
        asked.append(params.message)
        return await accept(context, params)

    mcp = build_server(
        settings_factory(allow_mutations=True, calls_per_minute=1, mutations_per_minute=1)
    )
    async with connect(mcp, api, mode=mode, elicitation_callback=elicit) as client:
        assert not (await client.call_tool("stop_array", {"confirm": True})).is_error
        assert api.call_count == 1
        # Over budget, the human is not even asked.
        assert "Rate limit" in error_text(await client.call_tool("stop_array", {"confirm": True}))
        assert len(asked) == 1
        assert api.call_count == 1


async def test_replayed_approval_is_charged(settings_factory, clock, api):
    """The sealed requestState stays valid for minutes; only its first use is paid."""
    mcp = build_server(settings_factory(allow_mutations=True, mutations_per_minute=1))
    async with connect(mcp, api, elicitation_callback=accept) as client:
        call = partial(
            client.session.call_tool, "stop_array", {"confirm": True}, allow_input_required=True
        )
        form = await call()
        assert isinstance(form, InputRequiredResult)
        answer = {
            "input_responses": {
                key: ElicitResult(action="accept", content={"proceed": True})
                for key in form.input_requests
            },
            "request_state": form.request_state,
        }
        assert not (await call(**answer)).is_error
        assert api.call_count == 1
        for _ in range(3):
            assert "Rate limit" in error_text(await call(**answer))
        assert api.call_count == 1


async def test_unanswered_form_pays_for_the_next_round(settings_factory, clock, api):
    mcp = build_server(settings_factory(allow_mutations=True, mutations_per_minute=2))
    async with connect(mcp, api, elicitation_callback=accept) as client:
        call = partial(
            client.session.call_tool, "stop_array", {"confirm": True}, allow_input_required=True
        )
        state, rounds = None, 0
        while isinstance(form := await call(request_state=state), InputRequiredResult):
            state, rounds = form.request_state, rounds + 1
            assert rounds < 10
        assert "Rate limit" in error_text(form)
        assert rounds == 4  # two paid, each with one free answer
        assert api.call_count == 0


@MODES
async def test_declined_and_failed_calls_stay_charged(settings_factory, clock, api, mode):
    async def decline(context, params):
        return ElicitResult(action="decline")

    mcp = build_server(settings_factory(allow_mutations=True, calls_per_minute=2))
    async with connect(mcp, api, mode=mode, elicitation_callback=decline) as client:
        declined = await client.call_tool("stop_array", {"confirm": True})
        assert "cancelled by user" in error_text(declined)
        api.mock(return_value=httpx.Response(500))
        assert "server error" in error_text(await client.call_tool("whoami", {}))
        assert "Rate limit" in error_text(await client.call_tool("whoami", {}))
        assert api.call_count == 1


async def test_servers_have_separate_budgets(settings_factory, clock, api):
    first, second = (build_server(settings_factory(calls_per_minute=1)) for _ in range(2))
    async with connect(first, api) as a, connect(second, api) as b:
        assert not (await a.call_tool("whoami", {})).is_error
        assert (await a.call_tool("whoami", {})).is_error
        assert not (await b.call_tool("whoami", {})).is_error


@MODES
async def test_http_clients_share_one_budget(settings_factory, clock, api, mode):
    import httpx2
    from mcp.client.streamable_http import streamable_http_client

    settings = settings_factory(
        allow_mutations=True,
        transport="streamable-http",
        port=8000,
        calls_per_minute=2,
        mutations_per_minute=1,
    )
    app = http_app(build_server(settings), settings)
    base = "http://localhost:8000"
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=base) as http,
    ):

        def client():
            stream = streamable_http_client(f"{base}/mcp", http_client=http)
            return Client(stream, mode=mode, elicitation_callback=accept)

        api.calls.clear()
        async with client() as first:
            assert not (await first.call_tool("stop_array", {"confirm": True})).is_error
            refused = await first.call_tool("stop_array", {"confirm": True})
            assert "1 calls to tools that change" in error_text(refused)
        async with client() as second:
            assert not (await second.call_tool("whoami", {})).is_error
            assert "2 tool calls per minute" in error_text(await second.call_tool("whoami", {}))
        assert api.call_count == 2


async def test_stdio_process_enforces_the_budget(tmp_path):
    """The real entry point, against a port where nothing listens."""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "unraid_mcp"],
        cwd=str(tmp_path),
        env={
            "PATH": os.environ.get("PATH", ""),
            "UNRAID_API_URL": "http://127.0.0.1:1/graphql",
            "UNRAID_API_KEY": KEY,
            "UNRAID_MCP_CALLS_PER_MINUTE": "1",
        },
    )
    async with Client(params) as client:
        assert "Could not connect" in error_text(await client.call_tool("whoami", {}))
        assert "Rate limit" in error_text(await client.call_tool("whoami", {}))


# ── Simultaneous requests ────────────────────────────────────────────────────


class Gate:
    """A backend that holds every request until ``open`` and tracks the peak."""

    def __init__(self, *, held: bool = False) -> None:
        self.open = asyncio.Event()
        if not held:
            self.open.set()
        self.active = self.peak = self.started = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.started += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(0)
            await self.open.wait()
            return httpx.Response(200, json={"data": {}})
        finally:
            self.active -= 1


@contextlib.asynccontextmanager
async def gated_client(gate, **kwargs):
    with respx.mock:
        respx.post(URL).mock(side_effect=gate)
        async with httpx.AsyncClient() as http:
            yield UnraidClient(URL, KEY, http, host_label="tower.local", **kwargs)


async def settle():
    for _ in range(50):
        await asyncio.sleep(0)


@pytest.mark.parametrize("cap", [1, 3])
async def test_fan_out_stays_under_the_cap_without_deadlock(cap):
    gate = Gate()
    async with gated_client(gate, max_concurrency=cap) as client:
        async with asyncio.timeout(5):
            await asyncio.gather(*(fetch_health(client) for _ in range(6)))
        assert gate.peak == cap
        assert gate.started > 6 * 2


async def test_cap_applies_across_tool_calls(settings_factory):
    gate = Gate()
    with respx.mock:
        respx.post(URL).mock(side_effect=gate)
        async with Client(build_server(settings_factory(max_concurrency=2))) as client:
            await asyncio.gather(*(client.call_tool("get_health_summary", {}) for _ in range(5)))
    assert gate.peak == 2


async def test_full_queue_times_out_without_sending():
    gate = Gate(held=True)
    async with gated_client(gate, max_concurrency=1, timeout=0.05) as client:
        # A long mutation keeps its slot past the ordinary timeout.
        running = asyncio.create_task(
            client.execute(queries.START_ARRAY, timeout=client.long_request_timeout)
        )
        await settle()
        with pytest.raises(UnraidBusyError, match=r"limit 1.*not sent"):
            await client.execute(queries.ME)
        assert gate.started == 1
        gate.open.set()
        await running
        await client.execute(queries.ME)


async def test_cancelled_and_failed_requests_free_their_slot():
    gate = Gate(held=True)
    async with gated_client(gate, max_concurrency=1) as client:
        holder = asyncio.create_task(client.execute(queries.ME))
        await settle()
        waiter = asyncio.create_task(client.execute(queries.ME))
        await settle()
        assert gate.started == 1
        for task in (waiter, holder):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        respx.post(URL).mock(side_effect=httpx.ConnectError("down"))
        for _ in range(3):
            with pytest.raises(UnraidConnectionError):
                await client.execute(queries.ME)
        respx.post(URL).mock(side_effect=gate)
        gate.open.set()
        async with asyncio.timeout(5):
            await client.execute(queries.ME)


async def test_stats_sample_holds_one_slot(monkeypatch):
    gate = Gate()
    async with gated_client(gate, max_concurrency=1) as client:
        opened, finish = asyncio.Event(), asyncio.Event()

        @contextlib.asynccontextmanager
        async def slow_connect(*args, **kwargs):
            opened.set()
            await finish.wait()
            transport = _FakeTransport([_ack(), _next("docker:a"), _next("docker:a")])
            async with _fake_connect(transport)(*args, **kwargs) as ws:
                yield ws

        monkeypatch.setattr(subscriptions, "open_ws", slow_connect)
        sample = asyncio.create_task(docker.fetch_container_stats(client, settings=_settings()))
        await opened.wait()
        query = asyncio.create_task(client.execute(queries.ME))
        await settle()
        assert gate.started == 0
        finish.set()
        assert (await sample)["sampled"] == 1
        await query
        assert gate.started == 1


async def test_full_queue_is_not_taken_for_a_missing_feature():
    """Optional sub-queries degrade to nothing on old builds, never for want of a slot."""
    gate = Gate(held=True)
    async with gated_client(gate, max_concurrency=1, timeout=0.05) as client:
        # One of the two queries holds the slot; the other gives up waiting.
        with pytest.raises(UnraidBusyError):
            async with asyncio.timeout(2):
                await fetch_plugins(client)
        assert gate.started == 1
