"""Narrow container recovery: start one stopped container the operator listed.

Unlike ``docker_container_power`` this takes a name from a fixed list, checks the
server first, limits attempts across processes and reads the result back. It is
registered as its own tier; see ``docs/recovery.md`` for the operator's side.
"""

from __future__ import annotations

import asyncio
import math
import re
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from .. import queries
from ..client import UnraidClient
from ..config import Settings
from ..errors import UnraidAuthError, UnraidBusyError, UnraidError, UnraidGraphQLError
from ..formatting import shape_array_status, short_container_id
from ..recovery import claim_attempt
from ._base import MUTATING, forbidden_error, guarded, require_confirm, unsupported_field_error
from ._sdk import ToolCollector
from .docker import _container_names, _execute_strict

# Lets a container that crashes on startup exit before the read-back.
VERIFY_DELAY_S = 3.0

_SAFE_DISK_HEALTH = ("healthy", "empty")


async def _require_safe_array(client: UnraidClient) -> None:
    """Refuse unless the array is started and no array or pool member has a problem."""
    try:
        data = await _execute_strict(client, queries.ARRAY_STATUS)
    except UnraidGraphQLError as exc:
        if not unsupported_field_error(exc):
            raise
        data = await _execute_strict(client, queries.ARRAY_STATUS_LEGACY)
    array = shape_array_status(data)
    if array["state"] != "STARTED":
        raise ToolError(
            f"The array is {array['state'] or 'in an unknown state'}, not STARTED. "
            "Nothing was started."
        )
    if any(not isinstance(data["array"].get(k), list) for k in ("parities", "disks", "caches")):
        raise ToolError("Array member list unavailable. Nothing was started.")
    members = [*array["parities"], *array["data_disks"], *array["caches"]]
    unsafe = [
        f"{m['name'] or '?'} ({m['status'] or 'no status'})" if m else "unreadable member"
        for m in members
        if m is None
        or m["health"] not in _SAFE_DISK_HEALTH
        or (m.get("color") or "").lower().startswith(("red", "yellow"))
    ]
    if unsafe:
        raise ToolError(
            f"Array or pool members need attention first: {', '.join(unsafe)}. Nothing was started."
        )


async def _find_container(client: UnraidClient, name: str) -> dict[str, Any]:
    """The one container with exactly this name, from a fresh listing."""
    data = await _execute_strict(client, queries.LIST_CONTAINERS_CONCISE_BASIC)
    rows = (data.get("docker") or {}).get("containers")
    if not isinstance(rows, list):
        raise ToolError("Unraid returned no container list.")
    found = [r for r in rows if isinstance(r, dict) and name in _container_names(r)]
    if len(found) != 1:
        raise ToolError(f"Expected exactly one container named '{name}', found {len(found)}.")
    if not isinstance(found[0].get("id"), str) or not found[0]["id"]:
        raise ToolError(f"Unraid returned no id for container '{name}'.")
    if not re.fullmatch("[a-fA-F0-9]{64}", found[0]["id"]):
        raise ToolError("Unraid returned an invalid full Docker id.")
    if _container_names(found[0])[0] != name:
        raise ToolError("Recovery requires the primary container name, not an alias.")
    return found[0]


def _require_exited(container: dict[str, Any], name: str) -> None:
    """Upstream reports every state it doesn't know (created, restarting, dead) as
    EXITED, so Docker's own status text has to agree."""
    state, status = container.get("state"), container.get("status")
    if state != "EXITED" or not str(status or "").startswith("Exited"):
        raise ToolError(
            f"Container '{name}' is not stopped (state {state}, status {status!r}). "
            "Only an exited container can be recovered. Nothing was started."
        )


async def _claim(db: Path, server: str, name: str, cooldown_s: int) -> None:
    try:
        left = await asyncio.to_thread(
            claim_attempt, db, server, name, cooldown_s=cooldown_s, now=time.time()
        )
    except sqlite3.Error as exc:
        raise ToolError(
            f"The recovery database could not be used ({type(exc).__name__}). Check that "
            "UNRAID_MCP_RECOVERY_DB is on a writable, persistent volume. Nothing was started."
        ) from None
    if left is not None:
        raise ToolError(
            f"Recovery of '{name}' was already attempted; the next attempt is allowed in "
            f"{math.ceil(left)} s. Nothing was started. Investigate the cause instead of retrying."
        )


async def do_recover_container(
    client: UnraidClient, name: str, confirm: bool, *, settings: Settings
) -> dict[str, Any]:
    """Start ``name`` once if every precondition holds, then confirm it is running."""
    require_confirm(confirm, f"start stopped Docker container {name!r}")
    if name not in settings.recovery_containers:
        allowed = ", ".join(settings.recovery_containers) or "none"
        raise ToolError(
            f"{name!r} is not in UNRAID_MCP_RECOVERY_CONTAINERS (exact names: {allowed})."
        )
    if settings.recovery_db is None:
        raise ToolError("Recovery needs UNRAID_MCP_RECOVERY_DB to keep its cooldown.")

    await _require_safe_array(client)
    container = await _find_container(client, name)
    _require_exited(container, name)
    cooldown_s = settings.recovery_cooldown_seconds
    # Last step before the write: of several concurrent callers only one passes.
    endpoint = urlparse(settings.api_url)
    port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
    server = f"{endpoint.hostname}:{port}"
    await _claim(settings.recovery_db, server, name, cooldown_s)

    acknowledged = True
    try:
        await _execute_strict(client, queries.START_CONTAINER, {"id": container["id"]})
    except (UnraidAuthError, UnraidBusyError):
        raise  # refused or never sent
    except UnraidError as exc:
        if forbidden_error(exc):
            raise
        # A lost reply doesn't mean a failed start. Never resend; the read decides.
        acknowledged = False

    await asyncio.sleep(VERIFY_DELAY_S)
    outcome = (
        f"Start was requested once for '{name}' and will not be repeated for {cooldown_s} s, but "
    )
    try:
        current = await _find_container(client, name)
    except (ToolError, UnraidError) as exc:
        raise ToolError(f"{outcome}the result could not be read: {exc}") from None
    if current["id"] != container["id"]:
        raise ToolError(f"{outcome}the container was replaced meanwhile. Check it manually.")
    if current.get("state") != "RUNNING":
        raise ToolError(
            f"{outcome}it is not running (state {current.get('state')}, "
            f"status {current.get('status')!r}). Check its logs."
        )
    return {
        "name": name,
        "id": short_container_id(current["id"]),
        "state": "RUNNING",
        "status": current.get("status"),
        "verified": True,
        "start_acknowledged": acknowledged,
        "cooldown_seconds": cooldown_s,
    }


def register_mutations(mcp: ToolCollector, settings: Settings) -> None:
    @mcp.tool(title="Recover Container", annotations=MUTATING)
    async def recover_container(ctx: Context, name: str, confirm: bool = False) -> dict[str, Any]:
        """Start one exited Docker container from the operator's recovery list, by exact
        name. Refuses if the array or a disk needs attention, the container isn't
        exited, or it was attempted within the cooldown. Sends one start, never
        retries, then checks it is running (not that the app works). On an error,
        report it; don't start the container another way. Requires confirm=true."""
        return await guarded(ctx, do_recover_container, name, confirm, settings=settings)
