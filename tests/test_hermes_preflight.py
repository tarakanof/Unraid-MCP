"""The Hermes setup check, run against a fake MCP service over real loopback HTTP."""

import asyncio
import contextlib
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import respx
import uvicorn
from deploy.hermes import preflight
from mcp.client import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from tests.conftest import KEY, URL, make_settings
from tests.test_watch import Box
from unraid_mcp import queries
from unraid_mcp.auth import StaticBearerAuthMiddleware
from unraid_mcp.cli import _build_http_app
from unraid_mcp.history import StorageHistory, summarize
from unraid_mcp.server import build_server
from unraid_mcp.watch import WatchStatus

HERMES = Path(preflight.__file__).parent
TOKEN = "synthetic-bridge-token-0123456789abcdef"
# Text a fake server plants in every reply; none of it may be printed.
MARKER = "untrusted-marker"
READ = ToolAnnotations(read_only_hint=True)
HEALTHY = dict.fromkeys(preflight.BASE_CHECKS, "ok")


def finding(code="capacity_high", severity="critical"):
    return {
        "code": code,
        "entity": MARKER,
        "severity": severity,
        "observed": MARKER,
        "threshold": None,
        "unit": None,
    }


def watch_result(*findings, overall=None, **checks):
    return {
        "overall": overall or ("critical" if findings else "ok"),
        "checks": {**HEALTHY, **checks},
        "findings": list(findings),
        "change_key": "0123456789abcdef",
        "array_state": "STARTED",
        "capacity": None,
        "alerts_omitted": 0,
    }


class Bridge:
    """A fake MCP service. Tests change the parts they are about."""

    def __init__(self):
        self.calls = []
        self.token = TOKEN
        self.tools = sorted(preflight.REQUIRED_TOOLS)
        self.annotations = {}
        self.watch = watch_result()
        self.history = summarize([], window_days=30, now=0)
        self.delay = 0

    def _handler(self, name):
        async def other():
            self.calls.append(name)
            return MARKER

        async def watch(required_containers: list[str] | None = None) -> WatchStatus:
            self.calls.append(name)
            await asyncio.sleep(self.delay)
            if isinstance(self.watch, Exception):
                raise self.watch
            return self.watch

        async def history() -> StorageHistory:
            self.calls.append(name)
            if isinstance(self.history, Exception):
                raise self.history
            return self.history

        return {"get_watch_status": watch, "get_storage_history": history}.get(name, other)

    def app(self):
        server = MCPServer("fake")
        for name in self.tools:
            server.add_tool(
                self._handler(name),
                name=name,
                description=MARKER,
                annotations=self.annotations.get(name, READ),
            )
        return StaticBearerAuthMiddleware(server.streamable_http_app(), self.token)


@contextlib.contextmanager
def serve(app, monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        config = uvicorn.Config(app, log_config=None, ws="none", timeout_graceful_shutdown=1)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.01)
            monkeypatch.setattr(preflight, "MCP_URL", f"http://127.0.0.1:{port}/mcp")
            yield
        finally:
            server.should_exit = True
            thread.join(10)


@pytest.fixture
def profile(tmp_path, monkeypatch):
    for name in ("NAS_WATCH_OPTIONS", *preflight.FOREIGN_SECRETS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NAS_MCP_TOKEN", TOKEN)
    path = tmp_path / "nas"
    (path / "scripts").mkdir(parents=True)
    (path / ".env").write_text(f"NAS_MCP_TOKEN={TOKEN}\n")
    for name in ("config.yaml", "scripts/nas_watch.py"):
        (path / name).write_bytes((HERMES / name).read_bytes())
    return path


@pytest.fixture
def bridge():
    return Bridge()


@pytest.fixture
def check(profile, monkeypatch, capfd):
    """Run the command and return (result word, output), having checked both streams."""

    def run(bridge=None):
        before = {p: p.read_bytes() for p in profile.rglob("*") if p.is_file()}
        with monkeypatch.context() as patch:
            # Other tests leave handlers on closed streams, which the fake server's
            # thread would hit. Print warnings as a plain process does, so a leak shows.
            stderr = logging.StreamHandler()
            stderr.setLevel(logging.WARNING)
            patch.setattr(logging.root, "handlers", [stderr])
            with serve(bridge.app(), patch) if bridge else contextlib.nullcontext():
                code = preflight.main([str(profile)])
        out, err = capfd.readouterr()
        assert err == ""
        for secret in (TOKEN, KEY, MARKER, "127.0.0.1", "http", str(profile)):
            assert secret not in out
        result = re.search(r"^result: (\w+)$", out, re.M)[1]
        assert code == preflight.EXIT_CODES[result]
        assert {p: p.read_bytes() for p in profile.rglob("*") if p.is_file()} == before
        return result, out

    return run


# ── Success ────────────────────────────────────────────────────────────


def test_ready_without_history(check, bridge):
    result, out = check(bridge)
    assert result == "ready"
    assert "history off" in out
    assert "not checked: TLS" in out
    assert bridge.calls == ["get_watch_status"]


def test_fresh_history_without_samples_is_ready(check, bridge):
    bridge.tools.append("get_storage_history")
    result, out = check(bridge)
    assert result == "ready"
    assert "history: ok, no samples yet" in out
    assert bridge.calls == ["get_watch_status", "get_storage_history"]


def test_ups_may_be_absent(check, bridge):
    bridge.watch = watch_result(ups="not_configured")
    assert check(bridge)[0] == "ready"


@pytest.mark.parametrize("history", [False, True])
def test_ready_with_the_real_server(check, tmp_path, monkeypatch, history):
    """The documented bridge settings pass, through the production HTTP stack."""
    box = Box()
    box.replies = {
        queries.ARRAY_STATUS: {"array": box.array},
        queries.API_PROBE: {"info": {}},
    }
    readme = (HERMES / "README.md").read_text()
    tools = re.search(r"UNRAID_MCP_TOOLS=(\S+)", readme)[1]
    settings = make_settings(
        bearer_token=TOKEN,
        # Without history, the guide omits the tool as well as the path.
        tools=tools if history else tools.replace(",get_storage_history", ""),
        history_path=tmp_path / "history.db" if history else None,
    )
    monkeypatch.setenv("NAS_WATCH_OPTIONS", '{"required_containers":["plex"]}')

    class RealBridge:
        def app(self):
            # Host checking is covered elsewhere; the test port is only known later.
            app_settings = settings.model_copy(update={"allowed_hosts": "127.0.0.1:*"})
            return _build_http_app(build_server(settings), app_settings, TOKEN)

    with respx.mock:
        respx.post(URL).mock(side_effect=box._respond)
        result, out = check(RealBridge())
    assert result == "ready", out
    assert ("history: ok" in out) is history


# ── Discovery ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "extra",
    ["docker_container_power", "run_graphql_query", "recover_container", "get_system_info"],
)
def test_unexpected_tool_blocks_every_call(check, bridge, extra):
    bridge.tools.append(extra)
    result, out = check(bridge)
    assert result == "tools_mismatch"
    assert "1 unexpected" in out
    assert extra not in out
    assert bridge.calls == []


def test_missing_tool_blocks_every_call(check, bridge):
    bridge.tools.remove("list_vms")
    result, out = check(bridge)
    assert (result, bridge.calls) == ("tools_mismatch", [])
    assert "1 missing" in out


@pytest.mark.parametrize("annotations", [None, ToolAnnotations(read_only_hint=False)])
def test_allowed_name_must_be_declared_read_only(check, bridge, annotations):
    bridge.annotations["list_vms"] = annotations
    result, out = check(bridge)
    assert (result, bridge.calls) == ("tools_mismatch", [])
    assert "1 not read-only" in out


async def test_every_page_is_checked():
    class Pages:
        def __init__(self, *pages):
            self.pages = pages

        async def list_tools(self, cursor=None):
            index = int(cursor or 0)
            more = str(index + 1) if index + 1 < len(self.pages) else None
            tools = [_tool(name) for name in self.pages[index]]
            return type("Page", (), {"tools": tools, "next_cursor": more})

    def _tool(name):
        return type("Tool", (), {"name": name, "annotations": READ})

    names = sorted(preflight.REQUIRED_TOOLS)
    assert await preflight.check_tools(Pages(names[:3], names[3:])) is False
    bad = [(names, ["delete_vm"]), (names, names[:1]), (names, *[[]] * preflight.MAX_TOOL_PAGES)]
    for pages in bad:
        with pytest.raises(preflight.PreflightError, match="tools_mismatch"):
            await preflight.check_tools(Pages(*pages))


# ── Reachability ───────────────────────────────────────────────────────


def test_rejected_token(check, bridge):
    bridge.token = "another-synthetic-token"
    assert check(bridge)[0] == "credentials_rejected"
    assert bridge.calls == []


def test_stopped_service(check, monkeypatch):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setattr(preflight, "MCP_URL", f"http://127.0.0.1:{port}/mcp")
    assert check()[0] == "bridge_unreachable"


def test_slow_watch_times_out(check, bridge, monkeypatch):
    monkeypatch.setattr(preflight, "TIMEOUT_S", 1)
    bridge.delay = 5
    started = time.monotonic()
    result, out = check(bridge)
    assert result == "timeout"
    assert "tools: ok" in out  # shows how far it got
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("status", [200, 302, 404, 500])
def test_another_service_on_the_port(check, status):
    class Other:
        def app(self):
            async def app(scope, receive, send):
                if scope["type"] != "http":
                    return
                headers = [
                    (b"content-type", b"application/json"),
                    (b"location", b"http://192.0.2.1/"),
                ]
                start = {"type": "http.response.start", "status": status, "headers": headers}
                await send(start)
                body = f'{{"detail": "{MARKER}"}}'.encode()
                await send({"type": "http.response.body", "body": body})

            return app

    assert check(Other())[0] == "bridge_error"


# ── Watch and history results ──────────────────────────────────────────


def test_failed_watch_is_not_a_reading(check, bridge):
    bridge.watch = ToolError(MARKER)
    result, out = check(bridge)
    assert result == "watch_failed"
    assert "coverage" not in out


@pytest.mark.parametrize(
    "change", [{"change_key": ""}, {"overall": "degraded"}, {"overall": MARKER}, {"checks": None}]
)
def test_inconsistent_watch_result_is_refused(check, bridge, change):
    bridge.watch.update(change)
    assert check(bridge)[0] in ("watch_failed", "bridge_error")


@pytest.mark.parametrize(
    ("watch", "gap"),
    [
        (
            watch_result(finding("check_failed", "unknown"), overall="degraded", alerts="failed"),
            "alerts",
        ),
        (
            watch_result(
                finding("capacity_unknown", "unknown"), overall="degraded", capacity="partial"
            ),
            "capacity",
        ),
        (watch_result(capacity="skipped"), "capacity"),
        (watch_result(array="not_configured"), "array"),
        (
            watch_result(finding("container_state_unknown", "unknown"), overall="degraded"),
            "some states unknown",
        ),
    ],
)
def test_partial_reading_is_incomplete_coverage(check, bridge, watch, gap):
    bridge.watch = watch
    result, out = check(bridge)
    assert result == "coverage_incomplete"
    assert f"coverage: incomplete ({gap})" in out
    assert "missing" not in out and "health:" not in out


def test_check_absent_from_the_reading_is_incomplete(check, bridge):
    del bridge.watch["checks"]["temperature"]
    assert "incomplete (temperature)" in check(bridge)[1]


def test_missing_service_is_not_an_inventory_failure(check, bridge, monkeypatch):
    monkeypatch.setenv("NAS_WATCH_OPTIONS", f'{{"required_containers":["{MARKER}"]}}')
    bridge.watch = watch_result(finding("container_missing"), containers="ok")
    result, out = check(bridge)
    assert result == "required_services_missing"
    assert "coverage: ok" in out and "required services: 1 missing" in out
    assert "health:" not in out

    bridge.watch = watch_result(
        finding("check_failed", "unknown"), overall="degraded", containers="failed"
    )
    result, out = check(bridge)
    assert result == "coverage_incomplete"
    assert "incomplete (containers)" in out and "required services" not in out


def test_health_findings_are_reported_after_coverage(check, bridge):
    bridge.watch = watch_result(finding(), finding("unread_warning", "warning"))
    result, out = check(bridge)
    assert result == "health_findings"
    assert "health: 1 critical, 1 warning" in out

    bridge.watch["checks"]["ups"] = "failed"
    result, out = check(bridge)
    assert result == "coverage_incomplete"
    assert "health: 1 critical, 1 warning" in out


def test_unreadable_history(check, bridge):
    bridge.tools.append("get_storage_history")
    bridge.history = ToolError(MARKER)
    result, out = check(bridge)
    assert result == "history_failed"
    assert "health: ok" in out


# ── Local setup, all without contacting the bridge ─────────────────────


@pytest.fixture
def offline(check, monkeypatch):
    async def contacted(*args):
        raise AssertionError("bridge contacted")

    monkeypatch.setattr(preflight, "check_bridge", contacted)
    return check


@pytest.mark.parametrize("token", ["", " ", TOKEN + "\n", "Bearer " + TOKEN, "tökén"])
def test_unusable_token(offline, monkeypatch, token):
    monkeypatch.setenv("NAS_MCP_TOKEN", token)
    assert offline()[0] == "token_invalid"


@pytest.mark.parametrize(
    "policy",
    [
        MARKER,
        "null",
        "[]",
        f'{{"{MARKER}":1}}',
        f'{{"required_containers":"{MARKER}"}}',
        '{"required_vms":[" "]}',
        f'{{"required_containers":["{TOKEN}"]}}',
        '{"warning_pct":0}',
        '{"warning_pct":99}',
        '{"required_containers":[' + ",".join(['"a"'] * 51) + "]}",
        "[" * 100_000,
    ],
)
def test_bad_policy(offline, monkeypatch, policy):
    monkeypatch.setenv("NAS_WATCH_OPTIONS", policy)
    assert offline()[0] == "policy_invalid"


def test_foreign_credential_in_the_environment(offline, monkeypatch):
    monkeypatch.setenv("UNRAID_API_KEY", KEY)
    assert offline()[0] == "profile_exposes_secret"


@pytest.mark.parametrize(
    ("file", "text", "result"),
    [
        (".env", f"NAS_MCP_TOKEN={TOKEN}\nUNRAID_API_KEY={KEY}\n", "profile_exposes_secret"),
        (".env", f"NAS_MCP_TOKEN={TOKEN}\nNAS_RECOVERY_TOKEN=x\n", "profile_exposes_secret"),
        ("scripts/nas_watch.py", f'TOKEN = "{TOKEN}"', "profile_exposes_secret"),
        ("config.yaml", f'Authorization: "Bearer {TOKEN}"', "profile_exposes_secret"),
        (".env", "NAS_MCP_TOKEN=stale\n", "profile_invalid"),
        (".env", f"{MARKER} not dotenv\n", "profile_invalid"),
        (".env", None, "profile_invalid"),
        ("config.yaml", None, "profile_invalid"),
    ],
)
def test_bad_profile(offline, profile, file, text, result):
    if text is None:
        (profile / file).unlink()
    else:
        (profile / file).write_text(text)
    assert offline()[0] == result


@pytest.mark.parametrize("name", [".env", "config.yaml"])
def test_fifo_in_the_profile_does_not_block(profile, name):
    """Run as a process: a regression would hang before the deadline applies."""
    (profile / name).unlink()
    os.mkfifo(profile / name)
    done = subprocess.run(
        [sys.executable, str(HERMES / "preflight.py"), str(profile)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert (done.returncode, done.stderr) == (2, "")
    assert done.stdout.endswith("result: profile_invalid\n")


def test_runs_as_a_script(tmp_path):
    """The documented invocation, which has no package context."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NAS_", "UNRAID_"))}
    done = subprocess.run(
        [sys.executable, str(HERMES / "preflight.py"), str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (done.returncode, done.stderr) == (2, "")
    assert done.stdout.endswith("result: token_invalid\n")


# ── Kept in step with the files it mirrors ─────────────────────────────


def test_allowlist_matches_the_supplied_profile():
    include = (HERMES / "config.yaml").read_text().split("include:")[1]
    names = re.findall(r"^\s+- (\w+)$", include, re.M)
    assert len(names) == len(set(names))
    assert set(names) == preflight.REQUIRED_TOOLS | {preflight.HISTORY_TOOL}


async def test_policy_matches_the_published_arguments():
    with respx.mock(assert_all_called=False) as router:
        router.post(URL).mock(return_value=httpx.Response(200, json={"data": {}}))
        async with Client(build_server(make_settings(tools="get_watch_status"))) as client:
            (tool,) = (await client.list_tools()).tools

    def limits(schema):
        drop = ("title", "description")
        return {
            name: {k: v for k, v in prop.items() if k not in drop}
            for name, prop in schema["properties"].items()
        }

    assert limits(preflight.WatchPolicy.model_json_schema()) == limits(tool.input_schema)


def test_exit_codes_are_documented():
    readme = (HERMES / "README.md").read_text()
    table = {
        word: int(code)
        for code, words in re.findall(r"^\| (\d+) \| (`[^|]+) \|", readme, re.M)
        for word in re.findall(r"`(\w+)`", words)
    }
    assert table == preflight.EXIT_CODES
