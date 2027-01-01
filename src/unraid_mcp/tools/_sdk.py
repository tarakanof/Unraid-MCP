"""The one place the tool layer touches the SDK's tool internals.

:class:`ToolCollector` builds the SDK's ``Tool`` objects itself and
``build_server`` hands the finished list to ``MCPServer(tools=...)``, so
nothing reads the server's private ``_tool_manager``.

No underscore-prefixed SDK name is used, but ``Tool`` and ``FuncMetadata`` are
only lightly documented (the v2 migration guide lists them under "Tool
internals"). What this module assumes about them, checked by
``tests/test_sdk_adapter.py``:

- ``MCPServer(tools=...)`` serves the given ``Tool`` objects, in list order.
- ``Tool`` fields are assignable and read per request; ``Tool.output_schema``
  mirrors ``fn_metadata.output_schema``, cached on first access (so set the
  latter before the server lists tools).
- Every call validates through ``FuncMetadata.validate_arguments`` before any
  resolver or tool body runs, and converts through
  ``FuncMetadata.convert_result``.
- Structured read hooks replace SDK text. The output model is fixed after
  registration and accepts a Pydantic TypeAdapter directly (our TypedDicts
  use typing_extensions on every supported Python version).
- A ``FuncMetadata`` rebuilt from its public fields behaves like the original.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import cached_property
from typing import Any, TypeVar

from mcp.server.mcpserver.tools import Tool
from mcp.server.mcpserver.utilities.func_metadata import FuncMetadata
from mcp.types import CallToolResult, InputRequiredResult
from pydantic import BaseModel, Field, TypeAdapter

__all__ = [
    "ArgumentsHook",
    "ResultHook",
    "Tool",
    "ToolCollector",
    "argument_model",
    "install_hooks",
    "is_read_only",
    "output_model_name",
    "output_schema_of",
    "publish",
]

_Fn = TypeVar("_Fn", bound=Callable[..., Any])

_Validate = Callable[[dict[str, Any]], dict[str, Any]]
# ``hook(arguments, validate)``: returns ``validate(arguments)`` or raises
# pydantic's ``ValidationError``.
ArgumentsHook = Callable[[dict[str, Any], _Validate], dict[str, Any]]
# ``hook(result, wrap_output=...)``: returns the result to send.
ResultHook = Callable[..., CallToolResult]


class ToolCollector:
    """Collects tools through the same ``@mcp.tool(...)`` decorator as ``MCPServer``."""

    def __init__(self) -> None:
        self._by_name: dict[str, Tool] = {}

    def tool(self, **options: Any) -> Callable[[_Fn], _Fn]:
        """Register a function; ``options`` are those of ``MCPServer.tool``."""

        def decorator(fn: _Fn) -> _Fn:
            tool = Tool.from_function(fn, **options)
            if tool.name in self._by_name:
                raise ValueError(f"Tool registered twice: {tool.name}")
            self._by_name[tool.name] = tool
            return fn

        return decorator

    @property
    def tools(self) -> list[Tool]:
        return list(self._by_name.values())


class _HookedMetadata(FuncMetadata):
    """``FuncMetadata`` with a hook around each of its two per-call steps.

    The hooks may close over secrets, so they stay out of ``repr`` and dumps.
    """

    arguments_hook: ArgumentsHook = Field(repr=False, exclude=True)
    result_hook: ResultHook | None = Field(default=None, repr=False, exclude=True)

    def validate_arguments(self, arguments_to_validate: dict[str, Any]) -> dict[str, Any]:
        return self.arguments_hook(arguments_to_validate, super().validate_arguments)

    @cached_property
    def read_adapter(self) -> TypeAdapter[Any]:
        return TypeAdapter(self.output_model)

    def convert_result(self, result: Any) -> CallToolResult | InputRequiredResult:
        # Mirror SDK validation and alias serialization without building
        # per-item text blocks that the compact read hook would discard.
        if (
            self.result_hook is not None
            and self.output_schema is not None
            and self.output_model is not None
            and isinstance(result, (list, dict))
        ):
            payload = {"result": result} if self.wrap_output else result
            adapter = self.read_adapter
            validated = adapter.validate_python(payload, by_alias=True, by_name=True)
            structured = (
                validated.model_dump(mode="json", by_alias=True)
                if isinstance(validated, BaseModel)
                else adapter.dump_python(validated, mode="json", by_alias=True)
            )
            converted = CallToolResult(content=[], structured_content=structured)
        else:
            converted = super().convert_result(result)
        if self.result_hook is None or isinstance(converted, InputRequiredResult):
            return converted
        return self.result_hook(converted, wrap_output=self.wrap_output)


def install_hooks(
    tool: Tool, *, arguments: ArgumentsHook, result: ResultHook | None = None
) -> None:
    """Route the tool's argument validation and result conversion through hooks."""
    meta = tool.fn_metadata
    tool.fn_metadata = _HookedMetadata(
        **{name: getattr(meta, name) for name in FuncMetadata.model_fields},
        arguments_hook=arguments,
        result_hook=result,
    )


def is_read_only(tool: Tool) -> bool:
    return bool(tool.annotations and tool.annotations.read_only_hint)


def argument_model(tool: Tool) -> type[BaseModel]:
    """The pydantic model the SDK validates the tool's arguments against."""
    return tool.fn_metadata.arg_model


def output_model_name(tool: Tool) -> str | None:
    """Name of the declared output model, which pydantic titles the schema with."""
    return getattr(tool.fn_metadata.output_model, "__name__", None)


def output_schema_of(tool: Tool) -> dict[str, Any] | None:
    """The output schema, without filling the ``Tool.output_schema`` cache."""
    return tool.fn_metadata.output_schema


def publish(
    tool: Tool,
    *,
    description: str,
    input_schema: dict[str, Any],
    output_schema: dict[str, Any] | None,
) -> None:
    """Replace what ``tools/list`` shows; validation keeps using the models."""
    tool.description = description
    tool.parameters = input_schema
    tool.fn_metadata.output_schema = output_schema
