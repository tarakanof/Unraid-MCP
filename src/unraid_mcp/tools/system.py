"""System information tools."""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import queries
from ..client import UnraidClient
from ..config import Settings
from ..errors import UnraidGraphQLError
from ..formatting import (
    HARDWARE_KINDS,
    shape_flash,
    shape_hardware_inventory,
    shape_metrics,
    shape_metrics_network,
    shape_services,
    shape_system_info,
    shape_system_time,
)
from ._base import (
    DETAILS,
    READ_ONLY,
    Detail,
    execute_with_fallback,
    feature_unsupported,
    gather_all,
    get_app_context,
    guarded,
    require_choice,
    safe_query,
    select_detail,
    unsupported_field_error,
)


async def fetch_system_info(client: UnraidClient) -> dict[str, Any]:
    info_data, flash, system_time = await gather_all(
        client.execute(queries.SYSTEM_INFO),
        safe_query(client, queries.FLASH, shape_flash, None),
        safe_query(client, queries.SYSTEM_TIME, shape_system_time, None),
    )
    info = shape_system_info(info_data)
    # `flash` and `systemTime` are separate root queries (not nested under
    # `info`), fetched as independently-degrading calls so older API builds
    # without them (systemTime needs 7.1+) still return system info, just
    # without those keys.
    if flash is not None:
        info = {**info, "flash": flash}
    if system_time is not None:
        info = {**info, "time": system_time}
    return info


async def fetch_metrics(
    client: UnraidClient, *, detail: Detail = "full", api_version: str | None = None
) -> dict[str, Any]:
    require_choice("detail", detail, DETAILS)
    try:
        metrics, network = await gather_all(
            execute_with_fallback(client, queries.SYSTEM_METRICS, queries.SYSTEM_METRICS_LEGACY),
            safe_query(client, queries.SYSTEM_METRICS_NETWORK, shape_metrics_network, None),
        )
    except UnraidGraphQLError as exc:
        if unsupported_field_error(exc):
            raise feature_unsupported(
                "live system metrics", requires="7.2+", api_version=api_version
            ) from None
        raise
    # `metrics.network` is a separate, independently-degrading call (added in
    # unraid/api 4.35.0): older builds keep cpu/memory/temperature, minus `network`.
    out = shape_metrics(metrics)
    if detail == "concise":
        if "cpu" in out:
            out["cpu"].pop("per_core")
        if "temperature" in out:
            out["temperature"].pop("sensors")
        if network is not None:
            network = select_detail(network, ("name", "operstate", "rx", "tx"), detail)
    if network is not None:
        out = {**out, "network": network}
    return out


async def fetch_services(
    client: UnraidClient, *, api_version: str | None = None
) -> list[dict[str, Any]]:
    try:
        return shape_services(await client.execute(queries.SERVICES))
    except UnraidGraphQLError as exc:
        if unsupported_field_error(exc):
            raise feature_unsupported("the services health list", api_version=api_version) from None
        raise


async def fetch_hardware_inventory(
    client: UnraidClient,
    kind: str | None = None,
    *,
    detail: Detail = "full",
    api_version: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    require_choice("detail", detail, DETAILS)
    if kind is not None and kind not in HARDWARE_KINDS:
        raise ToolError(f"Unknown kind {kind!r}; expected one of: {', '.join(HARDWARE_KINDS)}.")
    try:
        inventory = shape_hardware_inventory(await client.execute(queries.HARDWARE_INVENTORY), kind)
        keys = ("id", "name", "type", "vendorname", "productname", "blacklisted", "iface", "model")
        return {k: select_detail(rows, keys, detail) for k, rows in inventory.items()}
    except UnraidGraphQLError as exc:
        if unsupported_field_error(exc):
            raise feature_unsupported(
                "the hardware inventory (info.devices)", api_version=api_version
            ) from None
        raise


def register(mcp: MCPServer, settings: Settings) -> None:
    @mcp.tool(title="Get System Info", annotations=READ_ONLY, meta={"anthropic/alwaysLoad": True})
    async def get_system_info(ctx: Context) -> dict[str, Any]:
        """Get Unraid host system information: OS/kernel, CPU, memory layout,
        motherboard, Unraid + API versions, uptime, and server time, timezone
        and NTP config (`time`, API 7.1+)."""
        info = await guarded(ctx, fetch_system_info)
        # Surface the startup-probed versions explicitly at the top level so
        # agents can self-diagnose capability gaps even if info.versions is
        # absent on this API build.
        app = get_app_context(ctx)
        return {
            **info,
            "api_version": app.api_version,
            "unraid_version": app.unraid_version,
        }

    @mcp.tool(title="Get System Metrics", annotations=READ_ONLY)
    async def get_system_metrics(ctx: Context, detail: Detail = "full") -> dict[str, Any]:
        """Get live utilization: total/per-core CPU %, memory/swap usage,
        temperatures, per-interface network throughput. detail="concise" omits
        per-core and sensor lists and keeps only network state and rates."""
        api_version = get_app_context(ctx).api_version
        return await guarded(ctx, fetch_metrics, detail=detail, api_version=api_version)

    @mcp.tool(title="Get Services", annotations=READ_ONLY)
    async def get_services(ctx: Context) -> list[dict[str, Any]]:
        """Health of the Unraid services stack (API, dynamix, etc.): name,
        online, uptime, version."""
        api_version = get_app_context(ctx).api_version
        return await guarded(ctx, fetch_services, api_version=api_version)

    @mcp.tool(title="Get Hardware Inventory", annotations=READ_ONLY)
    async def get_hardware_inventory(
        ctx: Context,
        kind: Literal["gpu", "pci", "usb", "network"] | None = None,
        detail: Detail = "full",
    ) -> dict[str, list[dict[str, Any]]]:
        """List detected hardware: GPUs, PCI devices (incl. blacklisted/passthrough
        status), USB devices, and network adapters. Optional `kind` returns only
        one type. detail="concise" keeps device identity and blacklist status."""
        api_version = get_app_context(ctx).api_version
        return await guarded(
            ctx, fetch_hardware_inventory, kind, detail=detail, api_version=api_version
        )
