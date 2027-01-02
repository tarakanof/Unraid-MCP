"""MCP tool registration.

Core read tools are always registered. History needs a configured store.
Recovery has its own restricted catalog. Mutating tools are registered only when
``settings.allow_mutations`` is true; high-blast-radius "dangerous" mutations
(array topology, container removal) additionally require ``allow_dangerous`` —
enabling ``allow_dangerous`` without ``allow_mutations`` unlocks nothing. The
read-only raw GraphQL passthrough registers only when ``settings.allow_raw_query``
is true. This keeps the default surface area strictly read-only.

``UNRAID_MCP_TOOLS`` then narrows whatever those flags registered to the listed
names. It covers every tier but never enables one.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..errors import UnraidConfigError
from ..logging import get_logger
from ..oauth import DANGEROUS_SCOPE, RAW_SCOPE, READ_SCOPE, WRITE_SCOPE
from . import array, docker, history, misc, notifications, recovery, shares, system, vm, watch
from ._base import compact_result_hook
from ._schema import argument_guard, trim_published_tool
from ._sdk import Tool, ToolCollector, install_hooks, is_read_only

if TYPE_CHECKING:
    from ..config import Settings

log = get_logger(__name__)

_MODULES = (system, array, docker, vm, shares, notifications, misc, watch)

Registrar = Callable[[ToolCollector, "Settings"], None]


@dataclass(frozen=True)
class _Tier:
    """One permission tier: when it registers, what an operator must set, and the
    scopes an OAuth caller needs (all of them) to see and call its tools."""

    needs: str
    scopes: tuple[str, ...]
    enabled: Callable[[Settings], bool]
    registrars: tuple[Registrar, ...]


def _registrars(attr: str) -> tuple[Registrar, ...]:
    return tuple(getattr(m, attr) for m in _MODULES if hasattr(m, attr))


_TIERS = (
    _Tier("nothing", (READ_SCOPE,), lambda _: True, _registrars("register")),
    _Tier(
        "UNRAID_MCP_HISTORY_PATH",
        (READ_SCOPE,),
        lambda s: s.history_path is not None,
        (history.register,),
    ),
    _Tier(
        "UNRAID_MCP_ALLOW_MUTATIONS=true, UNRAID_MCP_RECOVERY_CONTAINERS, "
        "UNRAID_MCP_RECOVERY_DB and recover_container in UNRAID_MCP_TOOLS",
        (READ_SCOPE, WRITE_SCOPE),
        lambda s: (
            s.allow_mutations
            and bool(s.recovery_containers)
            and s.recovery_db is not None
            and "recover_container" in (s.allowed_tools or ())
        ),
        (recovery.register_mutations,),
    ),
    _Tier(
        "UNRAID_MCP_ALLOW_MUTATIONS=true",
        (READ_SCOPE, WRITE_SCOPE),
        lambda s: s.allow_mutations,
        _registrars("register_mutations"),
    ),
    # Gated by BOTH flags: allow_dangerous alone is a no-op.
    _Tier(
        "UNRAID_MCP_ALLOW_MUTATIONS=true and UNRAID_MCP_ALLOW_DANGEROUS=true",
        (READ_SCOPE, WRITE_SCOPE, DANGEROUS_SCOPE),
        lambda s: s.allow_mutations and s.allow_dangerous,
        _registrars("register_dangerous"),
    ),
    _Tier(
        "UNRAID_MCP_ALLOW_RAW_QUERY=true",
        (READ_SCOPE, RAW_SCOPE),
        lambda s: s.allow_raw_query,
        (misc.register_raw_query,),
    ),
)


def _collect(tiers: Iterable[_Tier], settings: Settings) -> list[Tool]:
    collector = ToolCollector()
    for tier in tiers:
        for register in tier.registrars:
            register(collector, settings)
    return collector.tools


def tool_catalog(settings: Settings) -> dict[str, str]:
    """Every tool of every tier, whatever the flags, mapped to what it needs.

    Derived by running each tier's registrars, so a new tool joins the catalog
    without a hand-kept list.
    """
    return {tool.name: tier.needs for tier in _TIERS for tool in _collect((tier,), settings)}


def enabled_tools(settings: Settings) -> dict[str, str]:
    """The tools this configuration publishes (tier flags, then the allow-list),
    mapped to what each needs, as in :func:`tool_catalog`."""
    on = {tier.needs for tier in _TIERS if tier.enabled(settings)}
    allowed = settings.allowed_tools
    return {
        name: needs
        for name, needs in tool_catalog(settings).items()
        if needs in on and (allowed is None or name in allowed)
    }


def enabled_tool_scopes(settings: Settings) -> dict[str, tuple[str, ...]]:
    """The tools this configuration publishes, mapped to the OAuth scopes each needs."""
    scopes = {tier.needs: tier.scopes for tier in _TIERS}
    return {name: scopes[needs] for name, needs in enabled_tools(settings).items()}


def _apply_allow_list(tools: list[Tool], settings: Settings, allowed: frozenset[str]) -> list[Tool]:
    """Narrow ``tools`` to ``allowed``; unknown names raise ``UnraidConfigError``.

    A catalog name whose tier is off stays off: the list never enables a tier.
    """
    catalog = tool_catalog(settings)
    unknown = sorted(allowed - catalog.keys())
    if unknown:
        raise UnraidConfigError(
            f"UNRAID_MCP_TOOLS names unknown tool(s): {', '.join(unknown)}. "
            "Use exact, case-sensitive tool names."
        )
    for name in sorted(allowed - {t.name for t in tools}):
        log.warning(
            "UNRAID_MCP_TOOLS lists %s, but it stays off: it needs %s.", name, catalog[name]
        )
    return [t for t in tools if t.name in allowed]


def build_tools(settings: Settings) -> list[Tool]:
    """The tools to serve under ``settings``, ready for ``MCPServer(tools=...)``.

    Sorted by name: ``tools/list`` must be deterministic so clients can cache it
    and keep prompt-cache hits, whatever the module import and flag order.
    """
    tools = _collect((tier for tier in _TIERS if tier.enabled(settings)), settings)
    # Before the steps below, which process whatever is registered.
    if (allowed := settings.allowed_tools) is not None:
        tools = _apply_allow_list(tools, settings, allowed)
    if settings.allow_mutations and (settings.recovery_containers or settings.recovery_db):
        # A missing filter on a recovery instance would publish *all* regular
        # mutations, bypassing the target policy entirely.
        writes = {t.name for t in tools if not is_read_only(t)}
        if writes != {"recover_container"} or any(t.name == "run_graphql_query" for t in tools):
            raise UnraidConfigError(
                "Recovery needs both UNRAID_MCP_RECOVERY_CONTAINERS and "
                "UNRAID_MCP_RECOVERY_DB. Set UNRAID_MCP_TOOLS to recover_container "
                "and optional typed reads only."
            )
    secrets = [
        settings.api_key.get_secret_value(),
        settings.bearer_token.get_secret_value() if settings.bearer_token else None,
    ]
    for tool in tools:
        install_hooks(
            tool,
            # Reject undeclared arguments; errors are redacted of configured secrets.
            arguments=argument_guard(tool, secrets),
            # Read tools return one compact, null-free text block (#156).
            result=compact_result_hook(tool),
        )
        # Strip pydantic boilerplate from the published description and schemas.
        trim_published_tool(tool)
    return sorted(tools, key=lambda t: t.name)
