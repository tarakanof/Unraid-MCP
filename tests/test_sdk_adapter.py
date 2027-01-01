"""The SDK behaviour ``tools/_sdk.py`` relies on (#239).

If one of these fails after an ``mcp`` upgrade, fix the adapter, not the callers.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated

import pytest
from mcp.client import Client
from mcp.server.mcpserver import Elicit, MCPServer, Resolve
from mcp.types import CallToolResult, ElicitResult, TextContent, ToolAnnotations
from pydantic import BaseModel, ValidationError

import unraid_mcp
from tests.conftest import make_settings
from unraid_mcp.tools import build_tools
from unraid_mcp.tools._sdk import ToolCollector, install_hooks, is_read_only, publish

MODES = pytest.mark.parametrize("mode", ["auto", "legacy"])


def _passthrough(arguments, validate):
    return validate(arguments)


def _collect(*fns, **options):
    collector = ToolCollector()
    for fn in fns:
        collector.tool(**options)(fn)
    return collector.tools


def test_source_uses_no_private_server_attributes():
    root = Path(unraid_mcp.__file__).parent
    private = re.compile(r"_(tool|resource|prompt)_manager\._|\._(tool|resource|prompt)_manager")
    metadata = re.compile(r"\.fn_metadata\b|\bFuncMetadata\(")
    for path in root.rglob("*.py"):
        text = path.read_text()
        assert not private.search(text), path.name
        if path.name != "_sdk.py":
            assert not metadata.search(text), path.name


@MODES
async def test_server_serves_given_tools_in_list_order(mode):
    def zeta() -> int:
        return 1

    def alpha() -> int:
        return 2

    server = MCPServer("t", tools=_collect(zeta, alpha))
    async with Client(server, mode=mode) as client:
        assert [t.name for t in (await client.list_tools()).tools] == ["zeta", "alpha"]
        assert (await client.call_tool("alpha", {})).structured_content == {"result": 2}


async def test_collector_matches_the_server_decorator():
    options = {"title": "T", "annotations": ToolAnnotations(read_only_hint=True), "meta": {"k": 1}}

    def probe(a: int, b: str | None = None) -> dict[str, int]:
        """Doc."""
        return {"a": a}

    direct = MCPServer("direct")
    direct.tool(**options)(probe)
    assert await MCPServer("t", tools=_collect(probe, **options)).list_tools() == (
        await direct.list_tools()
    )


def test_collector_rejects_a_duplicate_name():
    def probe() -> int:
        return 1

    with pytest.raises(ValueError, match="probe"):
        _collect(probe, probe)


@MODES
async def test_published_metadata_reaches_the_wire(mode):
    def probe(a: int) -> dict[str, int]:
        return {"a": a}

    (tool,) = _collect(probe)
    install_hooks(tool, arguments=_passthrough)
    shown = {"type": "object", "description": "shown"}
    publish(tool, description="new", input_schema=shown, output_schema=shown)
    async with Client(MCPServer("t", tools=[tool]), mode=mode) as client:
        (seen,) = (await client.list_tools()).tools
        assert (seen.description, seen.input_schema, seen.output_schema) == ("new", shown, shown)
        # Validation still follows the function's own models.
        assert (await client.call_tool("probe", {"a": "x"})).is_error
        assert (await client.call_tool("probe", {"a": 1})).structured_content == {"a": 1}


class _Answer(BaseModel):
    ok: bool


# Module level: the SDK evaluates a tool's annotations in module scope.
log: list[str] = []


def ask(a: int) -> Elicit[_Answer]:
    log.append("resolver")
    return Elicit("sure?", _Answer)


@MODES
async def test_hooks_wrap_every_call_and_run_before_resolvers(mode):
    log.clear()

    def probe(a: int, answer: Annotated[_Answer, Resolve(ask)]) -> list[int]:
        log.append("body")
        return [a]

    def arguments(args, validate):
        log.append("arguments")
        if args.get("a") == 13:
            raise ValueError("refused")
        return validate(args)

    def result(converted, *, wrap_output):
        log.append("result")
        assert wrap_output is True
        assert converted.structured_content == {"result": [1]}
        return converted.model_copy(update={"content": [TextContent(type="text", text="swapped")]})

    async def accept(context, params):
        return ElicitResult(action="accept", content={"ok": True})

    (tool,) = _collect(probe)
    install_hooks(tool, arguments=arguments, result=result)
    server = MCPServer("t", tools=[tool])
    async with Client(server, mode=mode, elicitation_callback=accept) as client:
        assert (await client.call_tool("probe", {"a": 13})).is_error
        assert log == ["arguments"]
        log.clear()
        done = await client.call_tool("probe", {"a": 1})
    assert isinstance(done, CallToolResult)
    assert done.content[0].text == "swapped"
    # The elicitation round trip may replay the earlier steps, never the last two.
    assert log[:2] == ["arguments", "resolver"]
    assert log[-2:] == ["body", "result"]
    assert log.count("body") == log.count("result") == 1


def test_every_served_tool_is_guarded_and_hides_secrets():
    secret = "s" * 40
    tools = build_tools(
        make_settings(
            api_key=secret,
            bearer_token=secret + "-bearer",
            allow_mutations=True,
            allow_dangerous=True,
            allow_raw_query=True,
        )
    )
    assert {is_read_only(t) for t in tools} == {True, False}
    for tool in tools:
        with pytest.raises(ValueError, match="Unknown argument") as caught:
            tool.fn_metadata.validate_arguments({secret: 1})
        assert secret not in str(caught.value), tool.name
        assert secret not in repr(tool), tool.name
        assert "hook" not in repr(tool.fn_metadata), tool.name


def test_structured_list_validates_without_building_sdk_text(monkeypatch):
    from mcp.server.mcpserver.utilities import func_metadata

    meta = next(
        t for t in build_tools(make_settings()) if t.name == "list_docker_containers"
    ).fn_metadata
    monkeypatch.setattr(
        func_metadata, "_convert_to_content", lambda _: pytest.fail("redundant text")
    )
    assert meta.convert_result([None]).content[0].text == "[null]"
    with pytest.raises(ValidationError):
        meta.convert_result([{"id": "missing required fields"}])
