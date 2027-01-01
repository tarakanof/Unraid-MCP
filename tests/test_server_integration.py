"""End-to-end test through the MCP protocol with a mocked Unraid backend.

Uses the SDK in-memory client/server pair. respx intercepts the httpx client
created inside the server lifespan, so this exercises the full path:
session → tool → client → (mocked) GraphQL → shaped result.
"""

from __future__ import annotations

import httpx
import pytest
import respx
from mcp.client import Client

from tests.conftest import offline_api
from unraid_mcp.server import (
    _LIST_CACHE_TTL_MS,
    _RESOURCE_READ_CACHE_TTL_MS,
    build_server,
)

URL = "https://tower.local/graphql"


# "auto" takes the SDK's direct-dispatch fast path (no JSON-RPC framing);
# "legacy" runs real memory streams and a real initialize handshake, like
# v1's create_connected_server_and_client_session did. Cover both so result
# (de)serialization and the handshake stay exercised.
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_list_and_call_through_protocol(settings_factory, mode):
    with respx.mock:
        respx.post(URL).mock(
            return_value=httpx.Response(200, json={"data": {"info": {"os": {"hostname": "tower"}}}})
        )
        mcp = build_server(settings_factory(allow_mutations=False))
        async with Client(mcp, raise_exceptions=True, mode=mode) as session:
            tools = {t.name for t in (await session.list_tools()).tools}
            assert "get_system_info" in tools
            assert "get_health_summary" in tools
            assert "stop_array" not in tools  # mutations disabled by default

            result = await session.call_tool("get_system_info", {})
            assert result.is_error is False
            assert result.structured_content["os"]["hostname"] == "tower"


async def test_mutations_callable_when_enabled(settings_factory):
    with respx.mock:
        respx.post(URL).mock(
            return_value=httpx.Response(
                200, json={"data": {"array": {"setState": {"state": "STARTED"}}}}
            )
        )
        mcp = build_server(settings_factory(allow_mutations=True))
        async with Client(mcp, raise_exceptions=True) as session:
            tools = {t.name for t in (await session.list_tools()).tools}
            assert "start_array" in tools
            # Confirm-gated stop_array refuses without confirm and makes no change.
            refused = await session.call_tool("stop_array", {"confirm": False})
            assert refused.is_error is True


async def test_probe_failure_does_not_block_startup(settings_factory):
    """A failed version probe must never prevent the server from serving tools.

    The probe (queries.API_PROBE) is the first request in the lifespan; we make
    every GraphQL call return a validation error. list_tools + get_system_info
    must still succeed, with probed versions left None.
    """
    with respx.mock:
        respx.post(URL).mock(
            return_value=httpx.Response(
                200, json={"errors": [{"message": "Something broke"}], "data": None}
            )
        )
        mcp = build_server(settings_factory(allow_mutations=False))
        async with Client(mcp, raise_exceptions=True) as session:
            tools = {t.name for t in (await session.list_tools()).tools}
            assert "get_system_info" in tools


async def test_system_info_exposes_probed_versions(settings_factory):
    """get_system_info merges the startup-probed versions at the top level."""
    with respx.mock:
        respx.post(URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {
                        "info": {
                            "os": {"hostname": "tower"},
                            "versions": {"core": {"api": "7.2.0", "unraid": "7.2.0"}},
                        }
                    }
                },
            )
        )
        mcp = build_server(settings_factory(allow_mutations=False))
        async with Client(mcp, raise_exceptions=True) as session:
            result = await session.call_tool("get_system_info", {})
            assert result.is_error is False
            assert result.structured_content["api_version"] == "7.2.0"
            assert result.structured_content["unraid_version"] == "7.2.0"


async def test_app_context_carries_probed_versions(settings_factory):
    """get_app_context surfaces the versions stored on AppContext at startup."""
    with respx.mock:
        respx.post(URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {"info": {"versions": {"core": {"api": "7.1.0", "unraid": "7.1.5"}}}}
                },
            )
        )
        mcp = build_server(settings_factory())
        async with mcp._lowlevel_server.lifespan(mcp._lowlevel_server) as ctx:
            assert ctx.api_version == "7.1.0"
            assert ctx.unraid_version == "7.1.5"


async def test_second_concurrent_lifespan_fails_loud(settings_factory):
    """The resource-context holder admits one lifespan at a time.

    A second concurrent lifespan on the same server would make resource reads
    silently use the wrong httpx client; the server must refuse it instead.
    """
    with respx.mock:
        respx.post(URL).mock(return_value=httpx.Response(200, json={"data": {}}))
        mcp = build_server(settings_factory())
        server = mcp._lowlevel_server
        async with server.lifespan(server):
            with pytest.raises(RuntimeError, match="lifespan entered twice"):
                async with server.lifespan(server):
                    pass  # pragma: no cover - must not be reached


async def test_unraid_http_client_ignores_proxy_environment(settings_factory, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.local:8080")
    mcp = build_server(settings_factory())
    with offline_api():
        async with mcp._lowlevel_server.lifespan(mcp._lowlevel_server) as ctx:
            assert ctx.client._http.trust_env is False


async def test_list_responses_carry_long_cache_hints(settings_factory):
    """tools/list, prompts/list, resources/list are static per process; the
    2026-07-28 cache hints (SEP-2549) should advertise the long TTL so
    clients/gateways skip redundant round-trips."""
    with respx.mock:
        respx.post(URL).mock(return_value=httpx.Response(200, json={"data": {}}))
        mcp = build_server(settings_factory())
        async with Client(mcp, raise_exceptions=True) as session:
            tools = await session.list_tools()
            prompts = await session.list_prompts()
            resources_result = await session.list_resources()

    for result in (tools, prompts, resources_result):
        assert result.ttl_ms == _LIST_CACHE_TTL_MS
        assert result.cache_scope == "public"


async def test_resource_read_carries_short_cache_hint(settings_factory):
    """resources/read serves point-in-time health/system-info snapshots, so
    its cache hint TTL must stay short (seconds, not the list TTL)."""
    with respx.mock:
        respx.post(URL).mock(
            return_value=httpx.Response(200, json={"data": {"info": {"os": {"hostname": "tower"}}}})
        )
        mcp = build_server(settings_factory())
        async with Client(mcp, raise_exceptions=True) as session:
            listed = await session.list_resources()
            uri = str(listed.resources[0].uri)
            result = await session.read_resource(uri)

    assert result.ttl_ms == _RESOURCE_READ_CACHE_TTL_MS
    assert result.ttl_ms < _LIST_CACHE_TTL_MS  # snapshots must stay fresher than lists
    assert result.cache_scope == "private"


async def test_legacy_sessions_silently_drop_cache_hints(settings_factory):
    """Pre-2026 result models carry no ttlMs/cacheScope; the per-version sieve
    must drop the hint silently (client sees the uncached defaults), never
    error — this is the acceptance criterion 'no behavior change for clients
    that ignore the hints', pinned rather than argued."""
    with respx.mock:
        respx.post(URL).mock(return_value=httpx.Response(200, json={"data": {}}))
        mcp = build_server(settings_factory())
        async with Client(mcp, raise_exceptions=True, mode="legacy") as session:
            tools = await session.list_tools()

    assert tools.ttl_ms == 0
    assert tools.cache_scope == "private"
    assert "ttl_ms" not in tools.model_fields_set


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize(
    "payload",
    [
        {"data": {"array": None}, "errors": [{"message": "cannot stop array"}]},
        {"data": {}},
        {"data": None},
        {},
        {"data": {"array": {"setState": None}}},
        {"data": {"array": {}}},
        [],
        "str",
        {"errors": ["x"]},
    ],
)
async def test_failed_stop_array_returns_mcp_error(settings_factory, payload, mode):
    with respx.mock:
        route = respx.post(URL).mock(return_value=httpx.Response(200, json=payload))
        mcp = build_server(settings_factory(allow_mutations=True))
        async with Client(mcp, raise_exceptions=True, mode=mode) as session:
            before = route.call_count  # exclude the startup version probe
            result = await session.call_tool("stop_array", {"confirm": True})
            assert result.is_error is True
            assert route.call_count == before + 1
            text = " ".join(block.text for block in result.content if block.type == "text")
            assert "AttributeError" not in text
            assert "supersecretkey123" not in text
            assert text


async def test_read_log_file_schema_exposes_bounds_and_rejects_no_http(settings_factory):
    with respx.mock:
        route = respx.post(URL).mock(return_value=httpx.Response(200, json={"data": {}}))
        mcp = build_server(settings_factory())
        async with Client(mcp, raise_exceptions=True) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
            props = tools["read_log_file"].input_schema["properties"]
            assert (props["lines"]["minimum"], props["lines"]["maximum"]) == (1, 500)
            assert props["start_line"]["anyOf"][0]["minimum"] == 1

            before = route.call_count  # lifespan version probe
            bad = await session.call_tool("read_log_file", {"path": "/var/log/syslog", "lines": 0})
            assert bad.is_error is True
            assert route.call_count == before


ALL_ON = {"allow_mutations": True, "allow_dangerous": True, "allow_raw_query": True}


async def _list_all_tools(settings_factory):
    with respx.mock:
        respx.post(URL).mock(return_value=httpx.Response(200, json={"data": {}}))
        mcp = build_server(settings_factory(**ALL_ON))
        async with Client(mcp, raise_exceptions=True) as session:
            return {t.name: t for t in (await session.list_tools()).tools}


async def test_every_tool_has_title_and_explicit_annotations(settings_factory):
    by_name = await _list_all_tools(settings_factory)
    # gated tiers must actually be registered, or the guard is vacuous
    assert {"remove_docker_container", "run_graphql_query", "stop_array"} <= by_name.keys()
    for name, t in by_name.items():
        assert t.title and t.title.strip(), f"{name}: missing title"
        assert t.annotations is not None, f"{name}: missing annotations"
        assert t.annotations.read_only_hint is not None, f"{name}: readOnlyHint unset"
        if t.annotations.read_only_hint is False:
            assert t.annotations.destructive_hint is not None, f"{name}: destructiveHint unset"


async def test_idempotent_hint_advertised(settings_factory):
    by_name = await _list_all_tools(settings_factory)
    assert by_name["get_system_info"].annotations.idempotent_hint is True
    assert by_name["docker_container_power"].annotations.idempotent_hint is True
    assert by_name["stop_docker_container"].annotations.idempotent_hint is True
    assert by_name["stop_docker_container"].annotations.destructive_hint is True
    # repeating these has further effect, so they must not claim idempotence
    for name in (
        "restart_docker_container",
        "create_notification",
        "reboot_vm",
        "archive_all_notifications",
        "unarchive_all_notifications",
        "delete_archived_notifications",
        "clear_disk_statistics",
    ):
        assert not by_name[name].annotations.idempotent_hint, name
    assert by_name["stop_docker_container"].title == "Stop Docker Container"


async def test_server_info_has_title_and_website(settings_factory):
    with respx.mock:
        respx.post(URL).mock(return_value=httpx.Response(200, json={"data": {}}))
        mcp = build_server(settings_factory(allow_mutations=False))
        async with Client(mcp, raise_exceptions=True, mode="legacy") as session:
            info = session.server_info
    assert info is not None
    assert info.title == "Unraid"
    assert info.website_url == "https://github.com/tarakanof/Unraid-MCP"


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_no_unhonoured_subscription_capabilities(settings_factory, mode):
    """The server never notifies, so it must not advertise listChanged/subscribe (#196).

    Only ``auto`` fails on the old code; ``legacy`` never advertised these flags
    and stays as a regression guard for the handshake path.
    """
    mcp = build_server(settings_factory(allow_mutations=False))
    with offline_api():
        async with Client(mcp, raise_exceptions=True, mode=mode) as session:
            caps = session.server_capabilities
            assert caps.tools is None or not caps.tools.list_changed
            assert caps.prompts is None or not caps.prompts.list_changed
            assert caps.resources is None or not caps.resources.list_changed
            assert caps.resources is None or not caps.resources.subscribe
            assert (await session.list_tools()).tools
            assert (await session.list_resources()).resources
            assert (await session.list_prompts()).prompts
