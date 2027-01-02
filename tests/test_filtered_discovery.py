"""Instructions and the triage prompt must only name tools that are published (#237)."""

from __future__ import annotations

import asyncio
import re

import httpx
import pytest
import respx
from mcp.client import Client
from mcp.shared.exceptions import MCPError

from tests.conftest import URL, make_settings
from unraid_mcp.server import INSTRUCTIONS, build_server
from unraid_mcp.tools import tool_catalog

CATALOG = set(tool_catalog(make_settings()))
ALL_TIERS = {"allow_mutations": True, "allow_dangerous": True, "allow_raw_query": True}
RESOURCES = {"unraid://health", "unraid://system-info"}


@pytest.fixture(autouse=True)
def api():
    with respx.mock(assert_all_called=False) as router:
        yield router.post(URL).mock(return_value=httpx.Response(500))


def _discover(**settings):
    """(instructions, tool names, prompts, triage text or None, resource URIs)."""

    async def go():
        async with Client(build_server(make_settings(**settings))) as session:
            tools = {t.name for t in (await session.list_tools()).tools}
            prompts = (await session.list_prompts()).prompts
            text = None
            if prompts:
                got = await session.get_prompt("triage", {"focus": "disks"})
                text = got.messages[0].content.text
            else:
                with pytest.raises(MCPError):
                    await session.get_prompt("triage", {})
            resources = {str(r.uri) for r in (await session.list_resources()).resources}
            return session.instructions, tools, prompts, text, resources

    return asyncio.run(go())


def _named(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_]+", text)) & CATALOG


def _assert_only_enabled(instructions, tools, prompts, text, resources):
    assert _named(instructions) <= tools
    assert "*" not in instructions
    for prompt in prompts:
        assert _named(prompt.description) <= tools
    if text is not None:
        assert _named(text) <= tools
    assert resources == RESOURCES


def test_unrestricted_keeps_the_full_guidance():
    instructions, _, prompts, text, resources = _discover()
    assert instructions == INSTRUCTIONS
    assert [p.name for p in prompts] == ["triage"]
    assert "Call `get_health_summary` first" in text
    assert "disks" in text
    assert resources == RESOURCES


def test_shares_only_has_no_triage():
    found = _discover(tools="list_shares")
    instructions, tools, prompts, _, _ = found
    _assert_only_enabled(*found)
    assert tools == {"list_shares"}
    assert _named(instructions) == {"list_shares"}
    assert "confirm" not in instructions
    assert prompts == []


def test_partial_triage_names_only_what_is_enabled():
    found = _discover(tools="list_disks,list_notifications,read_log_file")
    instructions, _, _, text, _ = found
    _assert_only_enabled(*found)
    assert {"list_disks", "list_notifications"} <= _named(text)
    assert "read_log_file" not in text  # no way to get a path
    assert "unraid://health" in text
    assert "what you could not check" in text
    assert "path from the user" in instructions


def test_partial_triage_with_the_summary_starts_there():
    found = _discover(tools="get_health_summary,get_disk")
    _assert_only_enabled(*found)
    assert "Call `get_health_summary` first" in found[3]
    assert "degraded" in found[3]


@pytest.mark.parametrize("source", ["get_health_summary", "get_array_status"])
def test_triage_skips_get_disk_without_an_id_source(source):
    found = _discover(tools=f"{source},get_disk")
    _assert_only_enabled(*found)
    assert "get_disk" not in found[3]


def test_triage_offers_get_disk_after_list_disks():
    assert "`get_disk`" in _discover(tools="list_disks,get_disk")[3]


def test_get_disk_alone_gets_no_triage():
    found = _discover(tools="get_disk")
    _assert_only_enabled(*found)
    assert found[2] == []


def test_zero_tools():
    # A listed tool whose tier is off leaves the catalog empty.
    found = _discover(tools="update_docker_container")
    instructions, tools, prompts, _, _ = found
    _assert_only_enabled(*found)
    assert tools == set()
    assert prompts == []
    assert "No tools are enabled" in instructions
    assert "confirm" not in instructions


@pytest.mark.parametrize("name", sorted(CATALOG))
def test_any_single_tool_catalog_is_consistent(name):
    _assert_only_enabled(*_discover(tools=name, **ALL_TIERS))


def test_listing_every_tool_stays_concise():
    found = _discover(tools=",".join(CATALOG), **ALL_TIERS)
    _assert_only_enabled(*found)
    assert found[1] == CATALOG - {"get_storage_history", "recover_container"}
    assert "confirm=true" in found[0]
    # Claude Code truncates server instructions at 2 KB.
    assert len(found[0].encode()) <= 2048


@pytest.mark.parametrize("array_enabled", [False, True])
def test_filtered_disk_guidance_warns_before_smart_queries(array_enabled):
    tools = "list_disks,get_disk" + (",get_array_status" if array_enabled else "")
    instructions, _, _, triage, _ = _discover(tools=tools)
    for text in (instructions, triage):
        assert "wake all drives" in text
        assert ("get_array_status" in text) is array_enabled
