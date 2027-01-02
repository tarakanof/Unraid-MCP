"""Watch status: stable findings for a scheduled caller that compares two polls."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .. import queries
from ..client import UnraidClient
from ..config import Settings
from ..errors import UnraidAuthError, UnraidGraphQLError
from ..logging import redact
from ..watch import Inventory, WatchStatus, build_watch_status
from ._base import READ_ONLY, gather_all, guarded, unsupported_field_error
from ._sdk import ToolCollector
from .history import record_capacity
from .misc import fetch_health_inputs

MAX_REQUIRED_NAMES = 50
MAX_NAME_CHARS = 255

RequiredNames = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=MAX_NAME_CHARS)]] | None,
    Field(max_length=MAX_REQUIRED_NAMES),
]
Percent = Annotated[int, Field(ge=1, le=100)]

# Maps response data to its rows, or None when the answer has no list at all.
_Rows = Callable[[dict[str, Any]], list[dict[str, Any] | None] | None]


def _required_names(param: str, names: list[str] | None) -> list[str]:
    """Validate and deduplicate; names are matched exactly, so never trimmed."""
    names = names or []
    if len(names) > MAX_REQUIRED_NAMES:
        raise ToolError(f"{param} accepts at most {MAX_REQUIRED_NAMES} names.")
    if any(not name.strip() or len(name) > MAX_NAME_CHARS for name in names):
        raise ToolError(f"{param} names must be non-blank, at most {MAX_NAME_CHARS} characters.")
    return list(dict.fromkeys(names))


def _container_rows(data: dict[str, Any]) -> list[dict[str, Any] | None] | None:
    return (data.get("docker") or {}).get("containers")


def _vm_rows(data: dict[str, Any]) -> list[dict[str, Any] | None] | None:
    vms = data.get("vms") or {}
    domains = vms.get("domains")
    return vms.get("domain") if domains is None else domains


def _row_names(row: dict[str, Any]) -> list[str]:
    """Docker reports ``names`` with a leading slash; a VM has one ``name``."""
    names = [n.removeprefix("/") for n in row.get("names") or [] if n]
    return names or ([row["name"]] if row.get("name") else [])


async def _fetch_inventory(
    client: UnraidClient, query: str, rows_of: _Rows, *, legacy_query: str | None = None
) -> Inventory:
    """Names and states, with a failed query kept apart from an empty inventory.

    Errors are handled as in the other health sub-checks: GraphQL and permission
    errors fail this check only, transport and server errors propagate.
    """
    try:
        try:
            data, errors = await client.execute_with_errors(query)
        except UnraidGraphQLError as exc:
            if legacy_query is None or not unsupported_field_error(exc):
                raise
            data, errors = await client.execute_with_errors(legacy_query)
    except (UnraidGraphQLError, UnraidAuthError):
        return Inventory({}, ok=False)
    rows = rows_of(data)
    states: dict[str, str | None] = {}
    complete = isinstance(rows, list) and not errors
    for row in rows or []:
        if not row or not (names := _row_names(row)):
            complete = False
            continue
        for name in set(names):
            # An ambiguous name cannot prove the required service is running.
            states[name] = row.get("state") if name not in states else None
    return Inventory(states, ok=complete)


async def _not_requested() -> None:
    return None


async def fetch_watch(
    client: UnraidClient,
    *,
    required_containers: list[str] | None = None,
    required_vms: list[str] | None = None,
    expect_array_started: bool = True,
    warning_pct: int = 90,
    critical_pct: int = 95,
    ignore_sensors: tuple[str, ...] = (),
) -> WatchStatus:
    """One stateless reading. ``ignore_sensors`` as in ``fetch_health_inputs``."""
    # Validate before any network I/O.
    if not 1 <= warning_pct <= critical_pct <= 100:
        raise ToolError(
            "warning_pct and critical_pct must satisfy 1 <= warning <= critical <= 100."
        )
    if any(redact(names, client.secrets) != names for names in (required_containers, required_vms)):
        raise ToolError("Required service names must not contain credentials.")
    container_names = _required_names("required_containers", required_containers)
    vm_names = _required_names("required_vms", required_vms)

    inputs, containers, vms = await gather_all(
        fetch_health_inputs(client, ignore_sensors=ignore_sensors),
        _fetch_inventory(client, queries.LIST_CONTAINERS_CONCISE_BASIC, _container_rows)
        if container_names
        else _not_requested(),
        _fetch_inventory(client, queries.LIST_VMS, _vm_rows, legacy_query=queries.LIST_VMS_LEGACY)
        if vm_names
        else _not_requested(),
    )
    return build_watch_status(
        inputs,
        required_containers=container_names,
        containers=containers,
        required_vms=vm_names,
        vms=vms,
        expect_array_started=expect_array_started,
        warning_pct=warning_pct,
        critical_pct=critical_pct,
    )


def register(mcp: ToolCollector, settings: Settings) -> None:
    @mcp.tool(title="Get Watch Status", annotations=READ_ONLY)
    async def get_watch_status(
        ctx: Context,
        required_containers: RequiredNames = None,
        required_vms: RequiredNames = None,
        expect_array_started: bool = True,
        warning_pct: Percent = 90,
        critical_pct: Percent = 95,
    ) -> WatchStatus:
        """Check health, array state and space used on the array, disks and pools.
        List exact container and VM names that must be RUNNING. Compare change_key
        between polls with the same arguments. Failed or partial checks mean
        missing evidence. Avoids physical disk queries."""
        result = await guarded(
            ctx,
            fetch_watch,
            required_containers=required_containers,
            required_vms=required_vms,
            expect_array_started=expect_array_started,
            warning_pct=warning_pct,
            critical_pct=critical_pct,
            ignore_sensors=settings.health_ignored_sensors,
        )
        if (
            settings.history_path is not None
            and result["array_state"] == "STARTED"
            and result["checks"]["array"] == "ok"
        ):
            await record_capacity(settings, result["capacity"])
        return result
