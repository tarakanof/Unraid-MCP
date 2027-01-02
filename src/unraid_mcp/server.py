"""Build the MCP server: lifespan-managed GraphQL client + tool registration."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib import metadata
from typing import TYPE_CHECKING

import httpx
from mcp.server import CacheHint
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Icon
from mcp_types.methods import CacheableMethod
from starlette.middleware import Middleware

from . import queries
from .client import UnraidClient
from .config import Settings
from .errors import UnraidError
from .formatting import shape_me
from .limits import CallLimiter, RateLimitMiddleware
from .logging import get_logger
from .oauth import (
    JWTVerifier,
    ScopeChallengeMiddleware,
    ScopeMiddleware,
    auth_settings,
)
from .prompts import register_prompts
from .resources import register_resources
from .tools import build_tools, enabled_tool_scopes, enabled_tools
from .tools._sdk import is_read_only

if TYPE_CHECKING:  # pragma: no cover - typing only (starlette arrives with the SDK)
    from starlette.applications import Starlette

log = get_logger(__name__)

INSTRUCTIONS = (
    "Monitor and manage an Unraid server via its GraphQL API.\n"
    "Pick tools by task:\n"
    "- Health/triage: get_health_summary first, then list_warnings_and_alerts.\n"
    "- Monitoring: get_watch_status checks capacity and expected services.\n"
    "- Containers: *docker* tools. VMs: *vm* tools.\n"
    "- Storage: *array*, *parity*, list_shares. Use get_array_status for temperature, "
    "spin and health. list_disks and get_disk can wake all drives.\n"
    "- Logs: list_log_files then read_log_file; get_docker_container_logs.\n"
    "- Notifications: *notification* tools.\n"
    "- System/UPS/network: get_system_*, get_hardware_inventory, get_ups_status, "
    "list_network_interfaces, list_plugins, get_services, get_connect_status, whoami.\n"
    "Flow: list (use filters/limits; container/disk/share lists default to "
    'detail=concise, pass detail="full" for all fields) -> get one item (id or name) '
    "where a get tool "
    "exists -> act; use ids from list results directly otherwise. Mutating tools need "
    "confirm=true and exist only if the server enables them; don't search for them "
    "otherwise.\n"
    "Sizes are {bytes, human}."
)


def build_instructions(settings: Settings, tools: dict[str, str] | None = None) -> str:
    """:data:`INSTRUCTIONS`, or with ``UNRAID_MCP_TOOLS`` set, guidance that names
    only the tools actually published (or ``tools``, a subset in the same form)."""
    if settings.allowed_tools is None:
        return INSTRUCTIONS
    if tools is None:
        tools = enabled_tools(settings)
    lines = ["Access an Unraid server via its GraphQL API."]
    if not tools:
        lines.append(
            "No tools are enabled. The unraid://health and unraid://system-info "
            "resources remain readable."
        )
        return "\n".join(lines)
    lines.append(f"Only these tools are enabled: {', '.join(sorted(tools))}.")
    if "get_watch_status" in tools:
        lines.append("- Monitoring: get_watch_status for thresholds and expected services.")
    if "get_health_summary" in tools:
        then = ", then list_warnings_and_alerts" if "list_warnings_and_alerts" in tools else ""
        lines.append(f"- Health/triage: get_health_summary first{then}.")
    disk_tools = [name for name in ("list_disks", "get_disk") if name in tools]
    if disk_tools:
        lines.append(f"SMART queries ({', '.join(disk_tools)}) can wake all drives.")
        if "get_array_status" in tools:
            lines.append("Use get_array_status for disk health, temperature and spin state.")
    if "read_log_file" in tools:
        if "list_log_files" in tools:
            lines.append("- Logs: list_log_files then read_log_file.")
        else:
            lines.append("- Logs: read_log_file needs a /var/log path from the user.")
    if any("UNRAID_MCP_ALLOW_MUTATIONS" in needs for needs in tools.values()):
        lines.append("Mutating tools need confirm=true.")
    lines.append("Sizes are {bytes, human}.")
    return "\n".join(lines)


_ICON_BASE = "https://raw.githubusercontent.com/tarakanof/Unraid-MCP/main/docs/icons"

# Cache hints (2026-07-28, SEP-2549): ``MCPServer(cache_hints=...)`` fills
# ttlMs/cacheScope on any cacheable-method result the handler leaves unset.
# 5 min: the registered set is fixed per process, but the client cache arm is
# keyed on the server URL — not the session — so it survives a restart. A
# config flip (e.g. UNRAID_MCP_ALLOW_MUTATIONS) + restart leaves clients on the
# stale list for a full TTL with no invalidation signal; keep that window short.
_LIST_CACHE_TTL_MS = 5 * 60 * 1000
# 10s: health/system-info resources are point-in-time snapshots, so keep
# freshness tight.
_RESOURCE_READ_CACHE_TTL_MS = 10_000

# Covers every CACHEABLE_METHODS entry: the four we serve meaningfully, plus
# server/discover (pure registered state — same rationale as the lists) and
# resources/templates/list (we register none; permanently empty).
CACHE_HINTS: dict[CacheableMethod, CacheHint] = {
    "tools/list": CacheHint(ttl_ms=_LIST_CACHE_TTL_MS, scope="public"),
    "prompts/list": CacheHint(ttl_ms=_LIST_CACHE_TTL_MS, scope="public"),
    "resources/list": CacheHint(ttl_ms=_LIST_CACHE_TTL_MS, scope="public"),
    "resources/templates/list": CacheHint(ttl_ms=_LIST_CACHE_TTL_MS, scope="public"),
    "server/discover": CacheHint(ttl_ms=_LIST_CACHE_TTL_MS, scope="public"),
    # private is deliberate (not just the CacheHint default): shared gateway
    # caches must never serve one client's health snapshot to another.
    "resources/read": CacheHint(ttl_ms=_RESOURCE_READ_CACHE_TTL_MS, scope="private"),
}


# OAuth mode: nothing may be reused across authorization contexts. The results
# that depend on the token's scopes are not cacheable at all, or a client that
# was just granted more would keep seeing its old tool list.
OAUTH_CACHE_HINTS: dict[CacheableMethod, CacheHint] = {
    method: CacheHint(
        ttl_ms=0 if method in ("tools/list", "server/discover") else hint.ttl_ms, scope="private"
    )
    for method, hint in CACHE_HINTS.items()
}


def _server_version() -> str:
    """Our own version for ``serverInfo.version``.

    SDK v1 filled the field with the SDK's version when the server left it
    unset; v2 leaves it empty. Report the distribution version instead so clients
    still see a meaningful build identifier.
    """
    try:
        return metadata.version("unraid-mcp")
    except metadata.PackageNotFoundError:  # pragma: no cover - source checkout only
        from . import __version__

        return __version__


@dataclass
class AppContext:
    """Per-process context shared with every tool call via the lifespan."""

    client: UnraidClient
    settings: Settings
    limiter: CallLimiter
    # Versions probed once at startup (see lifespan). Left None if the probe
    # fails or the fields are absent — never blocks startup. Tools read these to
    # explain capability gaps (see tools/_base.feature_unsupported).
    api_version: str | None = None
    unraid_version: str | None = None
    # The API key's roles from the startup identity check (mutations on only).
    # None when unchecked or the check failed; named in permission errors.
    key_roles: tuple[str, ...] | None = None


# Upper bound on each concurrent startup check; it must never stall startup.
STARTUP_PROBE_TIMEOUT_S = 5.0


async def _probe_versions(client: UnraidClient) -> tuple[str | None, str | None]:
    """Resolve (api_version, unraid_version) via a cheap GraphQL probe.

    Never raises: any failure returns (None, None). Missing keys degrade to
    None so startup is never blocked by an old/limited API build.
    """
    try:
        async with asyncio.timeout(STARTUP_PROBE_TIMEOUT_S):
            data = await client.execute(queries.API_PROBE)
    except TimeoutError:
        log.warning("API version probe timed out; continuing without versions")
        return None, None
    except UnraidError as exc:
        log.warning("API version probe failed; continuing without versions: %s", exc)
        return None, None
    except Exception as exc:  # noqa: BLE001 - startup must never be blocked by the probe
        log.warning("API version probe raised unexpectedly; continuing: %s", exc)
        return None, None
    node: object = data
    for key in ("info", "versions", "core"):
        node = node.get(key) if isinstance(node, dict) else None
    if not isinstance(node, dict):
        return None, None
    api, unraid = node.get("api"), node.get("unraid")
    return (api if isinstance(api, str) else None), (unraid if isinstance(unraid, str) else None)


# Roles that cannot mutate anything (upstream ``Role`` enum descriptions).
_READ_ONLY_ROLES = frozenset({"VIEWER", "GUEST"})


async def _probe_key_roles(client: UnraidClient) -> tuple[str, ...] | None:
    """Best-effort: the API key's roles (same query as ``whoami``), time-bounded.

    Never raises: any failure, including a malformed response, returns None.
    Warns once when every role is read-only, since mutating tools will then
    fail with Forbidden resource.
    """
    try:
        async with asyncio.timeout(STARTUP_PROBE_TIMEOUT_S):
            data = await client.execute(queries.ME)
        me = shape_me(data)
        roles = me.get("roles") if isinstance(me, dict) else None
        if not isinstance(roles, list):
            return None
        key_roles = tuple(r for r in roles if isinstance(r, str))
    except Exception as exc:  # noqa: BLE001 - startup must never be blocked by the check
        log.info("API key identity check failed; continuing: %s", type(exc).__name__)
        return None
    if key_roles and {r.upper() for r in key_roles} <= _READ_ONLY_ROLES:
        log.warning(
            "UNRAID_MCP_ALLOW_MUTATIONS=true but the Unraid API key has only read-only "
            "role(s) (%s): mutating tools will fail with a permission error unless the "
            "key was granted explicit permissions. Use a key with the needed permissions "
            "(e.g. DOCKER update) or the ADMIN role.",
            ", ".join(key_roles),
        )
    return key_roles


async def _no_roles() -> None:
    return None


def _transport_security(settings: Settings) -> TransportSecuritySettings | None:
    """DNS-rebinding protection for the HTTP transport.

    Enabled for localhost binds (the safe default) or whenever the operator has
    provided an explicit host allow-list. For a non-localhost bind without an
    allow-list we leave it off — otherwise legitimate requests to the real
    hostname would be rejected — and rely on the bearer token (cli warns). That
    turns off *Host* checking only: ``Origin`` is enforced on every bind by
    ``origin.OriginValidationMiddleware``, independently of this setting.

    The SDK auto-enables its own localhost allow-list when the app is built with
    ``transport_security=None`` and a localhost ``host``; we always answer for
    the localhost case ourselves so the allow-list also covers the configured
    port, and :func:`http_app` passes the real bind host so the SDK's default
    never fires behind our back on the "leave it off" branch.
    """
    if settings.transport != "streamable-http":
        return None
    if settings.binds_localhost or settings.allowed_hosts:
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=settings.http_allowed_hosts(),
            allowed_origins=settings.http_allowed_origins(),
        )
    return None


def http_app(mcp: MCPServer, settings: Settings) -> Starlette:
    """Build the streamable-HTTP ASGI app for ``mcp``.

    v2 moved the transport knobs out of the constructor, so host and DNS-rebinding
    settings are applied here (and by :meth:`MCPServer.run` for stdio). The
    returned Starlette app owns the session-manager lifespan, which uvicorn runs
    via the outermost app in ``cli._build_http_app`` (our ASGI middlewares pass
    ``lifespan`` scopes straight through).

    ``stateless_http=True`` (MCP spec 2026-07-28) is always on, unconditionally
    — there is no setting to disable it. Note the flag only changes the legacy
    (pre-2026) request path: modern requests are routed to
    ``handle_modern_request`` regardless and were already sessionless with
    ``can_send_request=False``. What the flag buys is sessionless service for
    pre-2026 clients too. The legacy stateless path has no back channel
    (``can_send_request=False`` on the per-request channel,
    ``streamable_http_manager.py:222``), so legacy clients over HTTP never get
    elicitation: destructive tools fall back to confirm-only for them
    (``_base.require_confirmation``). Only 2026-07-28+ clients (via
    ``InputRequiredResult``) and legacy stdio clients are elicited. A legacy client
    that omits ``MCP-Protocol-Version`` on follow-ups is served at the SDK's
    ``DEFAULT_NEGOTIATED_VERSION`` rather than what its ``initialize``
    negotiated — no observable difference on this server's surface today, but
    version-gated SDK behavior could change that. ``json_response`` is
    deliberately left at its default (``False``, SSE-per-response): nothing
    requires pairing it with stateless mode, and flipping it would be an
    unrelated behavior change.
    Evidence for "always on, no flag" (installed ``mcp`` 2.0.0 source):

    - The session manager enters ``app.lifespan(app)`` exactly once for the
      manager's lifetime regardless of ``stateless``, and every per-request
      transport reuses that single ``lifespan_state``
      (``streamable_http_manager.py:145-149,235``) — stateless mode cannot
      trigger the ``build_server`` re-entry guard more than once per process.
    - Pre-2026 ("legacy") clients still work transparently: each stateless
      request builds its connection via ``Connection.from_envelope(...)``
      (``streamable_http_manager.py:228-232``), which unconditionally calls
      ``connection.initialized.set()`` (``connection.py:296``), so
      ``initialize_accepted`` is already true
      (``connection.py:333-337``) before the request's own method runs. A
      legacy client's ``initialize`` is still served correctly (the
      dispatcher special-cases it via ``inline_methods={"initialize"}``,
      ``streamable_http_manager.py:216``, handled in
      ``runner.py:201-202``); the request-gate check that would otherwise
      reject a not-yet-initialized connection
      (``runner.py:211``) never fires, because every stateless connection is
      born pre-initialized. No session ID is ever handed out
      (``mcp_session_id=None``, ``streamable_http_manager.py:202``), which
      legacy clients tolerate as a sessionless server.

    In OAuth mode the SDK adds token checks and the protected resource metadata
    route (``build_server`` configured both). The scope challenge goes last in
    the middleware list, so it runs after authentication and before routing.
    """
    app = mcp.streamable_http_app(
        host=settings.host,
        transport_security=_transport_security(settings),
        stateless_http=True,
    )
    if settings.auth_mode == "oauth":
        app.user_middleware.append(
            Middleware(
                ScopeChallengeMiddleware,
                tool_scopes=enabled_tool_scopes(settings),
                resource_url=auth_settings(settings).resource_server_url,
            )
        )
    return app


def build_server(settings: Settings) -> MCPServer:
    """Construct a configured :class:`MCPServer`. Does not start any transport."""

    # Static resources cannot receive an injected ``Context`` in SDK v2 (only
    # URI templates can), and ``get_context()`` is gone, so the lifespan hands
    # the AppContext to this per-server holder for resource reads to pick up.
    # It is a closure cell, not module state (two servers never share it), and
    # it holds exactly one context: the lifespan refuses concurrent re-entry.
    running: dict[str, AppContext] = {}

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[AppContext]:
        async with httpx.AsyncClient(
            verify=settings.tls_verify(),
            timeout=settings.timeout,
            headers={"user-agent": "unraid-mcp"},
            trust_env=False,
            limits=httpx.Limits(
                max_connections=100, max_keepalive_connections=20, keepalive_expiry=60
            ),
        ) as http:
            client = UnraidClient(
                settings.api_url,
                settings.api_key,
                http,
                host_label=settings.host_for_messages,
                bearer_token=settings.bearer_token,
                timeout=settings.timeout,
                long_timeout=settings.long_timeout,
                max_concurrency=settings.max_concurrency,
            )
            # Both probes never raise, so plain gather is safe; running them
            # together keeps the identity check off the startup critical path.
            (api_version, unraid_version), key_roles = await asyncio.gather(
                _probe_versions(client),
                _probe_key_roles(client) if settings.allow_mutations else _no_roles(),
            )
            log.info(
                "unraid-mcp ready (target=%s, mutations=%s, raw_query=%s, api=%s, unraid=%s)",
                settings.host_for_messages,
                settings.allow_mutations,
                settings.allow_raw_query,
                api_version,
                unraid_version,
            )
            app_context = AppContext(
                client=client,
                settings=settings,
                limiter=CallLimiter(settings.calls_per_minute, settings.mutations_per_minute),
                api_version=api_version,
                unraid_version=unraid_version,
                key_roles=key_roles,
            )
            if "context" in running:
                # One holder per server: a second concurrent lifespan would make
                # resource reads silently use the wrong httpx client, then fail
                # outright when the first lifespan exits. Fail loud instead.
                raise RuntimeError(
                    "unraid-mcp server lifespan entered twice concurrently; "
                    "build a separate server per transport instead"
                )
            running["context"] = app_context
            try:
                yield app_context
            finally:
                running.pop("context", None)

    tools = build_tools(settings)
    rate_limit = RateLimitMiddleware(frozenset(t.name for t in tools if not is_read_only(t)))
    oauth = settings.auth_mode == "oauth"
    enabled = enabled_tools(settings) if oauth else {}

    def instructions_for(visible: Iterable[str]) -> str:
        return build_instructions(settings, {name: enabled[name] for name in visible})

    mcp = MCPServer(
        "unraid",
        title="Unraid",
        website_url="https://github.com/tarakanof/Unraid-MCP",
        icons=[
            Icon(src=f"{_ICON_BASE}/unraid-mcp-256.png", mime_type="image/png", sizes=["256x256"]),
            Icon(src=f"{_ICON_BASE}/unraid-mcp.svg", mime_type="image/svg+xml", sizes=["any"]),
        ],
        instructions=build_instructions(settings),
        version=_server_version(),
        tools=tools,
        # Scopes first: a call the token does not allow is not charged.
        middleware=[
            *([ScopeMiddleware(enabled_tool_scopes(settings), instructions_for)] if oauth else []),
            rate_limit,
        ],
        auth=auth_settings(settings) if oauth else None,
        token_verifier=JWTVerifier(settings) if oauth else None,
        lifespan=lifespan,
        log_level=settings.log_level.upper(),
        cache_hints=OAUTH_CACHE_HINTS if oauth else CACHE_HINTS,
        # Nothing here sends list-changed or resource-updated notifications: the
        # tool/prompt/resource sets are fixed per process and no change feed
        # exists. Don't advertise capabilities we never honour (#196).
        subscriptions=False,
    )
    # Resources are always on (read-only, same fetch_* functions as the read
    # tools). UNRAID_MCP_TOOLS can leave the triage prompt nothing to start from,
    # and then it is not registered.
    register_resources(mcp, settings, lambda: running.get("context"))
    register_prompts(mcp, settings)
    return mcp
