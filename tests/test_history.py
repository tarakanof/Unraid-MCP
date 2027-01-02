"""Storage history: sampling, retention, growth, forecasts and failure handling."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import time
from types import SimpleNamespace

import httpx
import pytest
from mcp.client import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from unraid_mcp import history as store
from unraid_mcp.history import DAY, HOUR, Sample, summarize
from unraid_mcp.tools import history
from unraid_mcp.tools._sdk import ToolCollector, is_read_only

GIB = 1024**3
TIB = 1024**4
NOW = 1_800_000_000


def capacity(used=4 * TIB, total=10 * TIB, free=None):
    free = total - used if free is None else free
    return {
        k: {"bytes": v, "human": "x"} for k, v in (("total", total), ("used", used), ("free", free))
    }


def sample(days_ago: float, used: int, total: int = 10 * TIB) -> Sample:
    return Sample(int(NOW - days_ago * DAY), total, used, total - used)


def growing(days: int, per_day: int = 100 * GIB, start: int = TIB) -> list[Sample]:
    return [sample(days - i, start + i * per_day) for i in range(days + 1)]


def analyse(samples, days=30):
    return summarize(samples, window_days=days, now=NOW)


@pytest.fixture
def settings(settings_factory, tmp_path):
    return settings_factory(history_path=tmp_path / "history.db")


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(value=NOW)
    monkeypatch.setattr(time, "time", lambda: now.value)
    return now


async def fetch(settings, days=30):
    return await history.fetch_storage_history(None, settings, days=days)


def rows(settings):
    with contextlib.closing(sqlite3.connect(settings.history_path)) as db:
        return db.execute("SELECT * FROM capacity_samples ORDER BY at").fetchall()


# ── Recording ──────────────────────────────────────────────────────────


async def test_records_the_first_sample_of_each_hour(settings, clock):
    await history.record_capacity(settings, capacity(used=1 * TIB))
    clock.value += 300
    await history.record_capacity(settings, capacity(used=2 * TIB))
    clock.value += HOUR
    await history.record_capacity(settings, capacity(used=3 * TIB))

    result = await fetch(settings)
    assert [p["used"]["bytes"] for p in result["samples"]] == [1 * TIB, 3 * TIB]
    assert result["latest"]["used"] == {"bytes": 3 * TIB, "human": "3.0 TiB"}
    assert result["latest"]["used_pct"] == 30.0


async def test_concurrent_calls_store_one_sample(settings, clock):
    await asyncio.gather(*(history.record_capacity(settings, capacity()) for _ in range(20)))
    assert len(rows(settings)) == 1


@pytest.mark.parametrize(
    "value",
    [
        None,
        {},
        {"total": None, "used": None, "free": None},
        {k: {"bytes": None, "human": None} for k in ("total", "used", "free")},
        capacity(used=0, total=0),  # stopped array
        capacity(used=11 * TIB, free=0),
        capacity(used=-1),
        capacity(used=1, total=2**63),
    ],
)
async def test_unusable_capacity_is_skipped(settings, value):
    await history.record_capacity(settings, value)
    assert not settings.history_path.exists()


async def test_off_without_a_path(settings_factory):
    off = settings_factory()
    await history.record_capacity(off, capacity())
    with pytest.raises(ToolError, match="Set UNRAID_MCP_HISTORY_PATH"):
        await fetch(off)


async def test_expired_samples_are_pruned(settings, clock):
    await history.record_capacity(settings, capacity())
    clock.value += store.RETENTION_DAYS * DAY + HOUR
    await history.record_capacity(settings, capacity())
    assert [row[2] for row in rows(settings)] == [clock.value]


async def test_servers_are_separate_and_not_named_in_the_file(settings_factory, tmp_path, clock):
    path = tmp_path / "history.db"
    one = settings_factory(history_path=path, api_url="https://one.example/graphql")
    two = settings_factory(history_path=path, api_url="https://two.example/graphql")
    await history.record_capacity(one, capacity(used=1 * TIB))
    await history.record_capacity(two, capacity(used=2 * TIB))

    assert (await fetch(one))["latest"]["used"]["bytes"] == 1 * TIB
    assert (await fetch(two))["latest"]["used"]["bytes"] == 2 * TIB
    content = path.read_bytes()
    assert b"example" not in content
    assert one.api_key.get_secret_value().encode() not in content


def test_server_key_ignores_spelling_but_not_port():
    key = store.server_key("https://tower.local/graphql")
    assert key == store.server_key("https://TOWER.local:443/graphql")
    assert key != store.server_key("https://tower.local:8443/graphql")


# ── Reading and failures ───────────────────────────────────────────────


async def test_reading_before_the_first_sample_creates_nothing(settings):
    result = await fetch(settings)
    assert result["sample_count"] == 0
    assert result["latest"] is None
    assert result["forecast"]["status"] == "insufficient_data"
    assert not settings.history_path.exists()


async def test_reading_an_empty_file(settings):
    settings.history_path.touch()
    assert (await fetch(settings))["sample_count"] == 0


async def test_window_limits_the_samples(settings, clock):
    await history.record_capacity(settings, capacity())
    clock.value += 3 * DAY
    await history.record_capacity(settings, capacity())
    assert (await fetch(settings, days=2))["sample_count"] == 1
    assert (await fetch(settings, days=4))["sample_count"] == 2


@pytest.mark.parametrize("broken", ["corrupt", "directory", "missing_parent"])
async def test_storage_failures_never_leak_the_path(settings_factory, tmp_path, caplog, broken):
    path = tmp_path / "private-name"
    if broken == "corrupt":
        path.write_bytes(b"not a database" * 100)
    elif broken == "directory":
        path.mkdir()
    else:
        path = path / "history.db"
    settings = settings_factory(history_path=path)

    with caplog.at_level(logging.DEBUG):
        await history.record_capacity(settings, capacity())
    assert "Could not record storage history" in caplog.text
    assert "private-name" not in caplog.text

    if broken != "missing_parent":  # nothing recorded there is just an empty history
        with pytest.raises(ToolError, match="could not be read") as exc:
            await fetch(settings)
        assert "private-name" not in str(exc.value)


async def test_slow_storage_does_not_block_the_loop(settings, monkeypatch, caplog):
    monkeypatch.setattr(history, "IO_TIMEOUT_S", 0.05)
    monkeypatch.setattr(history, "record_sample", lambda *_: time.sleep(0.3))
    started = time.monotonic()
    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.005)

    ticker = asyncio.create_task(tick())
    await history.record_capacity(settings, capacity())
    ticker.cancel()
    assert time.monotonic() - started < 0.25
    assert ticks > 2
    assert "TimeoutError" in caplog.text


# ── Growth and forecast ────────────────────────────────────────────────


def test_steady_growth_forecasts_a_date():
    result = analyse(growing(10))
    used = TIB + 1000 * GIB
    days = (10 * TIB - used) / (100 * GIB)
    assert result["growth"]["per_day"] == {"bytes": 100 * GIB, "human": "100.0 GiB"}
    assert result["growth"]["change"]["bytes"] == 1000 * GIB
    assert result["growth"]["span_days"] == 10.0
    forecast = result["forecast"]
    assert forecast["status"] == "ok"
    assert forecast["days_to_full"] == pytest.approx(days, abs=0.1)
    assert forecast["full_at"] == store._iso(NOW + days * DAY)
    assert forecast["days_to_full_range"]["earliest"] == pytest.approx(days, abs=0.1)


def test_irregular_samples_and_one_large_copy_keep_the_typical_rate():
    kept = [s for i, s in enumerate(growing(28)) if i not in (3, 4, 5, 11, 17, 18, 19, 20)]
    jumped = [s._replace(used=s.used + TIB, free=s.free - TIB) for s in kept[-2:]]
    result = analyse(kept[:-2] + jumped)
    assert result["forecast"]["status"] == "ok"
    assert result["growth"]["per_day"]["bytes"] == pytest.approx(100 * GIB, rel=0.1)


@pytest.mark.parametrize(
    ("samples", "status"),
    [
        ([], "insufficient_data"),
        ([sample(0, TIB)], "insufficient_data"),
        (growing(6), "insufficient_data"),
        # Plenty of samples, but on too few days.
        (
            [sample(20 - h / 24, TIB + h) for h in range(48)] + [sample(0, 2 * TIB)],
            "insufficient_data",
        ),
        ([s._replace(at=s.at - 3 * DAY) for s in growing(20)], "insufficient_data"),
        ([sample(10 - i, 5 * TIB) for i in range(11)], "not_growing"),
        (growing(10, per_day=-10 * GIB), "not_growing"),
        ([sample(13 - i, TIB + (i >= 7) * TIB) for i in range(14)], "unreliable"),
        (growing(10, per_day=1024), "beyond_horizon"),
        (growing(10)[:-1] + [sample(0, 10 * TIB)], "full"),
    ],
)
def test_no_date_without_a_reliable_trend(samples, status):
    forecast = analyse(samples)["forecast"]
    assert forecast["status"] == status
    assert forecast["reason"]
    assert forecast["days_to_full"] is forecast["full_at"] is None


def test_shrinking_reads_as_negative():
    growth = analyse(growing(10, per_day=-10 * GIB))["growth"]
    assert growth["change"] == {"bytes": -100 * GIB, "human": "-100.0 GiB"}


def test_resize_restarts_the_comparison():
    before = [sample(20 - i, TIB, total=8 * TIB) for i in range(15)]
    after = [sample(5 - i, 2 * TIB + i * GIB) for i in range(6)]
    result = analyse(before + after)
    assert result["resized_samples_excluded"] == 15
    assert result["growth"]["change"]["bytes"] == 5 * GIB
    assert result["forecast"]["status"] == "insufficient_data"


def test_a_brief_capacity_dip_is_ignored():
    samples = growing(10)
    samples.insert(5, sample(5.5, TIB, total=6 * TIB))  # one disk briefly unmounted
    result = analyse(samples)
    assert result["resized_samples_excluded"] == 1
    assert result["forecast"]["status"] == "ok"


def test_points_are_thinned_but_keep_both_ends():
    samples = [sample((1000 - i) / 24, TIB + i) for i in range(1001)]
    points = analyse(samples, days=60)["samples"]
    assert len(points) == store.MAX_POINTS
    assert points[0]["used"]["bytes"] == TIB
    assert points[-1]["used"]["bytes"] == TIB + 1000


# ── Tool ───────────────────────────────────────────────────────────────


async def test_tool_over_mcp(settings, clock, mocked_client):
    await history.record_capacity(settings, capacity())
    collector = ToolCollector()
    history.register(collector, settings)
    (tool,) = collector.tools
    assert tool.name == "get_storage_history"
    assert is_read_only(tool)

    async with mocked_client(httpx.Response(200, json={"data": {}})) as (client, route):

        @contextlib.asynccontextmanager
        async def lifespan(_server):
            yield SimpleNamespace(client=client)

        server = MCPServer("test", tools=collector.tools, lifespan=lifespan)
        async with Client(server, raise_exceptions=False) as session:
            result = await session.call_tool("get_storage_history", {"days": 7})
            assert not result.is_error
            assert result.structured_content["latest"]["used"]["human"] == "4.0 TiB"
            assert (await session.call_tool("get_storage_history", {"days": 0})).is_error
            assert (await session.call_tool("get_storage_history", {"days": 366})).is_error
        assert route.call_count == 0
