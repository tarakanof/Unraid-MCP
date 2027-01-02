"""Published tool schemas are trimmed of pydantic boilerplate (#157)."""

import json

import pytest
import respx
from jsonschema import Draft202012Validator
from mcp.client import Client

from unraid_mcp import tools as tools_pkg
from unraid_mcp.server import build_server
from unraid_mcp.tools._schema import (
    publish_input_schema,
    trim_description,
    trim_output_schema,
)

URL = "https://tower.local/graphql"
ALL_FLAGS = {"allow_mutations": True, "allow_dangerous": True, "allow_raw_query": True}

# Absolute caps on what tools/list (read-only) publishes, in total and per tool
# (the total is ~26,000 as of mcp 2.4.1; the root additionalProperties:false of #162
# is excluded). Not a ratio to the untrimmed size: that baseline moves with the SDK
# (mcp 2.4 drops auto titles itself) and with Python (3.13 dedents docstrings, #205).
MAX_TOTAL_CHARS = 27_500
# Budget the new watch input and typed findings separately, preserving the
# existing catalog's limit. Watch measured 2,635 characters with mcp 2.4.1.
MAX_WATCH_CHARS = 2900
MAX_TOOL_CHARS = 5_500
# Descriptions say what a tool returns and how to call it; server internals
# (verdict rules, fallbacks, truncation mechanics) live in docs/. Tools marked
# anthropic/alwaysLoad load in every Claude Code session, so they get a tighter cap.
MAX_DESCRIPTION_CHARS = 600
MAX_ALWAYS_LOADED_DESCRIPTION_CHARS = 400


async def _tools(settings):
    with respx.mock:
        respx.post(URL).respond(200, json={"data": {}})
        async with Client(build_server(settings), raise_exceptions=True) as session:
            return (await session.list_tools()).tools


def _size(tool):
    # Measured like #157: json.dumps(tool.model_dump(exclude_none=True, by_alias=True)).
    dumped = tool.model_dump(exclude_none=True, by_alias=True)
    dumped.get("inputSchema", {}).pop("additionalProperties", None)
    return len(json.dumps(dumped))


def _subschemas(node, key=None, is_model=True):
    """Yield (schema, property-or-def name, is_model) for every schema node."""
    if not isinstance(node, dict):
        return
    yield node, key, is_model
    for kw in ("items", "additionalProperties", "not"):
        yield from _subschemas(node.get(kw), None, False)
    for kw in ("anyOf", "oneOf", "allOf", "prefixItems"):
        for sub in node.get(kw) or []:
            yield from _subschemas(sub, None, False)
    for name, sub in (node.get("properties") or {}).items():
        yield from _subschemas(sub, name, False)
    for name, sub in (node.get("$defs") or {}).items():
        yield from _subschemas(sub, name, True)


def _schemas(tools):
    for tool in tools:
        yield tool.name, "input", tool.input_schema
        if tool.output_schema is not None:
            yield tool.name, "output", tool.output_schema


async def test_no_published_schema_has_an_auto_title(settings_factory):
    tools = await _tools(settings_factory(**ALL_FLAGS))
    for name, kind, schema in _schemas(tools):
        for node, key, is_model in _subschemas(schema):
            title = node.get("title")
            if title is None:
                continue
            assert key is not None, (name, kind, title)
            assert title != key.replace("_", " ").title(), (name, kind, key)
            if is_model:
                assert title != key, (name, kind, key)


async def test_published_schemas_are_valid_draft_2020_12(settings_factory):
    tools = await _tools(settings_factory(**ALL_FLAGS))
    for name, kind, schema in _schemas(tools):
        try:
            Draft202012Validator.check_schema(schema)
        except Exception as exc:  # pragma: no cover - message only
            pytest.fail(f"{name} {kind}Schema: {exc}")


async def test_trimming_shrinks_read_only_tools_list(settings_factory, monkeypatch):
    sizes = {t.name: _size(t) for t in await _tools(settings_factory())}
    trimmed = sum(sizes.values())
    monkeypatch.setattr(tools_pkg, "trim_published_tool", lambda tool: None)
    untrimmed = sum(_size(t) for t in await _tools(settings_factory()))
    assert trimmed < untrimmed, (trimmed, untrimmed)
    assert sizes.pop("get_watch_status") <= MAX_WATCH_CHARS
    assert sum(sizes.values()) <= MAX_TOTAL_CHARS, (trimmed, untrimmed)


async def test_no_tool_exceeds_size_cap(settings_factory):
    for tool in await _tools(settings_factory(**ALL_FLAGS)):
        assert _size(tool) <= MAX_TOOL_CHARS, (tool.name, _size(tool))


async def test_descriptions_stay_short(settings_factory):
    for tool in await _tools(settings_factory(**ALL_FLAGS)):
        cap = MAX_DESCRIPTION_CHARS
        if (tool.meta or {}).get("anthropic/alwaysLoad"):
            cap = MAX_ALWAYS_LOADED_DESCRIPTION_CHARS
        assert len(tool.description or "") <= cap, (tool.name, len(tool.description or ""))


async def test_size_is_one_shared_def(settings_factory):
    tools = await _tools(settings_factory())
    for tool in tools:
        schema = tool.output_schema or {}
        text = json.dumps(schema)
        if '"human": {' not in text:
            continue
        # Size is defined once under $defs and referenced everywhere else.
        assert text.count('"human": {') == 1, tool.name
        assert "human" in schema["$defs"]["Size"]["properties"], tool.name


def test_descriptions_are_trimmed_docstrings(settings_factory):
    for tool in tools_pkg.build_tools(settings_factory(**ALL_FLAGS)):
        if tool.fn.__doc__:
            assert tool.description == trim_description(tool.fn.__doc__), tool.name
        # Idempotent: the source margin and hard wraps are already gone.
        assert trim_description(tool.description) == tool.description, tool.name
        assert not tool.description.startswith(" "), tool.name


def test_trim_strips_only_class_name_titles_and_keeps_data():
    schema = {
        "title": "HealthSummary",
        "type": "object",
        "properties": {
            "title": {"type": "string", "default": "Title"},
            "custom": {"title": "Something else", "type": "string"},
            "level": {"enum": ["title"], "type": "string"},
        },
        "required": ["title"],
        "$defs": {
            "Size": {"title": "Size", "type": "object", "properties": {}},
            "Item": {"title": "SpecialItem", "type": "object"},
        },
    }
    trimmed = trim_output_schema(schema, model_name="HealthSummary")
    assert "title" not in trimmed
    assert trimmed["properties"] == schema["properties"]
    assert trimmed["required"] == ["title"]
    assert trimmed["$defs"]["Size"] == {"type": "object", "properties": {}}
    assert trimmed["$defs"]["Item"]["title"] == "SpecialItem"
    assert schema["$defs"]["Size"]["title"] == "Size"  # not mutated
    # A root title that is not the model's name survives.
    assert trim_output_schema(schema)["title"] == "HealthSummary"


@pytest.mark.parametrize(
    "prop,expected",
    [
        ({"anyOf": [{"type": "string"}, {"type": "null"}]}, {"type": ["string", "null"]}),
        (
            {"anyOf": [{"type": "integer"}, {"type": "number"}, {"type": "null"}]},
            {"type": ["number", "null"]},
        ),
        (
            {"anyOf": [{"enum": ["a", "b"], "type": "string"}, {"type": "null"}]},
            {"enum": ["a", "b", None], "type": ["string", "null"]},
        ),
        (
            {"anyOf": [{"enum": ["a", None], "type": "string"}, {"type": "null"}]},
            {"enum": ["a", None], "type": ["string", "null"]},
        ),
        (
            {"anyOf": [{"minimum": 1, "type": "integer"}, {"type": "null"}], "default": None},
            {"minimum": 1, "type": ["integer", "null"], "default": None},
        ),
        (
            {"anyOf": [{"$ref": "#/$defs/X"}, {"type": "null"}]},
            {"anyOf": [{"$ref": "#/$defs/X"}, {"type": "null"}]},
        ),
        (
            {"anyOf": [{"type": "object", "allOf": [{"$ref": "#/$defs/X"}]}, {"type": "null"}]},
            None,
        ),
        ({"anyOf": [{"type": "string", "not": {"type": "null"}}, {"type": "null"}]}, None),
        ({"anyOf": [{"type": "string"}, {"type": "null"}], "type": "object"}, None),
        ({"anyOf": [{"type": "string", "allOf": [{"type": "string"}]}, {"type": "null"}]}, None),
        ({"anyOf": [{"type": "string", "const": "a"}, {"type": "null"}]}, None),
        ({"type": "array", "items": {}}, {"type": "array"}),
        ({"type": "object", "additionalProperties": True}, {"type": "object"}),
        (
            {"type": "object", "additionalProperties": False},
            {"type": "object", "additionalProperties": False},
        ),
    ],
)
def test_output_trim_is_equivalent(prop, expected):
    """``expected=None`` means the node must be left unchanged."""
    schema = {
        "type": "object",
        "properties": {"p": prop},
        "$defs": {"X": {"type": "object", "required": ["k"]}},
    }
    trimmed = trim_output_schema(schema)
    assert trimmed["properties"]["p"] == (prop if expected is None else expected)
    validator = Draft202012Validator(trimmed)
    original = Draft202012Validator(schema)
    for value in (None, "a", "b", "c", 0, 1, 1.5, [], [1], {}, {"k": 1}):
        doc = {"p": value}
        assert validator.is_valid(doc) == original.is_valid(doc), value


def test_published_input_schema_is_closed_and_otherwise_unchanged():
    schema = {
        "type": "object",
        "properties": {"since": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
    }
    assert publish_input_schema(schema) == {**schema, "additionalProperties": False}


def test_trim_description_unwraps_prose_only():
    doc = """First line
        wrapped here.

        Second paragraph
        - item one
        - item two
          continued

        Example:
        ```json
        {"a": 1,
         "b": 2}
        ```
        | col | val |
        |-----|-----|
        | x   | 1   |
        Trailing prose
        after table.
        """
    assert trim_description(doc) == (
        "First line wrapped here.\n"
        "\n"
        "Second paragraph\n"
        "- item one\n"
        "- item two\n"
        "  continued\n"
        "\n"
        "Example:\n"
        "```json\n"
        '{"a": 1,\n'
        ' "b": 2}\n'
        "```\n"
        "| col | val |\n"
        "|-----|-----|\n"
        "| x   | 1   |\n"
        "Trailing prose after table."
    )
