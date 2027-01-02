"""One-shot, read-only setup check for the Hermes monitoring profile.

Prints fixed words and counts only, never names, URLs, tool output or exception
text. Exit codes are documented in README.md beside this file.
"""

import argparse
import asyncio
import contextlib
import json
import logging
import os
import sys
import warnings
from collections import Counter
from pathlib import Path

import httpx2
from dotenv import dotenv_values
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError

from unraid_mcp.history import StorageHistory
from unraid_mcp.tools.watch import Percent, RequiredNames
from unraid_mcp.watch import WatchStatus

MCP_URL = "http://127.0.0.1:6750/mcp"
# Same bound as the collector, here for the whole run.
TIMEOUT_S = 35
MAX_TOOL_PAGES = 10

# The allowlist in config.yaml; tests/test_hermes_preflight.py keeps them equal.
REQUIRED_TOOLS = frozenset(
    {
        "get_watch_status",
        "get_array_status",
        "get_ups_status",
        "list_warnings_and_alerts",
        "list_docker_containers",
        "list_vms",
    }
)
HISTORY_TOOL = "get_storage_history"

BASE_CHECKS = ("array", "capacity", "ups", "notifications", "alerts", "temperature")
# Credentials that belong to the bridge or the recovery runner, never to Hermes.
FOREIGN_SECRETS = ("UNRAID_API_KEY", "NAS_RECOVERY_TOKEN")

# Stable: scripts may depend on these. Python itself exits with 1, argparse with 2.
EXIT_CODES = {
    "ready": 0,
    "unexpected_error": 1,
    "token_invalid": 2,
    "policy_invalid": 2,
    "profile_invalid": 2,
    "profile_exposes_secret": 2,
    "bridge_unreachable": 3,
    "credentials_rejected": 4,
    "tools_mismatch": 5,
    "timeout": 6,
    "bridge_error": 7,
    "watch_failed": 8,
    "coverage_incomplete": 9,
    "required_services_missing": 10,
    "health_findings": 11,
    "history_failed": 12,
}


class PreflightError(Exception):
    """Ends the check. ``code`` is a key of ``EXIT_CODES``."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class WatchPolicy(BaseModel):
    """The arguments of ``get_watch_status``, which has the same limits."""

    model_config = ConfigDict(extra="forbid")

    required_containers: RequiredNames = None
    required_vms: RequiredNames = None
    expect_array_started: bool = True
    warning_pct: Percent = 90
    critical_pct: Percent = 95


# ── Local checks, before any network I/O ───────────────────────────────


def read_token():
    token = os.environ.get("NAS_MCP_TOKEN", "")
    # Anything else cannot be sent as a header, or is a quoting mistake.
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise PreflightError("token_invalid")
    return token


def read_policy(token):
    """The options as the collector sends them, and their validated form."""
    try:
        options = json.loads(os.environ.get("NAS_WATCH_OPTIONS") or "{}")
        policy = WatchPolicy.model_validate(options)
    except (ValueError, RecursionError):  # includes JSON and pydantic errors
        raise PreflightError("policy_invalid") from None
    names = [*(policy.required_containers or []), *(policy.required_vms or [])]
    if policy.warning_pct > policy.critical_pct or any(not name.strip() for name in names):
        raise PreflightError("policy_invalid")
    # The policy reaches the model through the collector's snapshot.
    if any(token in name for name in names):
        raise PreflightError("policy_invalid")
    return options, policy


def check_profile(profile, token):
    """Hermes must hold the bridge token in ``.env`` only, and no other credential."""
    try:
        # Opening a FIFO would block, and dotenv accepts one.
        if not (profile / ".env").is_file():
            raise PreflightError("profile_invalid")
        env = dotenv_values(profile / ".env", interpolate=False)
        if any(env.get(name) or os.environ.get(name) for name in FOREIGN_SECRETS):
            raise PreflightError("profile_exposes_secret")
        files = [profile / "config.yaml", *(profile / "scripts").rglob("*")]
        if any(token.encode() in path.read_bytes() for path in files if path.is_file()):
            raise PreflightError("profile_exposes_secret")
        # A different token here would only show up later, as failed Hermes calls.
        if not (profile / "config.yaml").is_file() or env.get("NAS_MCP_TOKEN") != token:
            raise PreflightError("profile_invalid")
    except (OSError, ValueError):
        raise PreflightError("profile_invalid") from None


# ── Bridge checks ──────────────────────────────────────────────────────


async def check_tools(client):
    """Return whether history is on. Raises unless the catalog is the allowlist."""
    tools, cursor = [], None
    for _ in range(MAX_TOOL_PAGES):
        page = await client.list_tools(cursor=cursor)
        tools += page.tools
        cursor = page.next_cursor
        if cursor is None:
            break
    names = [tool.name for tool in tools]
    allowed = REQUIRED_TOOLS | {HISTORY_TOOL}
    missing = len(REQUIRED_TOOLS.difference(names))
    unexpected = sum(name not in allowed for name in names)
    # An allowed name proves little if the server itself says the tool can write.
    writable = sum(
        tool.name in allowed and not (tool.annotations and tool.annotations.read_only_hint)
        for tool in tools
    )
    if missing or unexpected or writable or cursor is not None or len(names) != len(set(names)):
        print(f"tools: {missing} missing, {unexpected} unexpected, {writable} not read-only")
        raise PreflightError("tools_mismatch")
    history = HISTORY_TOOL in names
    print(f"tools: ok ({len(REQUIRED_TOOLS)} required, history {'on' if history else 'off'})")
    return history


async def read(client, tool, arguments, shape, code):
    """One tool call, with its result checked. ``code`` names a failure of the tool."""
    result = await client.call_tool(tool, arguments)
    try:
        if result.is_error:
            raise PreflightError(code)
        return TypeAdapter(shape).validate_python(result.structured_content)
    except ValidationError:
        raise PreflightError(code) from None


def judge_watch(status, policy):
    """Print coverage and findings separately; return the problems, gravest first."""
    findings = status["findings"]
    if not status["change_key"] or (status["overall"] == "ok") == bool(findings):
        raise PreflightError("watch_failed")
    expected = [*BASE_CHECKS]
    expected += ["containers"] if policy.required_containers else []
    expected += ["vms"] if policy.required_vms else []
    checks = status["checks"]
    gaps = [
        name
        for name in expected
        if checks.get(name) != "ok" and (name, checks.get(name)) != ("ups", "not_configured")
    ]
    severities = Counter(f["severity"] for f in findings)
    missing = sum(f["code"] in ("container_missing", "vm_missing") for f in findings)
    problems = []
    if gaps or severities["unknown"]:
        print(f"coverage: incomplete ({', '.join(gaps) or 'some states unknown'})")
        problems.append("coverage_incomplete")
    else:
        print("coverage: ok")
    if missing:
        print(f"required services: {missing} missing")
        problems.append("required_services_missing")
    # Missing services are critical findings too. Count them once.
    critical, warning = severities["critical"] - missing, severities["warning"]
    if critical or warning:
        omitted = " or more" if status["alerts_omitted"] else ""
        print(f"health: {critical} critical, {warning}{omitted} warning")
        problems.append("health_findings")
    elif not problems:
        print("health: ok")
    return problems


async def check_bridge(token, options, policy, statuses):
    async def note_status(response):
        statuses.append(response.status_code)

    # Same transport as collect.py: loopback only, no proxies, no redirects. The
    # caller's deadline bounds slow replies.
    async with httpx2.AsyncClient(
        headers={"Authorization": "Bearer " + token},
        trust_env=False,
        follow_redirects=False,
        timeout=httpx2.Timeout(5, read=None),
        event_hooks={"response": [note_status]},
    ) as http:
        transport = streamable_http_client(MCP_URL, http_client=http)
        async with Client(transport) as client:
            history = await check_tools(client)
            status = await read(client, "get_watch_status", options, WatchStatus, "watch_failed")
            problems = judge_watch(status, policy)
            if history:
                try:
                    saved = await read(client, HISTORY_TOOL, {}, StorageHistory, "history_failed")
                    print("history: ok" if saved["sample_count"] else "history: ok, no samples yet")
                except PreflightError as exc:
                    print("history: failed")
                    problems.append(exc.code)
            return problems[0] if problems else "ready"


def _causes(exc):
    """``exc`` and everything inside nested groups: the SDK wraps errors in them."""
    yield exc
    for inner in getattr(exc, "exceptions", ()):
        yield from _causes(inner)


def classify(exc, statuses):
    """Name a failure without using its text."""
    causes = list(_causes(exc))
    for cause in causes:
        if isinstance(cause, PreflightError):
            return cause.code
    if any(isinstance(cause, (TimeoutError, httpx2.TimeoutException)) for cause in causes):
        return "timeout"
    # The SDK drops the HTTP status, so it is noted on the way in.
    if statuses and statuses[-1] in (401, 403):
        return "credentials_rejected"
    if any(isinstance(cause, httpx2.TransportError) for cause in causes):
        return "bridge_unreachable"
    return "bridge_error" if statuses else "unexpected_error"


async def run(profile):
    statuses = []
    try:
        token = read_token()
        options, policy = read_policy(token)
        check_profile(profile, token)
        print("local setup: ok")
        async with asyncio.timeout(TIMEOUT_S):
            return await check_bridge(token, options, policy, statuses)
    except Exception as exc:
        return classify(exc, statuses)


@contextlib.contextmanager
def _quiet():
    """The SDK and dotenv log raw replies and file contents to stderr by default."""
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            yield
    finally:
        logging.disable(previous)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check the Hermes monitoring setup, read-only.")
    parser.add_argument("profile", type=Path, help="Existing Hermes nas profile directory")
    args = parser.parse_args(argv)
    with _quiet():
        result = asyncio.run(run(args.profile))
    print("not checked: TLS from bridge to NAS, Unraid key permissions")
    print(f"result: {result}")
    return EXIT_CODES[result]


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
