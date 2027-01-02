"""Reusable MCP *prompts*.

A prompt encodes "how to investigate this box" once so any client can invoke it.
The ``triage`` prompt tells the agent to start from the health summary and then
drill into whichever subsystem needs attention, naming the exact tools to use.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from mcp.server.mcpserver import MCPServer

from .tools import enabled_tools

if TYPE_CHECKING:
    from .config import Settings


# A filtered catalog gets the triage prompt only if it has one of these.
_TRIAGE_STARTS = frozenset(
    {
        "get_health_summary",
        "get_watch_status",
        "get_array_status",
        "list_disks",
        "list_warnings_and_alerts",
        "list_notifications",
        "get_ups_status",
        "get_services",
        "get_system_metrics",
    }
)


def _scope(focus: str) -> str:
    focus = (focus or "").strip()
    if not focus:
        return ""
    return (
        f"The operator is specifically worried about: {focus}. Prioritise that "
        "subsystem, but still confirm nothing else needs attention.\n\n"
    )


def _filtered_triage_instructions(focus: str, tools: frozenset[str]) -> str:
    """Triage steps for an ``UNRAID_MCP_TOOLS`` catalog: only enabled tools."""

    def names(*wanted: str) -> str:
        return ", ".join(f"`{name}`" for name in wanted if name in tools)

    has_summary = "get_health_summary" in tools
    checks = [
        (label, found)
        for label, found in (
            ("Array, parity, disk health, temperature and spin state", names("get_array_status")),
            # get_disk needs an id, and of these only list_disks returns one.
            (
                "Physical disk details only (SMART checks can wake all drives)",
                names("list_disks", "get_disk") if "list_disks" in tools else "",
            ),
            ("Alerts and warnings", names("list_warnings_and_alerts", "list_notifications")),
            ("UPS", names("get_ups_status")),
            ("Host and services", names("get_system_info", "get_system_metrics", "get_services")),
        )
        if found
    ]
    if {"list_log_files", "read_log_file"} <= tools:
        checks.append(("Logs, for timing", "`list_log_files` then `read_log_file`"))

    if "get_watch_status" in tools:
        start = (
            "Call `get_watch_status` first. Include required services only when the operator "
            "has specified them. Read findings and check coverage before declaring recovery."
        )
        follow = "Investigate affected components with:"
    elif has_summary:
        start = (
            "Call `get_health_summary` first. Check array state and free space even when "
            "`overall` is `ok`. See `reasons` (`degraded` means a check could not run)."
        )
        follow = "Drill into flagged subsystems with:"
    else:
        start = (
            "The health summary tool is not enabled. If your client can read resources, "
            "`unraid://health` has the same roll-up."
        )
        follow = "Check:"
    steps = [start]
    if checks:
        steps += [follow, *(f"- {label}: {found}." for label, found in checks)]

    return (
        "You are triaging an Unraid server through its MCP tools. Only some tools "
        "are enabled; do not call others.\n\n"
        f"{_scope(focus)}" + "\n".join(steps) + "\n\n"
        "Report a concise verdict: status, each problem found with its evidence, "
        "what you could not check, and the single most useful next action. Do not "
        "run any mutating tool without explicit operator confirmation."
    )


def _triage_instructions(focus: str) -> str:
    return (
        "You are triaging an Unraid server through its MCP tools. Work top-down "
        "and stop as soon as you can give a clear verdict.\n\n"
        f"{_scope(focus)}"
        "1. Call `get_health_summary` first. It rolls up array state, capacity, "
        "unhealthy disks, parity-check status, UPS state, and unread notification "
        "counts. Check array state, capacity and failed checks even when `overall` is "
        "`ok`. Use `get_watch_status` for thresholds and expected services.\n"
        "2. Drill into whichever subsystem the summary flags:\n"
        "   - For disk health, temperature and spin state use `get_array_status`. "
        "Reserve `list_disks` and `get_disk` for physical details: each can run "
        "SMART checks on all drives and wake sleeping disks.\n"
        "   - Unread alert/warning notifications -> call `list_notifications` "
        "(filter to unread alerts/warnings) to read the actual messages.\n"
        "   - Parity problems -> inspect `parity_check` and `get_array_status`.\n"
        "   - UPS on battery / low charge -> call `get_ups_status`.\n"
        "   - Suspected host-level issue -> read the `unraid://system-info` "
        "resource or call `get_system_info` / `get_system_metrics`, and check "
        "`get_services` for offline services.\n"
        "3. Correlate anything time-sensitive with logs: `list_log_files` then "
        "`read_log_file` around the relevant timestamp.\n\n"
        "Report a concise verdict: overall status, each problem found with its "
        "evidence, and the single most useful next action. Do not run any "
        "mutating tool without explicit operator confirmation."
    )


def register_prompts(mcp: MCPServer, settings: Settings) -> None:
    filtered = settings.allowed_tools is not None
    tools = frozenset(enabled_tools(settings)) if filtered else frozenset()
    if filtered and not tools & _TRIAGE_STARTS:
        return

    description = (
        "Guided health triage using the enabled tools."
        if filtered
        else "Guided health triage: start from get_health_summary, then drill "
        "into whichever subsystem (disks, notifications, parity, UPS, "
        "services) is unhealthy."
    )

    @mcp.prompt(
        name="triage",
        title="Triage this Unraid server",
        description=f"{description} Optional `focus` narrows the investigation.",
    )
    def triage(focus: str = "") -> str:
        """Investigate the health of the Unraid server, drilling into whatever
        subsystem needs attention."""
        if filtered:
            return _filtered_triage_instructions(focus, tools)
        return _triage_instructions(focus)
