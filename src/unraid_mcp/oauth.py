"""OAuth mode for the streamable-HTTP transport (``UNRAID_MCP_AUTH_MODE=oauth``).

This server is a resource server only, as in the MCP 2026-07-28 authorization
spec: an external authorization server signs users in and issues JWT access
tokens. The SDK extracts the token, answers 401 with the discovery challenge and
serves the protected resource metadata (RFC 9728). This module adds the rest:

- :class:`JWTVerifier` checks signature, issuer, audience and expiry;
- :class:`ScopeMiddleware` enforces scopes on every MCP message, and hides the
  tools the caller may not use;
- :class:`ScopeChallengeMiddleware` turns a tool call that lacks a scope into the
  HTTP 403 challenge clients need to ask for more. It only reports: whatever it
  cannot parse still meets :class:`ScopeMiddleware`.

Everything fails closed: no token, an unreachable key set or an unknown claim
shape means no access. The access token is never logged or sent anywhere.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

import anyio.to_thread
import jwt
from jwt.exceptions import ExpiredSignatureError, PyJWKClientConnectionError, PyJWTError
from mcp.server import MethodHandler, MethodMiddleware
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser, RequireAuthMiddleware
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.routes import build_resource_metadata_url
from mcp.server.auth.settings import AuthSettings
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.transport_security import (
    DEFAULT_MAX_REQUEST_BODY_SIZE,
    RequestBodyLimitMiddleware,
)
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_REQUEST, ListToolsResult, PaginatedRequestParams

from .logging import get_logger

if TYPE_CHECKING:
    from pydantic import AnyHttpUrl
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from .config import Settings

log = get_logger(__name__)

# Every token needs READ_SCOPE. The others add a tier to it (see tools._TIERS);
# none implies another, so a token carries each scope it uses.
READ_SCOPE = "unraid:read"
WRITE_SCOPE = "unraid:write"
DANGEROUS_SCOPE = "unraid:dangerous"
RAW_SCOPE = "unraid:raw"

# Asymmetric only: with HS* the published key would double as a signing secret.
_ALGORITHMS = [
    *("RS256", "RS384", "RS512", "PS256", "PS384", "PS512"),
    *("ES256", "ES384", "ES512", "EdDSA"),
]
# Clock skew allowed for "not yet valid" tokens, never for expired ones.
_LEEWAY_S = 30
_JWKS_TIMEOUT_S = 10
_JWKS_RETRY_S = 5


def auth_settings(settings: Settings) -> AuthSettings:
    """The SDK's view of the OAuth settings (``auth_mode`` must be ``oauth``).

    Only the read scope is advertised: a client asks for more when a call needs
    it, or when its user configures it to.
    """
    return AuthSettings(
        issuer_url=settings.oauth_issuer,  # type: ignore[arg-type]
        resource_server_url=settings.oauth_resource_url,  # type: ignore[arg-type]
        required_scopes=[READ_SCOPE],
        scopes_supported=[READ_SCOPE],
        validate_token_resource=True,
    )


class _KeySet(jwt.PyJWKClient):
    """PyJWT's caching key-set client, which also pauses after a failed fetch.

    PyJWT limits refetches only after a success. Without the pause, requests with
    made-up tokens would queue one fetch each while the key set is unreachable.
    """

    _retry_at = 0.0

    def fetch_data(self) -> Any:
        if time.monotonic() < self._retry_at:
            raise PyJWKClientConnectionError("the last fetch failed moments ago")
        try:
            return super().fetch_data()
        except Exception as exc:
            self._retry_at = time.monotonic() + _JWKS_RETRY_S
            log.warning(
                "Could not read UNRAID_MCP_OAUTH_JWKS_URL, so access tokens are refused: %s",
                str(exc)[:300],
            )
            raise


class JWTVerifier(TokenVerifier):
    """Accepts JWT access tokens that the configured issuer made for this server."""

    def __init__(self, settings: Settings) -> None:
        self._issuer = settings.oauth_issuer
        self._resource = settings.oauth_resource_url
        self._keys = _KeySet(
            settings.oauth_jwks_url or "",
            headers={"User-Agent": "unraid-mcp", "Accept": "application/json"},
            timeout=_JWKS_TIMEOUT_S,
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            # Blocking I/O when the cached key set is missing, stale or lacks the key.
            key = await anyio.to_thread.run_sync(self._keys.get_signing_key_from_jwt, token)
            claims = jwt.decode(
                token,
                key,
                algorithms=_ALGORITHMS,
                audience=self._resource,
                issuer=self._issuer,
                leeway=_LEEWAY_S,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
            expires_at = int(claims["exp"])
            if expires_at <= time.time():  # PyJWT's check allows the leeway
                raise ExpiredSignatureError
        except (PyJWTError, ValueError, OSError, RecursionError) as exc:
            # The type names the reason; the text may quote the token's header.
            log.info("Access token refused: %s", type(exc).__name__)
            return None
        clients = (claims.get(name) for name in ("client_id", "azp", "cid"))
        return AccessToken(
            token=token,
            client_id=next((c for c in clients if isinstance(c, str)), "unknown"),
            scopes=_scopes(claims),
            expires_at=expires_at,
            resource=self._resource,
            subject=claims["sub"],
            # With client and subject, the identity the SDK binds approvals to.
            claims={"iss": claims["iss"]},
        )


def _scopes(claims: Mapping[str, Any]) -> list[str]:
    """``scope`` (RFC 9068), or ``scp`` as some servers call it; string or list."""
    value = claims.get("scope", claims.get("scp"))
    if isinstance(value, str):
        return value.split()
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    return []


def _required_scopes(
    tool_scopes: Mapping[str, tuple[str, ...]], method: object, params: object
) -> tuple[str, ...]:
    """The scopes one MCP message needs. Unknown tools need only the base scope:
    the SDK reports them as unknown."""
    if method == "tools/call" and isinstance(params, Mapping):
        name = params.get("name")
        if isinstance(name, str):
            return tool_scopes.get(name, (READ_SCOPE,))
    return (READ_SCOPE,)


class ScopeMiddleware(MethodMiddleware):
    """Refuses MCP messages the caller's scopes don't cover and hides what they
    don't allow from ``tools/list`` and the server instructions.

    Resources and prompts need the read scope, like every other message.
    """

    def __init__(
        self,
        tool_scopes: Mapping[str, tuple[str, ...]],
        instructions_for: Callable[[list[str]], str],
    ) -> None:
        self._tool_scopes = tool_scopes
        self._instructions_for = instructions_for

    def _visible(self) -> list[str]:
        granted = _granted()
        return [name for name, needed in self._tool_scopes.items() if granted.issuperset(needed)]

    async def __call__(self, ctx: ServerRequestContext[Any], call_next: CallNext) -> HandlerResult:
        needed = _required_scopes(self._tool_scopes, ctx.method, ctx.params)
        if not _granted().issuperset(needed):
            raise MCPError(INVALID_REQUEST, f"Insufficient scope: this needs {' '.join(needed)}")
        result = await super().__call__(ctx, call_next)
        if ctx.method in ("initialize", "server/discover"):
            instructions = self._instructions_for(self._visible())
            if isinstance(result, Mapping):
                return {**result, "instructions": instructions}
            return result.model_copy(update={"instructions": instructions})
        return result

    async def on_list_tools(
        self,
        ctx: ServerRequestContext[Any],
        params: PaginatedRequestParams,
        call_next: MethodHandler[PaginatedRequestParams, ListToolsResult],
    ) -> ListToolsResult:
        result = await call_next(ctx, params)
        visible = frozenset(self._visible())
        result.tools = [tool for tool in result.tools if tool.name in visible]
        return result


def _granted() -> frozenset[str]:
    token = get_access_token()
    return frozenset(token.scopes) if token else frozenset()


class ScopeChallengeMiddleware:
    """Answers a tool call that lacks a scope with HTTP 403 and the challenge that
    names every scope it needs. Runs after the SDK has authenticated the request."""

    def __init__(
        self,
        app: ASGIApp,
        tool_scopes: Mapping[str, tuple[str, ...]],
        resource_url: AnyHttpUrl,
    ) -> None:
        self._app = app
        self._tool_scopes = tool_scopes
        self._metadata_url = build_resource_metadata_url(resource_url)
        # Reads the whole body, up to the transport's own limit, into one message.
        self._with_body = RequestBodyLimitMiddleware(self._check, DEFAULT_MAX_REQUEST_BODY_SIZE)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Anonymous requests go on to the SDK's 401, unread.
        authenticated = isinstance(scope.get("user"), AuthenticatedUser)
        inspect = scope["type"] == "http" and scope["method"] == "POST" and authenticated
        await (self._with_body if inspect else self._app)(scope, receive, send)

    async def _check(self, scope: Scope, receive: Receive, send: Send) -> None:
        first: Message | None = await receive()

        async def replay() -> Message:
            nonlocal first
            if first is None:
                return await receive()
            message, first = first, None
            return message

        try:
            body = json.loads(first.get("body", b""))
        except (ValueError, RecursionError):
            body = None
        message = body if isinstance(body, dict) else {}
        needed = _required_scopes(self._tool_scopes, message.get("method"), message.get("params"))
        guard = RequireAuthMiddleware(self._app, list(needed), self._metadata_url)
        await guard(scope, replay, send)


class SingleAuthorizationMiddleware:
    """Drops ambiguous credentials: with several ``Authorization`` headers, a proxy
    could have checked another one than the SDK reads, so none of them counts."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = scope.get("headers") or []
        others = [(k, v) for k, v in headers if k.lower() != b"authorization"]
        if len(headers) - len(others) > 1:
            scope = {**scope, "headers": others}
        await self._app(scope, receive, send)
