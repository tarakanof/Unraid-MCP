"""Hermes examples require only the MCP client, no Hermes install or credentials."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from deploy.hermes import collect
from deploy.hermes.scripts import nas_watch


async def test_event_signals_coalesce_and_never_forward_payload():
    reader = asyncio.StreamReader()
    reader.feed_data(b'bad\n[]\n{"type":"event","message":"untrusted"}\n{"type":"resync"}\n')
    reader.feed_eof()
    trigger = asyncio.Event()
    await collect.read_signals(reader, trigger)
    assert trigger.is_set()


async def test_snapshot_no_token_or_time_in_agent_input(tmp_path, monkeypatch):
    path = tmp_path / "nas-status.json"

    async def reading():
        return {"overall": "ok"}

    monkeypatch.setattr(collect, "snapshot", reading)
    assert await collect.publish(path)
    assert nas_watch.read_snapshot(path) == {"overall": "ok"}
    path.write_text('{"at": 0, "snapshot": {"overall": "ok"}}')
    with pytest.raises(ValueError):
        nas_watch.read_snapshot(path)

    async def offline():
        raise ConnectionError("sensitive")

    monkeypatch.setattr(collect, "snapshot", offline)
    assert not await collect.publish(path)
    assert nas_watch.read_snapshot(path) == {"overall": "unavailable"}


async def test_hermes_monitor_filters_volatile_and_untrusted_fields(monkeypatch):
    policy = {"required_containers": ["Plex"]}
    monkeypatch.setenv("NAS_WATCH_OPTIONS", json.dumps(policy))
    monkeypatch.setenv("NAS_MCP_TOKEN", "example-only")
    result = SimpleNamespace(
        is_error=False,
        structured_content={
            "change_key": "stable",
            "overall": "attention",
            "findings": [{"code": "capacity", "observed": 91, "entity": "untrusted name"}],
        },
    )

    class Session:
        def __init__(self, transport):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def call_tool(self, name, options):
            assert (name, options) == ("get_watch_status", policy)
            return result

    monkeypatch.setattr(collect, "Client", Session)
    first = await collect.snapshot()
    result.structured_content["findings"][0]["observed"] = 92
    assert first == await collect.snapshot()
    assert first == {
        "policy": policy,
        "issues": ["capacity"],
        "overall": "attention",
        "change_key": "stable",
    }
    result.is_error = True
    with pytest.raises(ValueError, match="Missing watch"):
        await collect.snapshot()
