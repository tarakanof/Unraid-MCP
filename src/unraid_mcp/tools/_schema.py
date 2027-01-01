"""Argument validation and the tool metadata published in ``tools/list``.

pydantic titles every model schema with its class name (``"HealthSummary"``,
each ``$defs`` entry) and writes nullable fields as
``anyOf: [{"type": X}, {"type": "null"}]``. Tool descriptions keep the
docstring's source indentation and hard wraps. Clients without tool search
load all of it up front, so :func:`trim_published_tool` strips it once, at
registration. The SDK already leaves out field, argument-model and
result-wrapper titles (since 2.4); ``tests/test_schema_trim.py`` fails if they
come back.

Trimming changes only the *published* metadata: the SDK validates arguments and
results against its pydantic models, not these dicts. Clients that validate
``structuredContent`` against the published ``outputSchema`` see an equivalent
schema. Separately, :func:`argument_guard` rejects undeclared arguments, and
non-boolean values for the boolean arguments of mutating tools.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Callable, Iterable
from typing import Any

from pydantic import ValidationError
from pydantic_core import InitErrorDetails, PydanticCustomError

from ..logging import redact
from ._sdk import (
    ArgumentsHook,
    Tool,
    argument_model,
    is_read_only,
    output_model_name,
    output_schema_of,
    publish,
)

# Keywords whose value is one subschema / a list of subschemas / a name ->
# subschema map. Everything else (enum, default, const, required, ...) is data
# and is never rewritten, so a property literally named "title" survives.
# Not walked: dependentSchemas, propertyNames, unevaluated*, contentSchema
# (pydantic never emits them).
_SUBSCHEMA = ("items", "additionalProperties", "not", "contains", "if", "then", "else")
_SUBSCHEMA_LIST = ("anyOf", "oneOf", "allOf", "prefixItems")
_SUBSCHEMA_MAP = ("properties", "$defs", "patternProperties")

_NULL = {"type": "null"}

# Keywords that only constrain instances of their own ``type`` (or are pure
# annotations), so a ``null`` instance passes them. A nullable branch is folded
# into ``"type": [X, "null"]`` only if it uses nothing else: ``$ref``, ``const``,
# ``not``, ``allOf``/``anyOf``/``oneOf`` and ``if``/``then``/``else`` also apply
# to ``null`` and folding them would change what validates.
_TYPE_SCOPED = frozenset(
    {
        "type",
        "enum",
        "format",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "pattern",
        "items",
        "prefixItems",
        "minItems",
        "maxItems",
        "uniqueItems",
        "properties",
        "patternProperties",
        "required",
        "additionalProperties",
        "minProperties",
        "maxProperties",
        "title",
        "description",
        "default",
        "examples",
    }
)


def _collapse_nullable(node: dict[str, Any]) -> dict[str, Any]:
    """``anyOf: [{"type": X, ...}, {"type": "null"}]`` -> ``{"type": [X, "null"], ...}``.

    Only when every non-null branch is a string ``type`` plus type-scoped
    keywords (:data:`_TYPE_SCOPED`); anything else keeps the ``anyOf``.
    """
    branches = node.get("anyOf")
    if not isinstance(branches, list) or len(branches) < 2 or branches[-1] != _NULL:
        return node
    typed = branches[:-1]
    if not all(
        isinstance(b, dict) and isinstance(b.get("type"), str) and set(b) <= _TYPE_SCOPED
        for b in typed
    ):
        return node
    rest = {k: v for k, v in node.items() if k != "anyOf"}
    if "type" in rest:  # a sibling ``type`` would clobber the folded list
        return node
    # ``int | float | None``: several bare types fold into one list.
    if all(set(b) == {"type"} for b in typed):
        types = [b["type"] for b in typed]
        if "number" in types and "integer" in types:  # integers are numbers
            types.remove("integer")
        return {"type": [*types, "null"], **rest}
    # One typed branch with its own keywords (``minimum``, ``items``...). Those
    # keywords only constrain their own type, so ``null`` still validates.
    if len(typed) != 1 or set(typed[0]) & set(rest):
        return node
    only = typed[0]
    if "enum" in only and None not in only["enum"]:
        # ``Literal[...] | None``: null must join the enum too.
        only = {**only, "enum": [*only["enum"], None]}
    return {**only, "type": [only["type"], "null"], **rest}


def _walk(node: Any, *, auto_title: str | None = None) -> Any:
    """Trim one output schema node.

    ``auto_title`` is the title pydantic generates for it: the class name, for
    the root and for ``$defs`` entries. Any other title was set on purpose.
    """
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for kw, value in node.items():
        if kw in _SUBSCHEMA:
            out[kw] = _walk(value)
        elif kw in _SUBSCHEMA_LIST and isinstance(value, list):
            out[kw] = [_walk(v) for v in value]
        elif kw in _SUBSCHEMA_MAP and isinstance(value, dict):
            out[kw] = {
                name: _walk(v, auto_title=name if kw == "$defs" else None)
                for name, v in value.items()
            }
        else:
            out[kw] = value
    if auto_title is not None and out.get("title") == auto_title:
        del out["title"]
    # ``additionalProperties: true`` is the JSON Schema default.
    if out.get("additionalProperties") is True:
        del out["additionalProperties"]
    # ``items: {}`` (``list[Any]``) is the default too.
    if out.get("items") == {}:
        del out["items"]
    return _collapse_nullable(out)


_FENCE = re.compile(r"\s*(```|~~~)")
# Lines that always start a line of their own: list items and headings.
_STARTS_LINE = re.compile(r"[-*+]\s|\d+[.)]\s|#")


def trim_description(doc: str) -> str:
    """Dedent a docstring and unwrap its hard-wrapped prose.

    Consecutive prose lines join into one. Fenced code blocks stay verbatim;
    table rows (``|``), indented lines, blank lines, headings and list items
    keep their line breaks.
    """
    out: list[str] = []
    in_fence = joinable = False
    for line in inspect.cleandoc(doc).splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
            out.append(line)
            joinable = False
        elif in_fence or not line.strip() or line[0].isspace() or line.startswith("|"):
            out.append(line)
            joinable = False
        elif joinable and not _STARTS_LINE.match(line):
            out[-1] = f"{out[-1]} {line.strip()}"
        else:
            out.append(line)
            joinable = not line.startswith("#")
    return "\n".join(out)


def publish_input_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Declare the input schema closed (the spec's recommendation).

    :func:`argument_guard` enforces it. Nullable ``anyOf`` wrappers stay: some
    hosts' function-calling validators reject ``"type": [...]`` arrays in
    parameter schemas.
    """
    return {**schema, "additionalProperties": False}


def trim_output_schema(schema: dict[str, Any], *, model_name: str | None = None) -> dict[str, Any]:
    """Return an equivalent, smaller copy of a tool output schema.

    ``model_name`` is the declared output model's, dropped as the root title.
    """
    return _walk(schema, auto_title=model_name)


def argument_guard(tool: Tool, secrets: Iterable[str | None] = ()) -> ArgumentsHook:
    """Build the hook that rejects arguments ``tool`` does not declare (security step).

    The SDK's argument models ignore extras by default, so a misspelled
    parameter would be dropped silently and the tool would run with defaults.
    Tools not annotated read-only also require literal JSON booleans for their
    ``bool`` arguments (``confirm`` and the write switches), so ``"yes"`` or
    ``1`` can't become an approval; read tools keep pydantic's lax coercion.

    The hook fails before any resolver or tool body (and so any HTTP request)
    runs. SDK validation runs before ``_base.guarded``, so its errors are
    rebuilt here without pydantic's ``input_value=...`` echo, and configured
    ``secrets`` are redacted from argument names and messages.
    """
    model = argument_model(tool)
    secrets = tuple(secrets)
    fields = set(model.model_fields)
    fields |= {f.alias for f in model.model_fields.values() if f.alias}
    allowed = ", ".join(sorted(model.model_fields)) or "none"
    bools = (
        set()
        if is_read_only(tool)
        else {f.alias or name for name, f in model.model_fields.items() if f.annotation is bool}
    )

    def _clean(errors: list[tuple[tuple[str, ...], str]]) -> ValidationError:
        # A custom error type keeps pydantic from echoing ``input_value`` of the
        # rejected argument; names and messages are redacted.
        details = [
            InitErrorDetails(
                type=PydanticCustomError(
                    "invalid_argument", redact(msg, secrets).replace("{", "(")
                ),
                loc=tuple(redact(p, secrets) for p in loc),
                input=None,
            )
            for loc, msg in errors
        ]
        return ValidationError.from_exception_data(model.__name__, details)

    def guard(
        arguments: dict[str, Any], validate: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> dict[str, Any]:
        extra = sorted(str(k) for k in arguments if k not in fields)
        if extra:
            msg = f"Unknown argument. Allowed: {allowed}."
            raise _clean([((k,), msg) for k in extra])
        invalid = sorted(k for k in bools & arguments.keys() if type(arguments[k]) is not bool)
        if invalid:
            msg = "Input should be a literal boolean: true or false."
            raise _clean([((k,), msg) for k in invalid])
        try:
            return validate(arguments)
        except ValidationError as exc:
            raise _clean(
                [
                    (tuple(str(p) for p in e["loc"]), e["msg"])
                    for e in exc.errors(
                        include_url=False, include_input=False, include_context=False
                    )
                ]
            ) from None

    return guard


def trim_published_tool(tool: Tool) -> None:
    """Trim the description and schemas ``tools/list`` shows for ``tool``."""
    output_schema = output_schema_of(tool)
    publish(
        tool,
        description=trim_description(tool.description),
        input_schema=publish_input_schema(tool.parameters),
        output_schema=output_schema
        and trim_output_schema(output_schema, model_name=output_model_name(tool)),
    )
