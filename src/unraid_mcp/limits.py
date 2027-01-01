"""Call budgets for ``tools/call``: a token bucket for all calls, one for changes.

The MCP spec requires servers to rate limit tool invocations. The budgets belong
to one running server (the lifespan creates a :class:`CallLimiter`), so every
client of that process shares them: HTTP clients all present the same bearer
token and the transport is stateless, so there is no caller identity to split
them by. Separate processes and replicas each have their own.

The cap on simultaneous Unraid requests is separate and lives in
:meth:`unraid_mcp.client.UnraidClient.request_slot`, around each request, so one
call that fans out counts once here and once per request there.
"""

from __future__ import annotations

import math
import secrets
import time
from collections.abc import Callable
from typing import Any

from mcp.server import MethodHandler, MethodMiddleware
from mcp.server.context import ServerRequestContext
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    InputRequiredResult,
    Result,
    TextContent,
)

from .logging import get_logger

log = get_logger(__name__)

Clock = Callable[[], float]

_WINDOW_S = 60.0
# How long an answered approval form stays paid for. Longer than the SDK's own
# 600 s limit on ``requestState``, which therefore decides when a form expires.
_PASS_TTL_S = 660.0


class _Bucket:
    """Holds up to ``per_minute`` tokens and refills evenly at that rate."""

    def __init__(self, per_minute: int, now: float) -> None:
        self.per_minute = per_minute
        self._tokens = float(per_minute)
        self._updated = now

    def wait_s(self, now: float) -> float:
        """Seconds until a token is available (0 when one is)."""
        rate = self.per_minute / _WINDOW_S
        refilled = self._tokens + (now - self._updated) * rate
        self._tokens = min(float(self.per_minute), refilled)
        self._updated = now
        # The tolerance keeps float rounding from refusing a caller that waited
        # exactly as long as it was told to.
        return 0.0 if self._tokens >= 1 - 1e-9 else (1 - self._tokens) / rate

    def take(self) -> None:
        self._tokens = max(0.0, self._tokens - 1)


class CallLimiter:
    """The call and change budgets of one running server.

    Nothing here awaits, so each check-and-charge is atomic on the event loop.
    """

    def __init__(
        self, calls_per_minute: int, mutations_per_minute: int, *, clock: Clock = time.monotonic
    ) -> None:
        self._clock = clock
        now = clock()
        self._calls = _Bucket(calls_per_minute, now)
        self._mutations = _Bucket(mutations_per_minute, now)
        # Unanswered approval forms: pass -> expiry, oldest first. Each one cost
        # a call and a change, so the budgets bound how many can exist.
        self._passes: dict[str, float] = {}

    def charge(self, *, mutating: bool) -> str | None:
        """Charge one call, or return why it is refused (charging nothing)."""
        now = self._clock()
        buckets = [(self._calls, "tool calls")]
        if mutating:
            buckets.append((self._mutations, "calls to tools that change the server"))
        waits = [(bucket.wait_s(now), bucket, what) for bucket, what in buckets]
        wait, bucket, what = max(waits, key=lambda item: item[0])
        if wait > 0:
            return (
                f"Rate limit reached: this server accepts {bucket.per_minute} {what} per "
                "minute, shared by all its clients. Nothing was sent to Unraid. "
                f"Retry in {math.ceil(wait)} s."
            )
        for bucket, _ in buckets:
            bucket.take()
        return None

    def issue_pass(self) -> str:
        """A single-use pass for the call that returns an answered approval form."""
        now = self._clock()
        while self._passes and next(iter(self._passes.values())) <= now:
            del self._passes[next(iter(self._passes))]
        token = secrets.token_hex(8)
        self._passes[token] = now + _PASS_TTL_S
        return token

    def redeem_pass(self, token: str) -> bool:
        """Use up ``token``; false if it is unknown, expired or already used."""
        return self._passes.pop(token, -math.inf) > self._clock()


class RateLimitMiddleware(MethodMiddleware):
    """Refuses ``tools/call`` over budget before the tool or any resolver runs.

    On MCP 2026-07-28 an approval form ends the first call, and the client's
    answer arrives as a second one. That second call is already paid for: the
    first puts a pass in front of the SDK's ``requestState``, which the SDK seals
    against tampering and binds to the same tool and arguments. A pass works once,
    because the sealed state itself can be replayed until it expires, and each
    replay of an approved change must cost a change.
    """

    def __init__(self, mutating_tools: frozenset[str]) -> None:
        self._mutating_tools = mutating_tools

    async def on_call_tool(
        self,
        ctx: ServerRequestContext[Any],
        params: CallToolRequestParams,
        call_next: MethodHandler[CallToolRequestParams, Result],
    ) -> Result:
        limiter: CallLimiter = ctx.lifespan_context.limiter
        paid = False
        if params.request_state is not None:
            token, _, params.request_state = params.request_state.partition(":")
            paid = limiter.redeem_pass(token)
        if not paid:
            refusal = limiter.charge(mutating=params.name in self._mutating_tools)
            if refusal is not None:
                log.info("Tool call refused: %s", refusal)
                return CallToolResult(
                    content=[TextContent(type="text", text=refusal)], is_error=True
                )
        result = await call_next(ctx, params)
        if isinstance(result, InputRequiredResult) and result.request_state is not None:
            # No pass after a paid answer: a client that keeps failing to answer
            # the form pays for the next attempt.
            token = "" if paid else limiter.issue_pass()
            result.request_state = f"{token}:{result.request_state}"
        return result
