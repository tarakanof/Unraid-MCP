"""``unraid-watch-events``: Unraid changes as JSON lines on stdout.

A standalone process, separate from the MCP server. It keeps one
``graphql-transport-ws`` connection open, subscribes to the streams in
:data:`STREAMS` and prints one compact JSON object per change. A consumer reads the
lines from a pipe. The format is documented in ``docs/events.md``.

Events are hints and never the full picture: the API drops whatever happens while
nobody is connected, and some builds announce a change without its data. A
``resync`` line tells the consumer when to read the current state itself.

Secrets: the API key travels only inside ``connection_init``. Every received frame is
redacted before use, and server error text goes to the log (stderr), never to stdout.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import ssl
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from random import SystemRandom
from typing import Any

import httpx

from . import queries, subscriptions
from .client import UnraidClient
from .config import Settings, load_settings
from .errors import UnraidAuthError, UnraidConfigError, UnraidConnectionError, UnraidError
from .formatting import array_disk_health, sanitize_control, strip_server_prefixes
from .logging import configure_logging, get_logger, redact
from .subscriptions import _AUTH_CLOSE_CODES, WSClosed, WSTransport, bounded

log = get_logger(__name__)
_jitter = SystemRandom().uniform

FORMAT_VERSION = 1
HANDSHAKE_TIMEOUT_S = 15.0
SEND_TIMEOUT_S = 10.0
# The protocol does not acknowledge a subscribe. Waiting this long before the first
# ``resync`` lets refusals arrive, and lets the consumer's read follow the subscribe.
SETTLE_S = 2.0
# Shortest gap between ``resync`` lines on one connection.
RESYNC_INTERVAL_S = 60.0
BACKOFF_INITIAL_S = 1.0
BACKOFF_MAX_S = 60.0
# A connection that lasted this long was healthy: the next failure starts over at the
# initial delay. Shorter ones keep backing off, so a flapping server is not hammered.
STABLE_AFTER_S = 60.0
MAX_TEXT_CHARS = 500

Emit = Callable[[dict[str, Any]], None]


class ConsumerGone(Exception):
    """Writing to stdout failed, usually because the reader closed the pipe.

    Not an ``OSError``: ``open_ws`` would report that as a lost Unraid connection.
    """


# ── Streams ───────────────────────────────────────────────────────────────────


def _text(value: Any) -> Any:
    value = sanitize_control(value)
    if isinstance(value, str) and len(value) > MAX_TEXT_CHARS:
        return value[:MAX_TEXT_CHARS] + "…"
    return value


def _shape_notification(n: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": _text(n.get("id")),
        "importance": n.get("importance"),
        "title": _text(n.get("title")),
        "subject": _text(n.get("subject")),
        "description": _text(n.get("description")),
        "timestamp": n.get("timestamp"),
    }


def _shape_ups(u: dict[str, Any]) -> dict[str, Any]:
    battery = u.get("battery") or {}
    return {
        "id": _text(u.get("id")),
        "name": _text(u.get("name")),
        "status": _text(u.get("status")),
        "battery_health": _text(battery.get("health")),
        "charge_percent": battery.get("chargeLevel"),
        "runtime_s": battery.get("estimatedRuntime"),
        "load_percent": (u.get("power") or {}).get("loadPercentage"),
    }


def _shape_parity(p: dict[str, Any]) -> dict[str, Any]:
    fields = ("status", "errors", "paused", "running", "correcting", "date")
    volatile = ("progress", "duration", "speed")
    return {k: p[k] for k in (*fields, *volatile) if k in p}


def _shape_array(a: dict[str, Any]) -> dict[str, Any]:
    disks = [d for group in ("parities", "disks", "caches") for d in a.get(group) or [] if d]
    return {
        "state": a.get("state"),
        "problem_disks": [
            {
                "slot": d.get("idx"),
                "name": _text(d.get("name")),
                "status": d.get("status"),
                "errors": d.get("numErrors"),
            }
            for d in disks
            if array_disk_health(d.get("status")) not in ("healthy", "empty") or d.get("numErrors")
        ],
        "parity_check": _shape_parity(a.get("parityCheckStatus") or {}),
    }


@dataclass(frozen=True)
class Stream:
    """One subscription: its operation, its root field, and how to print its payload."""

    query: str
    field: str
    shape: Callable[[dict[str, Any]], dict[str, Any]]
    # State streams repeat themselves, so an unchanged reading is dropped. Every
    # notification is its own event.
    only_changes: bool = True


STREAMS: dict[str, Stream] = {
    "notification": Stream(
        queries.NOTIFICATION_ADDED_EVENTS,
        "notificationAdded",
        _shape_notification,
        only_changes=False,
    ),
    "ups": Stream(queries.UPS_EVENTS, "upsUpdates", _shape_ups),
    "array": Stream(queries.ARRAY_EVENTS, "arraySubscription", _shape_array),
    "parity": Stream(queries.PARITY_EVENTS, "parityHistorySubscription", _shape_parity),
}

# Readings that move all the time. They are printed, but alone never cause an event.
_VOLATILE = {"progress", "duration", "speed", "charge_percent", "runtime_s", "load_percent"}


def _comparable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _comparable(v) for k, v in value.items() if k not in _VOLATILE}
    return value


# ── Output ────────────────────────────────────────────────────────────────────


def write_line(event: dict[str, Any]) -> None:
    """Print one event. Blocks while the pipe is full, so nothing piles up in memory."""
    line = {"v": FORMAT_VERSION, "at": datetime.now(UTC).isoformat(timespec="seconds"), **event}
    try:
        print(json.dumps(line, separators=(",", ":")), flush=True)
    except OSError:
        raise ConsumerGone from None


# ── One connection ────────────────────────────────────────────────────────────


class _Session:
    """Drives one open connection until it fails or the task is cancelled."""

    def __init__(
        self,
        transport: WSTransport,
        *,
        api_key: str,
        secrets: Sequence[str | None],
        emit: Emit,
        reason: str,
    ) -> None:
        self._transport = transport
        self._api_key = api_key
        self._secrets = secrets
        self._emit = emit
        self._reason = reason
        self._active = dict.fromkeys(STREAMS)  # insertion-ordered set
        self._seen: dict[str, Any] = {}
        # Streams to name in the next ``resync``, and when it is due (None: not planned).
        self._stale: set[str] = set(STREAMS)
        self._resync_at: float | None = None
        self._last_resync: float | None = None

    async def run(self) -> None:
        """Never returns normally: raises an ``UnraidError`` once the connection is lost."""
        loop = asyncio.get_running_loop()
        try:
            await self._handshake()
            for name, stream in STREAMS.items():
                await self._send(
                    {"id": name, "type": "subscribe", "payload": {"query": stream.query}}
                )
            self._resync_at = loop.time() + SETTLE_S
            while True:
                if self._resync_at is not None and loop.time() >= self._resync_at:
                    self._resync(loop.time())
                try:
                    async with asyncio.timeout_at(self._resync_at):
                        msg = await self._recv()
                except TimeoutError:
                    continue  # the resync is due
                await self._handle(msg, loop.time())
        except WSClosed as exc:
            if exc.code in _AUTH_CLOSE_CODES:
                raise UnraidAuthError("Unraid rejected the API key for subscriptions.") from None
            raise UnraidConnectionError("Unraid closed the event connection.") from None

    async def _send(self, message: dict[str, Any]) -> None:
        try:
            await bounded(self._transport.send(json.dumps(message)), SEND_TIMEOUT_S)
        except TimeoutError:
            raise UnraidConnectionError("Sending to the event connection timed out.") from None

    async def _recv(self) -> dict[str, Any]:
        raw = await self._transport.recv()
        try:
            msg = json.loads(raw)
        except ValueError:
            msg = None
        if not isinstance(msg, dict):
            raise UnraidConnectionError("Unraid sent an invalid subscription frame.")
        return redact(msg, self._secrets)

    async def _handshake(self) -> None:
        # The only place the API key is sent.
        await self._send({"type": "connection_init", "payload": {"x-api-key": self._api_key}})
        try:
            ack = await bounded(self._recv(), HANDSHAKE_TIMEOUT_S)
        except TimeoutError:
            raise UnraidConnectionError(
                "Unraid did not acknowledge the event connection."
            ) from None
        if ack.get("type") in ("connection_error", "error"):
            raise UnraidAuthError("Unraid rejected the API key for subscriptions.")
        if ack.get("type") != "connection_ack":
            raise UnraidConnectionError("Unraid sent an unexpected first subscription frame.")

    async def _handle(self, msg: dict[str, Any], now: float) -> None:
        mtype, name = msg.get("type"), msg.get("id")
        if mtype == "ping":
            await self._send({"type": "pong"})
        elif not isinstance(name, str) or name not in self._active:
            return  # a late frame of a refused stream, or a type we don't know
        elif mtype == "next":
            payload = msg.get("payload")
            payload = payload if isinstance(payload, dict) else {}
            if payload.get("errors") and "data" not in payload:
                # A request error: the subscribe itself was refused.
                self._drop(name, payload["errors"])
            else:
                self._event(name, payload, now)
        elif mtype in ("error", "complete"):
            self._drop(name, msg.get("payload"))

    def _event(self, name: str, payload: dict[str, Any], now: float) -> None:
        stream = STREAMS[name]
        frame = payload.get("data")
        value = frame.get(stream.field) if isinstance(frame, dict) else None
        if payload.get("errors") or not isinstance(value, dict):
            # Partial readings must not replace the last complete state (docs/events.md).
            log.debug("%s event without data: %s", name, _text(str(payload.get("errors"))))
            self._stale.add(name)
            if self._resync_at is None:
                earliest = now if self._last_resync is None else self._last_resync
                self._resync_at = max(now, earliest + RESYNC_INTERVAL_S)
            return
        data = stream.shape(strip_server_prefixes(value))
        if stream.only_changes:
            comparable = _comparable(data)
            if self._seen.get(name) == comparable:
                return
            self._seen[name] = comparable
        self._emit({"type": "event", "stream": name, "data": data})

    def _drop(self, name: str, detail: Any) -> None:
        log.warning("Unraid ended the %s stream: %s", name, _text(str(detail)))
        if self._last_resync is not None:
            # It worked until now. A new connection reports the coverage that is left.
            raise UnraidConnectionError(f"Unraid ended the {name} stream.")
        del self._active[name]
        if not self._active:
            raise UnraidConnectionError(
                "Unraid refused every event stream. Check the API key's permissions."
            )

    def _resync(self, now: float) -> None:
        self._emit(
            {
                "type": "resync",
                "reason": self._reason,
                "streams": [s for s in STREAMS if s in self._stale],
                "unavailable": [s for s in STREAMS if s not in self._active],
            }
        )
        self._reason = "change"
        self._stale.clear()
        self._resync_at = None
        self._last_resync = now


# ── Reconnect loop ────────────────────────────────────────────────────────────


async def watch(
    client: UnraidClient,  # only its request slot: this path opens its own socket
    settings: Settings,
    *,
    emit: Emit = write_line,
    connect: Any = None,
    sleep: Callable[[float], Any] = asyncio.sleep,
) -> None:
    """Print events until cancelled, reconnecting with backoff.

    Raises :class:`UnraidAuthError` if the key is rejected (retrying cannot help) and
    :class:`ConsumerGone` when stdout is closed. ``connect`` and ``sleep`` are
    injectable for tests.
    """
    open_conn = connect or subscriptions.open_ws
    loop = asyncio.get_running_loop()
    ssl_context = settings.ssl_context()
    delay = BACKOFF_INITIAL_S
    connected_before = False
    reported_down = False

    def _emit(event: dict[str, Any]) -> None:
        nonlocal connected_before, reported_down
        emit(event)
        if event["type"] == "resync":
            connected_before, reported_down = True, False

    while True:
        started = loop.time()
        try:
            async with (
                client.request_slot(),
                open_conn(
                    settings.ws_url(), ssl_context, open_timeout=HANDSHAKE_TIMEOUT_S
                ) as transport,
            ):
                await _Session(
                    transport,
                    api_key=settings.api_key.get_secret_value(),
                    secrets=client.secrets,
                    emit=_emit,
                    reason="reconnect" if connected_before else "start",
                ).run()
        except UnraidAuthError:
            emit({"type": "disconnected", "error": "auth", "retrying": False})
            raise
        except (UnraidError, TimeoutError) as exc:
            log.warning("Event connection lost: %s", redact(str(exc), client.secrets))
        if not reported_down:
            # Once per outage, however many attempts it takes.
            emit({"type": "disconnected", "error": "connection", "retrying": True})
            reported_down = True
        if loop.time() - started >= STABLE_AFTER_S:
            delay = BACKOFF_INITIAL_S
        await sleep(delay * _jitter(0.5, 1.0))
        delay = min(delay * 2, BACKOFF_MAX_S)


# ── Command line ──────────────────────────────────────────────────────────────


async def _run(settings: Settings) -> None:
    task = asyncio.current_task()
    if task is None:
        raise RuntimeError("The event watcher needs an asyncio task.")
    for sig in (signal.SIGINT, signal.SIGTERM):
        # Windows has no loop signal handlers; Ctrl-C still works there.
        with contextlib.suppress(NotImplementedError):
            asyncio.get_running_loop().add_signal_handler(sig, task.cancel)
    # No HTTP request is made. The client supplies the request slot and the secrets.
    async with httpx.AsyncClient(verify=settings.tls_verify(), trust_env=False) as http:
        client = UnraidClient(
            settings.api_url,
            settings.api_key,
            http,
            host_label=settings.host_for_messages,
            bearer_token=settings.bearer_token,
            timeout=settings.timeout,
            max_concurrency=settings.max_concurrency,
        )
        await watch(client, settings)


def main(argv: Sequence[str] | None = None) -> int:
    """Return 0 when stopped by a signal, 1 on a configuration, key or stdout failure."""
    argparse.ArgumentParser(
        prog="unraid-watch-events",
        description="Print Unraid events as JSON lines on stdout. Logs go to stderr. "
        "Configured by the same UNRAID_* environment variables as unraid-mcp.",
    ).parse_args(argv)
    configure_logging(level="INFO", api_key=os.environ.get("UNRAID_API_KEY"))
    try:
        settings = load_settings()
    except UnraidConfigError as exc:
        log.error("%s", exc)
        return 1
    token = settings.bearer_token
    configure_logging(
        settings.log_level,
        settings.api_key.get_secret_value(),
        secrets=[token.get_secret_value()] if token else [],
    )
    try:
        asyncio.run(_run(settings))
    except (asyncio.CancelledError, KeyboardInterrupt):
        log.info("Stopped.")
        return 0
    except UnraidAuthError as exc:
        log.error("%s Check UNRAID_API_KEY and its permissions.", exc)
    except ConsumerGone:
        # Python flushes stdout at exit and would fail on the closed pipe again.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        log.error("Could not write to stdout: the process reading it has gone.")
    except (OSError, ssl.SSLError):
        log.error("Could not load the TLS settings. Check UNRAID_CA_BUNDLE.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
