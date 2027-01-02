"""UPS, network, identity, health-summary, and the optional raw-query tool."""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from typing import Annotated, Any

from graphql import parse as graphql_parse
from graphql.error import GraphQLError
from graphql.language import FieldNode, OperationDefinitionNode, OperationType, Visitor, visit
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .. import queries
from ..client import UnraidClient
from ..config import Settings
from ..errors import UnraidAuthError, UnraidGraphQLError
from ..formatting import (
    MAX_LOG_RESULT_CHARS,
    limit_raw_result,
    shape_array_status,
    shape_connect_status,
    shape_health_temperature,
    shape_installed_unraid_plugins,
    shape_log_file,
    shape_log_files,
    shape_me,
    shape_network_interfaces,
    shape_notifications_overview,
    shape_plugins,
    shape_ups,
    shape_warnings_and_alerts,
    summarize_health,
)
from ..types import HealthSummary
from ._base import (
    DETAILS,
    READ_ONLY,
    Detail,
    execute_with_fallback,
    feature_unsupported,
    gather_all,
    get_app_context,
    guarded,
    is_permission_error,
    require_choice,
    safe_query,
    safe_query_with_status,
    select_detail,
    unsupported_field_error,
)
from ._sdk import ToolCollector

# Server-enforced cap on how many log lines a single read_log_file call may
# request; kept in sync with the docstring below.
MAX_LOG_LINES = 500

# Only paths under this prefix are accepted (defense-in-depth on top of
# server-side validation) — the API serves system logs from here.
LOG_PATH_PREFIX = "/var/log"


def _validate_log_path(path: str) -> None:
    """Require an absolute, `..`-free path that is /var/log or a descendant."""
    bad = (
        not path
        or "\x00" in path
        or not path.startswith("/")
        or ".." in path.split("/")
        or not (
            posixpath.normpath(path) == LOG_PATH_PREFIX
            or posixpath.normpath(path).startswith(LOG_PATH_PREFIX + "/")
        )
    )
    if bad:
        raise ToolError(
            f"path must be an absolute path under {LOG_PATH_PREFIX!r} with no '..' "
            "segments or NUL bytes. Call list_log_files first to get a valid path."
        )


class _CredentialGuard(Visitor):
    def enter_field(self, node: FieldNode, *_args: Any) -> None:
        # Visit actual field names throughout the document, including named fragments.
        if node.name.value in {"key", "apikey", "clientSecret", "csrfToken"}:
            raise ToolError("Credential fields are unavailable through run_graphql_query.")


def _ensure_read_only(query: str) -> None:
    """Parse the GraphQL document and reject anything that isn't a query.

    Parsing (rather than regex matching) correctly ignores comments, BOM,
    commas and whitespace, and never mistakes a field/alias named like a
    keyword — or a keyword inside a string literal — for an operation.
    """
    try:
        document = graphql_parse(query)
    except GraphQLError as exc:
        raise ToolError(f"Invalid GraphQL query: {exc.message}") from None

    visit(document, _CredentialGuard())
    operations = [d for d in document.definitions if isinstance(d, OperationDefinitionNode)]
    if not operations:
        raise ToolError("run_graphql_query needs a query operation; none was found.")
    if any(op.operation is not OperationType.QUERY for op in operations):
        raise ToolError(
            "run_graphql_query only accepts read-only queries; "
            "mutations and subscriptions are not allowed."
        )


async def fetch_ups(client: UnraidClient) -> list[dict[str, Any]]:
    return shape_ups(
        await execute_with_fallback(client, queries.UPS_DEVICES, queries.UPS_DEVICES_LEGACY)
    )


async def fetch_network_interfaces(
    client: UnraidClient, *, detail: Detail = "full"
) -> list[dict[str, Any]]:
    require_choice("detail", detail, DETAILS)
    rows = shape_network_interfaces(await client.execute(queries.NETWORK_INTERFACES))
    return select_detail(rows, ("id", "name", "operstate", "speed", "ipv4Addresses"), detail)


async def fetch_me(client: UnraidClient) -> dict[str, Any]:
    return shape_me(await client.execute(queries.ME))


async def fetch_connect_status(client: UnraidClient) -> dict[str, Any]:
    return shape_connect_status(await client.execute(queries.CONNECT_STATUS))


async def fetch_log_files(
    client: UnraidClient, *, api_version: str | None = None
) -> list[dict[str, Any]]:
    try:
        return shape_log_files(await client.execute(queries.LOG_FILES))
    except UnraidGraphQLError as exc:
        if unsupported_field_error(exc):
            raise feature_unsupported(
                "system log files", requires="7.2+", api_version=api_version
            ) from None
        raise


async def fetch_log_file(
    client: UnraidClient,
    path: str,
    lines: int = 100,
    start_line: int | None = None,
    *,
    api_version: str | None = None,
) -> dict[str, Any]:
    # Validate before any network I/O.
    if lines > MAX_LOG_LINES:
        raise ToolError(
            f"lines={lines} exceeds the maximum of {MAX_LOG_LINES} per call; "
            "request a smaller window and page with start_line instead."
        )
    if lines < 1:
        raise ToolError(f"lines={lines} must be at least 1.")
    # startLine is a 1-based line number upstream.
    if start_line is not None and start_line < 1:
        raise ToolError(f"start_line={start_line} must be >= 1 (1-based line number).")
    _validate_log_path(path)

    variables: dict[str, Any] = {"path": path, "lines": lines}
    if start_line is not None:
        variables["startLine"] = start_line

    try:
        return shape_log_file(await client.execute(queries.LOG_FILE, variables), start_line)
    except UnraidGraphQLError as exc:
        if unsupported_field_error(exc):
            raise feature_unsupported(
                "system log files", requires="7.2+", api_version=api_version
            ) from None
        raise


async def fetch_plugins(
    client: UnraidClient, *, api_version: str | None = None
) -> list[dict[str, Any]]:
    """List installed plugins, combining two upstream root queries into one list.

    ``plugins`` gives rich per-plugin metadata (name/version/module flags);
    ``installedUnraidPlugins`` gives just installed ``.plg`` filenames (a
    coarser, OS-level view). Both are unioned into a single list, each entry
    tagged with its ``source`` — entries already covered by ``plugins`` are
    not duplicated from ``installedUnraidPlugins``. ``installedUnraidPlugins``
    degrades gracefully (older builds without it just contribute nothing extra);
    if ``plugins`` itself is unsupported, the whole tool raises a friendly error.
    """
    # The two root queries are independent; the installed-plugins shaper only
    # needs the first result *after* both have arrived, so fetch concurrently.
    try:
        plugins_data, installed_raw = await gather_all(
            client.execute(queries.PLUGINS),
            safe_query(client, queries.INSTALLED_UNRAID_PLUGINS, lambda data: data, None),
        )
    except UnraidGraphQLError as exc:
        if unsupported_field_error(exc):
            raise feature_unsupported("plugin list", api_version=api_version) from None
        raise
    plugins = shape_plugins(plugins_data)
    known_names = {p["name"] for p in plugins if p.get("name")}
    installed = (
        shape_installed_unraid_plugins(installed_raw, known_names)
        if installed_raw is not None
        else []
    )
    return plugins + installed


@dataclass(frozen=True)
class HealthInputs:
    """Shaped results of the health queries, shared by the health summary and the
    watch status. ``checks`` covers every query except ``alerts``, which older API
    builds lack: see ``alerts_ok``. ``alerts`` is None when the answer had no list."""

    array: dict[str, Any]
    ups: list[dict[str, Any]]
    overview: dict[str, Any]
    alerts: list[dict[str, Any]] | None
    alerts_ok: bool
    sensors: list[dict[str, Any]]
    checks: dict[str, str]
    members_complete: bool


def _health_array(data: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
    # The display shaper treats missing lists as empty. Preserve that distinction
    # for monitoring before a missing member can look like a recovered disk.
    array = (data or {}).get("array") or {}
    complete = all(
        isinstance(array.get(group), list) and all(array[group])
        for group in ("parities", "disks", "caches")
    )
    return shape_array_status(data), complete


def _shape_listed_alerts(data: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    listed = ((data or {}).get("notifications") or {}).get("warningsAndAlerts")
    return None if listed is None else shape_warnings_and_alerts(data)


async def fetch_health_inputs(
    client: UnraidClient, *, ignore_sensors: tuple[str, ...] = ()
) -> HealthInputs:
    """``ignore_sensors``: lower-cased temperature sensor ids/names/labels to leave
    out of the verdict (``Settings.health_ignored_sensors``)."""

    # Health only needs the baseline selections. They are accepted by every
    # API build, so a newer-field validation error can't mark a check failed.
    async def ups_check() -> tuple[list[dict[str, Any]], bool, bool]:
        # (devices, ok, eligible) — eligible: no status available, so UPS may simply
        # be unconfigured. unraid/api 4.37.15+ reports that as an empty list, older
        # builds as a plain (non-permission, supported) GraphQL error.
        try:
            ups_data, ups_errors = await client.execute_with_errors(queries.UPS_DEVICES_LEGACY)
            devices = shape_ups(ups_data)
            return devices, bool(devices) and not ups_errors, not devices and not ups_errors
        except UnraidGraphQLError as exc:
            return [], False, not is_permission_error(exc) and not unsupported_field_error(exc)
        except UnraidAuthError:
            return [], False, False

    (
        ((array, members_complete), array_ok),
        (ups, ups_ok, ups_eligible),
        (overview, notifications_ok),
        (alerts, alerts_ok),
        (sensors, temperature_ok),
    ) = await gather_all(
        safe_query_with_status(
            client, queries.ARRAY_STATUS_LEGACY, _health_array, ({}, False), required_field="array"
        ),
        ups_check(),
        safe_query_with_status(
            client,
            queries.NOTIFICATIONS_OVERVIEW,
            shape_notifications_overview,
            {},
            tolerate_auth=True,
        ),
        # Optional: older builds lack warningsAndAlerts; then top_alerts is omitted.
        safe_query_with_status(
            client, queries.WARNINGS_AND_ALERTS, _shape_listed_alerts, None, tolerate_auth=True
        ),
        # Needs the newer per-sensor status/thresholds: older builds -> failed.
        safe_query_with_status(
            client,
            queries.HEALTH_TEMPERATURE,
            lambda data: shape_health_temperature(data, ignore_sensors),
            [],
            required_field="metrics",
            tolerate_auth=True,
        ),
    )
    checks = {
        name: "ok" if ok else "failed"
        for name, ok in (
            ("array", array_ok),
            ("ups", ups_ok),
            ("notifications", notifications_ok),
            ("temperature", temperature_ok),
        )
    }
    if ups_eligible:
        config, config_ok = await safe_query_with_status(
            client,
            queries.UPS_CONFIGURATION,
            lambda data: data.get("upsConfiguration") or {},
            {},
            required_field="upsConfiguration",
            tolerate_auth=True,
        )
        # Real boxes with no UPS report service=null, not "disable".
        if config_ok and (config.get("service") or "").lower() != "enable":
            checks["ups"] = "not_configured"
    return HealthInputs(array, ups, overview, alerts, alerts_ok, sensors, checks, members_complete)


async def fetch_health(
    client: UnraidClient, *, ignore_sensors: tuple[str, ...] = ()
) -> HealthSummary:
    """Health roll-up; ``ignore_sensors`` as in :func:`fetch_health_inputs`."""
    inputs = await fetch_health_inputs(client, ignore_sensors=ignore_sensors)
    temperature_ok = inputs.checks["temperature"] == "ok"
    return summarize_health(
        inputs.array,
        inputs.ups,
        inputs.overview,
        inputs.checks,
        (inputs.alerts or []) if inputs.alerts_ok or inputs.alerts else None,
        inputs.sensors if temperature_ok or inputs.sensors else None,
    )


async def do_raw_query(
    client: UnraidClient, query: str, variables: dict[str, Any] | None = None
) -> dict[str, Any]:
    _ensure_read_only(query)
    return limit_raw_result(await client.execute(query, variables, strip_prefixes=False))


def register(mcp: ToolCollector, settings: Settings) -> None:
    @mcp.tool(title="Get UPS Status", annotations=READ_ONLY)
    async def get_ups_status(ctx: Context) -> list[dict[str, Any]]:
        """Get UPS devices: status, battery charge/runtime/health, and load/voltage."""
        return await guarded(ctx, fetch_ups)

    @mcp.tool(title="List Network Interfaces", annotations=READ_ONLY)
    async def list_network_interfaces(
        ctx: Context, detail: Detail = "full"
    ) -> list[dict[str, Any]]:
        """List network interfaces with MAC, speed, state, and IPv4/IPv6 addresses.
        detail="concise" keeps id, name, state, speed and IPv4."""
        return await guarded(ctx, fetch_network_interfaces, detail=detail)

    @mcp.tool(title="Whoami", annotations=READ_ONLY)
    async def whoami(ctx: Context) -> dict[str, Any]:
        """Show the authenticated API user and its roles — useful to confirm the key's scope."""
        return await guarded(ctx, fetch_me)

    @mcp.tool(title="Get Connect Status", annotations=READ_ONLY)
    async def get_connect_status(ctx: Context) -> dict[str, Any]:
        """Get Unraid registration/license and remote-access (Connect) status."""
        return await guarded(ctx, fetch_connect_status)

    @mcp.tool(title="List Plugins", annotations=READ_ONLY)
    async def list_plugins(ctx: Context) -> list[dict[str, Any]]:
        """List installed Unraid plugins: name, version, and whether they have API/CLI
        modules (from the `plugins` query), unioned with installed `.plg` filenames not
        otherwise represented (from `installedUnraidPlugins`). Each entry's `source`
        field indicates which query it came from."""
        api_version = get_app_context(ctx).api_version
        return await guarded(ctx, fetch_plugins, api_version=api_version)

    @mcp.tool(
        title="Get Health Summary", annotations=READ_ONLY, meta={"anthropic/alwaysLoad": True}
    )
    async def get_health_summary(ctx: Context) -> HealthSummary:
        """Compact health roll-up for triage. overall is ok, attention, critical, or
        degraded (a sub-check failed and nothing else was flagged); reasons explains
        each signal and checks marks which sub-queries failed. Covers disks, UPS,
        parity, temperatures and up to 5 unread warnings/alerts (top_alerts). Also at
        unraid://health."""
        return await guarded(ctx, fetch_health, ignore_sensors=settings.health_ignored_sensors)

    @mcp.tool(title="List Log Files", annotations=READ_ONLY)
    async def list_log_files(ctx: Context) -> list[dict[str, Any]]:
        """List available system log files: name, path, size, and last-modified time.
        Use a path from this list with read_log_file — arbitrary paths are rejected."""
        api_version = get_app_context(ctx).api_version
        return await guarded(ctx, fetch_log_files, api_version=api_version)

    @mcp.tool(
        title="Read Log File",
        annotations=READ_ONLY,
        meta={"anthropic/maxResultSizeChars": MAX_LOG_RESULT_CHARS},
    )
    async def read_log_file(
        ctx: Context,
        path: str,
        lines: Annotated[int, Field(ge=1, le=MAX_LOG_LINES)] = 100,
        start_line: Annotated[int | None, Field(ge=1)] = None,
    ) -> dict[str, Any]:
        """Read a slice of a system log for triage. Take path from list_log_files
        (call it first): it must be under /var/log, and only its basename is read
        (/var/log/<basename>). lines is 1..500; start_line is 1-based. The result
        has total_lines and start_line for paging; for the end of the file use
        start_line = total_lines - lines + 1. A result over ~60k chars is cut with
        truncated=true and next_start_line: call again from there."""
        api_version = get_app_context(ctx).api_version
        return await guarded(ctx, fetch_log_file, path, lines, start_line, api_version=api_version)


def register_raw_query(mcp: ToolCollector, settings: Settings) -> None:
    @mcp.tool(title="Run GraphQL Query", annotations=READ_ONLY)
    async def run_graphql_query(
        ctx: Context, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Run an arbitrary READ-ONLY GraphQL query against the Unraid API (escape hatch
        for fields without a dedicated tool). No writes, subscriptions or credential fields.
        Ids keep the server prefix here. Introspection (__schema, __type) is blocked and
        queries are capped (aliases, cost, depth, tokens); narrow an over-limit query.

        Results over ~60k characters are replaced by {"truncated": true,
        "truncation_reason": "char_budget", "total_chars", "preview", "message"};
        narrow the query selection (fewer fields, filters, smaller windows) and re-run."""
        return await guarded(ctx, do_raw_query, query, variables)
