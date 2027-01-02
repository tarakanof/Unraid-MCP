"""``unraid-watch-events``: event shaping, resync signals, reconnects and shutdown.

Most tests drive :func:`events.watch` against scripted transports. The last ones run
the real command in a subprocess against a loopback websocket server.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
from contextlib import asynccontextmanager

import httpx
import pytest
from graphql import OperationType, parse
from websockets.asyncio.server import serve

from unraid_mcp import events
from unraid_mcp.client import UnraidClient
from unraid_mcp.errors import UnraidAuthError, UnraidConnectionError
from unraid_mcp.subscriptions import WSClosed

from .conftest import KEY, URL, make_settings

ACK = {"type": "connection_ack"}
BLOCK = object()


class Stop(Exception):
    """Ends ``watch`` from the injected ``sleep``."""


class FakeTransport:
    """Plays server frames; an item may also be an exception, ``BLOCK`` or a delay."""

    def __init__(self, script):
        self._script = list(script)
        self.sent: list[dict] = []

    async def send(self, message):
        self.sent.append(json.loads(message))

    async def close(self):
        pass

    async def recv(self):
        item = self._script[0] if self._script else WSClosed()
        if isinstance(item, float):
            await asyncio.sleep(item)
            self._script.pop(0)
            item = self._script[0] if self._script else WSClosed()
        if item is BLOCK:
            await asyncio.Event().wait()
        if self._script:
            self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item if isinstance(item, str) else json.dumps(item)


def data(name, value):
    field = events.STREAMS[name].field
    return {"id": name, "type": "next", "payload": {"data": {field: value}}}


def without_data(name):
    """What the API sends when it publishes a change under the wrong field name."""
    errors = [{"message": "Cannot return null for non-nullable field"}]
    return {"id": name, "type": "next", "payload": {"data": None, "errors": errors}}


def refused(name):
    return {"id": name, "type": "next", "payload": {"errors": [{"message": "Forbidden"}]}}


NOTE = {
    "id": f"{'ab' * 32}:disk.notify",
    "title": "Disk 1",
    "subject": "Alert",
    "description": "hot",
    "importance": "ALERT",
    "timestamp": "2027-01-02T00:00:00Z",
}


async def run_watch(*scripts, rounds=None, settings=None, emit=None):
    """Run one connection per script; return ``(lines, transports, delays)``.

    A script that is an exception makes opening that connection fail.
    """
    settings = settings or make_settings()
    lines: list[dict] = []
    delays: list[float] = []
    transports: list[FakeTransport] = []
    queue = list(scripts)

    @asynccontextmanager
    async def connect(url, ssl_context, *, open_timeout):
        script = queue.pop(0)
        if isinstance(script, Exception):
            raise script
        transports.append(FakeTransport(script))
        yield transports[-1]

    async def sleep(seconds):
        delays.append(seconds)
        if len(delays) >= (rounds or len(scripts)):
            raise Stop

    async with httpx.AsyncClient() as http:
        client = UnraidClient(URL, KEY, http, bearer_token=settings.bearer_token)
        try:
            await events.watch(
                client, settings, emit=emit or lines.append, connect=connect, sleep=sleep
            )
        except (Stop, UnraidAuthError) as exc:
            if isinstance(exc, UnraidAuthError):
                lines.append({"type": "raised"})
    return lines, transports, delays


def of_type(lines, kind):
    return [line for line in lines if line["type"] == kind]


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(events, "SETTLE_S", 0.02)
    monkeypatch.setattr(events, "RESYNC_INTERVAL_S", 0.1)
    monkeypatch.setattr(events, "_jitter", lambda a, b: b)


# ── Protocol and events ───────────────────────────────────────────────────────


def test_every_stream_is_one_subscription_to_its_field():
    for stream in events.STREAMS.values():
        (operation,) = parse(stream.query).definitions
        assert operation.operation is OperationType.SUBSCRIPTION
        assert [f.name.value for f in operation.selection_set.selections] == [stream.field]


async def test_subscribes_to_all_streams_then_signals_resync():
    lines, (transport,), _ = await run_watch([ACK, {"type": "ping"}, 0.05])
    init, *subscribes, pong = transport.sent
    assert init == {"type": "connection_init", "payload": {"x-api-key": KEY}}
    assert [m["id"] for m in subscribes] == list(events.STREAMS)
    assert pong == {"type": "pong"}
    assert lines == [
        {
            "type": "resync",
            "reason": "start",
            "streams": ["notification", "ups", "array", "parity"],
            "unavailable": [],
        },
        {"type": "disconnected", "error": "connection", "retrying": True},
    ]


async def test_each_notification_is_an_event_with_bounded_clean_text():
    note = {**NOTE, "description": "\x1b[31m" + "x" * 2000}
    lines, _, _ = await run_watch([ACK, data("notification", note), data("notification", note)])
    first, second = of_type(lines, "event")
    assert first == second
    assert first["stream"] == "notification"
    assert first["data"]["id"] == "disk.notify"
    assert first["data"]["importance"] == "ALERT"
    assert first["data"]["description"] == "x" * events.MAX_TEXT_CHARS + "…"


async def test_ups_event_only_when_more_than_the_readings_changed():
    def ups(status, charge):
        return data(
            "ups",
            {
                "id": "ups1",
                "name": "UPS",
                "status": status,
                "battery": {"chargeLevel": charge, "estimatedRuntime": 60, "health": "Good"},
                "power": {"loadPercentage": 20},
            },
        )

    lines, _, _ = await run_watch(
        [ACK, ups("ONLINE", 100), ups("ONLINE", 99), ups("ONBATT", 98), ups("ONBATT", 90)]
    )
    assert [
        (e["data"]["status"], e["data"]["charge_percent"]) for e in of_type(lines, "event")
    ] == [
        ("ONLINE", 100),
        ("ONBATT", 98),
    ]


async def test_array_event_lists_only_problem_disks_and_ignores_progress():
    def array(progress, **disk):
        return data(
            "array",
            {
                "state": "STARTED",
                "parities": [{"idx": 0, "name": "parity", "status": "DISK_OK", "numErrors": 0}],
                "disks": [
                    {"idx": 1, "name": "disk1", "status": "DISK_OK", "numErrors": 0, **disk},
                    {"idx": 2, "name": None, "status": "DISK_NP", "numErrors": None},
                ],
                "caches": None,
                "parityCheckStatus": {"status": "RUNNING", "errors": 0, "progress": progress},
            },
        )

    lines, _, _ = await run_watch([ACK, array(1), array(2), array(3, status="DISK_DSBL")])
    healthy, failed = [e["data"] for e in of_type(lines, "event")]
    assert healthy == {
        "state": "STARTED",
        "problem_disks": [],
        "parity_check": {"status": "RUNNING", "errors": 0, "progress": 1},
    }
    assert failed["problem_disks"] == [
        {"slot": 1, "name": "disk1", "status": "DISK_DSBL", "errors": 0}
    ]


async def test_parity_event_and_nullable_fields():
    lines, _, _ = await run_watch(
        [ACK, data("parity", {"status": "COMPLETED", "errors": None}), data("ups", {"id": "u"})]
    )
    parity, ups = of_type(lines, "event")
    assert parity["data"] == {"status": "COMPLETED", "errors": None}
    assert ups["data"]["status"] is None and ups["data"]["runtime_s"] is None


# ── Resync ────────────────────────────────────────────────────────────────────


async def test_change_without_data_asks_for_resync_of_that_stream_throttled():
    hint = without_data("array")
    lines, _, _ = await run_watch([ACK, 0.05, hint, hint, hint, 0.2, hint, 0.05])
    resyncs = of_type(lines, "resync")
    assert [(r["reason"], r["streams"]) for r in resyncs] == [
        ("start", ["notification", "ups", "array", "parity"]),
        ("change", ["array"]),
        ("change", ["array"]),
    ]
    assert not of_type(lines, "event")


@pytest.mark.parametrize(
    "refusal",
    [
        refused("parity"),
        {"id": "parity", "type": "error", "payload": [{"message": "Cannot query field"}]},
        {"id": "parity", "type": "complete"},
    ],
)
async def test_refused_stream_is_reported_and_the_rest_keep_working(refusal):
    lines, _, _ = await run_watch([ACK, refusal, 0.05, data("notification", NOTE)])
    assert lines[0]["unavailable"] == ["parity"]
    assert lines[1]["stream"] == "notification"


async def test_all_streams_refused_backs_off_without_a_resync():
    script = [ACK, *(refused(name) for name in events.STREAMS)]
    lines, _, delays = await run_watch(script, script)
    assert [line["type"] for line in lines] == ["disconnected"]
    assert delays == [1.0, 2.0]


async def test_stream_ending_later_reconnects():
    lines, _, _ = await run_watch(
        [ACK, 0.05, {"id": "ups", "type": "complete"}, BLOCK], [ACK, 0.05]
    )
    assert [line.get("reason", line["type"]) for line in lines] == [
        "start",
        "disconnected",
        "reconnect",
        "disconnected",
    ]


# ── Reconnect and failures ────────────────────────────────────────────────────


async def test_one_disconnected_line_per_outage_and_growing_capped_delay():
    down = UnraidConnectionError("down")
    lines, _, delays = await run_watch([ACK, 0.05], *[down] * 7, [ACK, 0.05])
    assert [line.get("reason", line["type"]) for line in lines] == [
        "start",
        "disconnected",
        "reconnect",
        "disconnected",
    ]
    assert delays == [1, 2, 4, 8, 16, 32, 60, 60, 60]


async def test_delay_starts_over_after_a_stable_connection(monkeypatch):
    monkeypatch.setattr(events, "STABLE_AFTER_S", 0.04)
    down = UnraidConnectionError("down")
    _, _, delays = await run_watch(down, down, [ACK, 0.06])
    assert delays == [1, 2, 1]


@pytest.mark.parametrize("frame", ["not json", "[1]", {"type": "next"}])
async def test_bad_first_frame_is_retried(frame):
    lines, _, _ = await run_watch([frame])
    assert lines == [{"type": "disconnected", "error": "connection", "retrying": True}]


async def test_missing_ack_times_out(monkeypatch):
    monkeypatch.setattr(events, "HANDSHAKE_TIMEOUT_S", 0.02)
    lines, _, _ = await run_watch([BLOCK])
    assert lines[0]["error"] == "connection"


@pytest.mark.parametrize("frame", [{"type": "connection_error"}, WSClosed(code=4403)])
async def test_rejected_key_stops_without_retrying(frame):
    lines, _, delays = await run_watch([frame])
    assert lines == [
        {"type": "disconnected", "error": "auth", "retrying": False},
        {"type": "raised"},
    ]
    assert delays == []


async def test_consumer_gone_is_not_mistaken_for_a_lost_connection():
    def emit(_event):
        raise events.ConsumerGone

    with pytest.raises(events.ConsumerGone):
        await run_watch([ACK, 0.05], emit=emit)


async def test_secrets_reach_neither_stdout_nor_the_log(caplog):
    token = "t" * 40
    caplog.set_level("DEBUG")
    lines, _, _ = await run_watch(
        [
            ACK,
            data("notification", {**NOTE, "subject": f"key {KEY}", "title": token}),
            {"id": "ups", "type": "error", "payload": [{"message": f"bad {KEY}"}]},
        ],
        settings=make_settings(bearer_token=token),
    )
    for text in (json.dumps(lines), caplog.text):
        assert KEY not in text and token not in text
    assert of_type(lines, "event")


# ── The command ───────────────────────────────────────────────────────────────


def test_config_error_returns_1_and_keeps_stdout_empty(monkeypatch, capsys):
    # main() installs a handler on the captured stderr: drop it again afterwards.
    monkeypatch.setattr(logging.getLogger(), "handlers", list(logging.getLogger().handlers))
    monkeypatch.delenv("UNRAID_API_URL", raising=False)
    monkeypatch.setenv("UNRAID_API_KEY", KEY)
    assert events.main([]) == 1
    out, err = capsys.readouterr()
    assert out == "" and "UNRAID_API_URL" in err and KEY not in err


@asynccontextmanager
async def _running_command():
    """The real command, connected to a loopback server that sends one notification."""
    push = asyncio.Event()

    async def handler(ws):
        assert json.loads(await ws.recv())["payload"] == {"x-api-key": KEY}
        await ws.send(json.dumps(ACK))
        for _ in events.STREAMS:
            await ws.recv()
        await ws.send(json.dumps(data("notification", NOTE)))
        await push.wait()
        await ws.send(json.dumps(data("notification", NOTE)))
        await ws.wait_closed()

    async with serve(handler, "127.0.0.1", 0, subprotocols=["graphql-transport-ws"]) as server:
        port = server.sockets[0].getsockname()[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith("UNRAID_")}
        env |= {"UNRAID_API_URL": f"http://127.0.0.1:{port}/graphql", "UNRAID_API_KEY": KEY}
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "unraid_mcp.events",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            yield process, push
        finally:
            push.set()  # the server waits for its handler when it closes
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
async def test_command_prints_json_lines_and_stops_cleanly_on_sigterm():
    async with asyncio.timeout(20), _running_command() as (process, _):
        line = json.loads(await process.stdout.readline())
        assert (line["v"], line["type"], line["stream"]) == (1, "event", "notification")
        assert line["at"].endswith("+00:00")
        assert json.loads(await process.stdout.readline())["type"] == "resync"
        process.send_signal(signal.SIGTERM)
        out, err = await process.communicate()
        assert process.returncode == 0
        assert out == b"" and b"Traceback" not in err and KEY.encode() not in err


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipes")
async def test_command_exits_1_when_the_consumer_closes_the_pipe():
    async with asyncio.timeout(20), _running_command() as (process, push):
        await process.stdout.readline()
        await process.stdout.readline()
        process.stdout._transport.close()
        push.set()
        err = await process.stderr.read()
        assert await process.wait() == 1
        assert b"has gone" in err and b"Traceback" not in err and b"BrokenPipe" not in err


async def test_partial_frame_requests_resync_without_changing_baseline():
    ok = data("array", {"state": "STARTED", "disks": []})
    partial = data("array", {"state": "STOPPED", "disks": None})
    partial["payload"]["errors"] = [{"message": "disks unavailable"}]
    lines, _, _ = await run_watch([ACK, ok, 0.05, partial, ok, 0.2])
    assert [line["data"]["state"] for line in of_type(lines, "event")] == ["STARTED"]
    assert of_type(lines, "resync")[-1]["streams"] == ["array"]
