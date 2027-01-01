"""Async GraphQL client for the Unraid API.

This is intentionally generic: it knows how to authenticate, POST a GraphQL
operation, and map transport/HTTP/GraphQL failures onto the package's
exception hierarchy. It has no knowledge of specific Unraid operations — tool
modules own the queries and response shaping. The one schema-wide rule it
applies: results come back with the server prefix dropped from every
``PrefixedID`` (``id``/``containerId`` keys), unless ``strip_prefixes=False``
(the raw-query tool, whose aliases make key-based stripping unsound).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from pydantic import SecretStr

from .config import host_label as safe_host_label
from .errors import (
    UnraidAuthError,
    UnraidBusyError,
    UnraidConnectionError,
    UnraidError,
    UnraidGraphQLError,
    UnraidServerError,
)
from .formatting import strip_server_prefixes
from .logging import get_logger, redact

log = get_logger(__name__)


class UnraidClient:
    """Executes GraphQL operations against an Unraid server.

    The shared ``httpx.AsyncClient`` (with TLS/timeout settings) is supplied by
    the caller so it can be managed by the server lifespan and reused across
    requests for connection pooling.
    """

    def __init__(
        self,
        url: str,
        api_key: SecretStr | str,
        http_client: httpx.AsyncClient,
        *,
        host_label: str | None = None,
        bearer_token: SecretStr | str | None = None,
        timeout: float = 30.0,
        long_timeout: float = 600.0,
        max_concurrency: int = 8,
    ) -> None:
        self._url = url
        self._key = api_key.get_secret_value() if isinstance(api_key, SecretStr) else api_key
        token = (
            bearer_token.get_secret_value() if isinstance(bearer_token, SecretStr) else bearer_token
        )
        self._secrets = (self._key, token)
        self._http = http_client
        self._host = host_label or safe_host_label(url)
        self.timeout = timeout
        self.long_timeout = long_timeout
        self._max_concurrency = max_concurrency
        self._slots = asyncio.Semaphore(max_concurrency)

    @property
    def secrets(self) -> tuple[str | None, ...]:
        """Configured secrets (API key, bearer token) for scrubbing output."""
        return self._secrets

    @property
    def long_request_timeout(self) -> httpx.Timeout:
        """Timeout for slow, synchronous mutations: only *read* is long, so
        connect/write/pool still fail fast on an unreachable server."""
        return httpx.Timeout(self.timeout, read=self.long_timeout)

    @asynccontextmanager
    async def request_slot(self) -> AsyncIterator[None]:
        """Hold one of the slots that cap simultaneous requests to Unraid.

        Waits up to ``timeout`` for a slot, then raises :class:`UnraidBusyError`
        with nothing sent. The request's own timeout starts once it has the slot.

        Take a slot around a single request only (every ``execute`` does) and never
        call ``execute`` while holding one: a holder that waits for a second slot
        could deadlock.
        """
        try:
            async with asyncio.timeout(self.timeout):
                await self._slots.acquire()
        except TimeoutError:
            raise UnraidBusyError(
                f"Too many requests to Unraid at {self._host} are already running (limit "
                f"{self._max_concurrency}); no slot came free within {self.timeout:g} s. This "
                "request was not sent. Retry once other calls have finished."
            ) from None
        try:
            yield
        finally:
            self._slots.release()

    async def execute(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        timeout: float | httpx.Timeout | None = None,
        strip_prefixes: bool = True,
    ) -> dict[str, Any]:
        """Run a GraphQL operation and return its ``data`` object.

        ``timeout`` overrides the shared client's timeout for this request only
        (``None`` keeps the default). Pass it for long-running mutations; a read
        timeout then reports that the operation may still be running.

        Raises an :class:`~unraid_mcp.errors.UnraidError` subclass on failure.
        Configured secrets are scrubbed from data and errors; ``PrefixedID``
        values come back without the server prefix unless ``strip_prefixes`` is
        False.
        """
        data, _ = await self.execute_with_errors(
            query, variables, timeout=timeout, strip_prefixes=strip_prefixes
        )
        return data

    async def execute_with_errors(
        self,
        query: str,
        variables: dict[str, Any] | None = None,
        *,
        timeout: float | httpx.Timeout | None = None,
        strip_prefixes: bool = True,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Return data and redacted partial errors; raise on total query failure."""
        try:
            data, errors = await self._execute(query, variables, timeout)
        except UnraidError as exc:
            message = redact(str(exc), self._secrets)
            if isinstance(exc, UnraidGraphQLError):
                raise UnraidGraphQLError(
                    message, errors=redact(exc.errors, self._secrets)
                ) from None
            raise type(exc)(message) from None
        # The server prefix on every `PrefixedID` is constant noise; upstream
        # takes the bare id on input, so typed queries only see bare ids (#174).
        return (strip_server_prefixes(data) if strip_prefixes else data), errors

    @staticmethod
    def _has_graphql_errors(response: httpx.Response) -> bool:
        """True when a 4xx body is a JSON object with a non-empty ``errors`` list."""
        try:
            body = response.json()
        except ValueError:
            return False
        return (
            isinstance(body, dict) and isinstance(body.get("errors"), list) and bool(body["errors"])
        )

    async def _execute(
        self, query: str, variables: dict[str, Any] | None, timeout: float | httpx.Timeout | None
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        try:
            async with self.request_slot():
                response = await self._http.post(
                    self._url,
                    json={"query": query, "variables": variables or {}},
                    headers={"x-api-key": self._key, "content-type": "application/json"},
                    timeout=httpx.USE_CLIENT_DEFAULT if timeout is None else timeout,
                )
        except httpx.TimeoutException as exc:
            if timeout is not None and isinstance(exc, httpx.ReadTimeout):
                raise UnraidConnectionError(
                    f"Timed out waiting for Unraid at {self._host} to finish a long-running "
                    "operation. It may still be running on the server: check its status "
                    "(e.g. container/array state) before retrying."
                ) from exc
            raise UnraidConnectionError(
                f"Timed out talking to Unraid at {self._host}. Is the server up and reachable?"
            ) from exc
        except httpx.TransportError as exc:
            raise UnraidConnectionError(
                f"Could not connect to Unraid at {self._host}. "
                "Check UNRAID_API_URL and the network."
            ) from exc

        if 300 <= response.status_code < 400:
            location = response.headers.get("location")
            hint = "If this is an http→https redirect, change UNRAID_API_URL to https://..."
            if location:
                scheme = location.partition("://")[0].lower()
                if scheme in ("http", "https") and "://" in location:
                    raise UnraidConnectionError(
                        f"Unraid responded with a redirect (HTTP {response.status_code}) to "
                        f"{scheme}://{safe_host_label(location)}. This client does not follow "
                        f"redirects. {hint}"
                    )
            raise UnraidConnectionError(
                f"Unraid responded with a redirect (HTTP {response.status_code}) from "
                f"{self._host}. This client does not follow redirects. {hint}"
            )
        if response.status_code in (401, 403):
            raise UnraidAuthError(
                "Authentication failed (HTTP "
                f"{response.status_code}). Check UNRAID_API_KEY and that the key's "
                "roles/permissions allow this operation."
            )
        if response.status_code >= 500:
            raise UnraidServerError(
                f"Unraid returned a server error (HTTP {response.status_code}) from {self._host}."
            )
        client_error = response.status_code >= 400
        if client_error and not self._has_graphql_errors(response):
            raise UnraidServerError(f"Unexpected HTTP {response.status_code} from {self._host}.")

        try:
            payload = redact(response.json(), self._secrets)
        except ValueError as exc:
            raise UnraidServerError(
                f"Unraid returned a non-JSON response (HTTP {response.status_code}) "
                f"from {self._host}."
            ) from exc

        envelope_hint = "Check the Unraid API response and server logs."
        if not isinstance(payload, dict):
            raise UnraidServerError(
                f"Invalid GraphQL envelope: expected a JSON object. {envelope_hint}"
            )
        data = payload.get("data")
        if data is not None and not isinstance(data, dict):
            raise UnraidServerError(
                f"Invalid GraphQL envelope: data must be an object or null. {envelope_hint}"
            )
        raw_errors = payload.get("errors")
        if raw_errors is None:
            raw_errors = []
        if not isinstance(raw_errors, list):
            raise UnraidServerError(
                f"Invalid GraphQL envelope: errors must be a list. {envelope_hint}"
            )
        errors: list[dict[str, Any]] = []
        if raw_errors:
            # The whole response was scrubbed above, including structured error
            # details; coercion runs on that scrubbed payload.
            errors = [e if isinstance(e, dict) else {"message": str(e)} for e in raw_errors]
            messages = "; ".join(str(e.get("message", "unknown error")) for e in errors)
            # Unraid rejects validation failures and request limits as HTTP 400
            # with the reason in the GraphQL envelope: never partial success.
            if client_error or data is None or all(value is None for value in data.values()):
                raise UnraidGraphQLError(f"GraphQL error: {messages}", errors=errors)
            # Partial success — Unraid returned some data plus non-fatal errors
            # (e.g. an optional field unavailable on this build). Surface a
            # warning and return what we got.
            log.warning("GraphQL returned partial errors: %s", messages)

        return data or {}, errors
