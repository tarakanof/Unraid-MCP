"""Only literal JSON booleans approve a mutation or flip a write switch (#235)."""

import httpx
import pytest
import respx
from mcp.client import Client
from mcp.types import ElicitResult

from unraid_mcp.server import build_server

from .test_confirmation import DESTRUCTIVE_CALLS, OK_DATA, URL, error_text

# Includes the strings pydantic's lax mode (or the SDK's JSON pre-parsing) accepts.
NOT_BOOLEANS = ["yes", "true", "false", "1", "null", "[true]", 1, 0, 1.0, None, [], [True], {}]

# One valid argument set per non-destructive mutating tool.
OTHER_CALLS = [
    ("start_array", {}),
    ("parity_check_control", {"action": "pause"}),
    ("docker_container_power", {"container_id": "container1", "action": "start"}),
    ("refresh_docker_digests", {}),
    ("set_docker_autostart", {"entries": [{"id": "container1", "auto_start": True}]}),
    ("vm_power", {"vm_id": "vm1", "action": "start"}),
    ("notification_archive", {"notification_id": "note1", "action": "archive"}),
    ("notification_archive_bulk", {"ids": ["note1"], "action": "archive"}),
    ("unarchive_all_notifications", {}),
    (
        "create_notification",
        {"title": "t", "subject": "s", "description": "d", "importance": "INFO"},
    ),
]
# First occurrence per tool is enough here.
CALLS = list(dict([*DESTRUCTIVE_CALLS, *OTHER_CALLS][::-1]).items())


def _server(settings_factory):
    return build_server(
        settings_factory(
            allow_mutations=True,
            allow_dangerous=True,
            # These tests make hundreds of calls; the budgets are tested elsewhere.
            calls_per_minute=10_000,
            mutations_per_minute=10_000,
        )
    )


async def _accept(context, params):
    return ElicitResult(action="accept", content={"proceed": True})


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_non_boolean_arguments_make_no_request(settings_factory, mode):
    async def elicit(context, params):
        pytest.fail("invalid input must be rejected before the approval form")

    with respx.mock:
        respx.post(URL).mock(return_value=httpx.Response(200, json={"data": OK_DATA}))
        async with Client(
            _server(settings_factory), mode=mode, elicitation_callback=elicit
        ) as client:
            respx.calls.clear()
            tools = {t.name: t for t in (await client.list_tools()).tools}
            mutating = {n for n, t in tools.items() if not t.annotations.read_only_hint}
            assert mutating == {name for name, _ in CALLS}
            for name, args in CALLS:
                props = tools[name].input_schema["properties"]
                switches = [k for k, v in props.items() if v.get("type") == "boolean"]
                assert "confirm" in switches, name
                for switch in switches:
                    for value in NOT_BOOLEANS:
                        call = {**args, "confirm": True, switch: value}
                        text = error_text(await client.call_tool(name, call))
                        assert "literal boolean" in text, (name, switch, value, text)
                for extra in ({}, {"confirm": False}):
                    text = error_text(await client.call_tool(name, {**args, **extra}))
                    assert "confirm=true" in text, (name, extra, text)
            assert len(respx.calls) == 0


@pytest.mark.parametrize("value", [True, False])
async def test_boolean_write_switch_is_sent_as_given(settings_factory, value):
    with respx.mock:
        route = respx.post(URL).mock(
            return_value=httpx.Response(200, json={"data": {"parityCheck": {"start": True}}})
        )
        async with Client(_server(settings_factory)) as client:
            route.calls.clear()
            result = await client.call_tool(
                "start_parity_check", {"confirm": True, "correct": value}
            )
            assert not result.is_error
            assert route.call_count == 1
            assert f'"correct":{str(value).lower()}' in route.calls[0].request.content.decode()


@pytest.mark.parametrize("value", ["yes", 1])
async def test_autostart_entry_switch_is_strict(settings_factory, value):
    with respx.mock:
        route = respx.post(URL).mock(return_value=httpx.Response(200, json={"data": OK_DATA}))
        async with Client(_server(settings_factory)) as client:
            route.calls.clear()
            entries = [{"id": "container1", "auto_start": value}]
            result = await client.call_tool(
                "set_docker_autostart", {"confirm": True, "entries": entries}
            )
            assert "must be a boolean" in error_text(result)
            assert route.call_count == 0


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("proceed", ["yes", "true", 1, 1.0, "false", 0])
async def test_non_boolean_approval_makes_no_request(settings_factory, mode, proceed):
    async def elicit(context, params):
        return ElicitResult(action="accept", content={"proceed": proceed})

    with respx.mock:
        respx.post(URL).mock(return_value=httpx.Response(200, json={"data": OK_DATA}))
        async with Client(
            _server(settings_factory), mode=mode, elicitation_callback=elicit
        ) as client:
            respx.calls.clear()
            assert (await client.call_tool("stop_array", {"confirm": True})).is_error
            assert len(respx.calls) == 0


async def test_read_tool_booleans_stay_lax_and_schema_stays_boolean(settings_factory):
    with respx.mock:
        respx.post(URL).mock(return_value=httpx.Response(200, json={"data": {}}))
        async with Client(_server(settings_factory), elicitation_callback=_accept) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            schema = tools["get_docker_container"].input_schema
            assert schema["properties"]["include_sizes"]["type"] == "boolean"
            result = await client.call_tool(
                "get_docker_container", {"identifier": "x", "include_sizes": "yes"}
            )
            assert "No Docker container matching 'x'" in error_text(result)
