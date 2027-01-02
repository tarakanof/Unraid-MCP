"""Poll a local read-only MCP instance outside the Hermes gateway."""

import argparse
import asyncio
import contextlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client


async def snapshot(keep=None):
    """Reduce one watch result. ``keep(policy, result)`` sees it in full first."""
    options = json.loads(os.environ.get("NAS_WATCH_OPTIONS") or "{}")
    token = os.environ["NAS_MCP_TOKEN"]
    if not isinstance(options, dict) or not token.strip():
        raise ValueError("Check the profile configuration")
    headers = {"Authorization": "Bearer " + token}
    # The outer wait_for bounds the entire operation, including slow tool replies.
    async with httpx2.AsyncClient(
        headers=headers,
        trust_env=False,
        follow_redirects=False,
        timeout=httpx2.Timeout(5, read=None),
    ) as http:
        transport = streamable_http_client("http://127.0.0.1:6750/mcp", http_client=http)
        async with Client(transport) as client:
            result = await client.call_tool("get_watch_status", options)
            data = result.structured_content
            if result.is_error or not data or not data.get("change_key"):
                raise ValueError("Missing watch result")
            if keep:
                keep(options, data)
            # Never inject alert messages, logs, or volatile measurements into
            # the scheduler's comparison. Re-read details on a changed tick.
            return {
                "policy": options,
                "overall": data["overall"],
                "change_key": data["change_key"],
                "issues": sorted({f["code"] for f in data["findings"]}),
            }


async def record(journal, at, reading):
    """Update the optional journal. A failure is reported and never stops monitoring."""
    try:
        unrecorded = await asyncio.to_thread(journal.record, at, *reading)
    except Exception as exc:
        # Only the journal's own errors are known to be free of names and paths.
        known = type(exc).__name__ == "JournalError"
        reason = str(exc) if known else "Unexpected error."
        print(f"Incident journal not updated. {reason}", file=sys.stderr)
        return False
    if unrecorded:
        print(f"Incident journal could not store {unrecorded} findings.", file=sys.stderr)
    return not unrecorded


async def publish(path, journal=None):
    at = int(time.time())
    reading = []
    try:
        pending = snapshot(lambda *full: reading.extend(full)) if journal else snapshot()
        value = await asyncio.wait_for(pending, 35)
    except Exception:
        print("NAS watch failed. Check the MCP service, token and policy.", file=sys.stderr)
        value = {"overall": "unavailable"}
        reading = []
    # Replace atomically so a simultaneous Hermes poll sees one complete reading.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        json.dump({"at": time.time(), "snapshot": value}, tmp)
    Path(tmp.name).replace(path)
    # After the snapshot, so a slow or broken journal cannot delay it.
    recorded = await record(journal, at, reading) if journal else True
    return recorded and value["overall"] != "unavailable"


async def read_signals(reader, trigger):
    while line := await reader.readline():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") in ("event", "resync", "disconnected"):
            trigger.set()
    print("Event stream closed. Continuing periodic checks.", file=sys.stderr)


async def collect(path, events=False, journal=None):
    trigger = asyncio.Event()
    task = None
    if events:
        reader = asyncio.StreamReader(limit=2**20)
        await asyncio.get_running_loop().connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(reader), sys.stdin
        )
        task = asyncio.create_task(read_signals(reader, trigger))
    try:
        while True:
            trigger.clear()
            await publish(path, journal)
            # Keep at most one pending wake, even during a notification burst.
            await asyncio.sleep(30)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(trigger.wait(), 270)
    finally:
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path, help="Existing Hermes nas profile directory")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--events", action="store_true", help="Also read unraid-watch-events on stdin"
    )
    mode.add_argument("--once", action="store_true", help="Publish one reading and exit")
    parser.add_argument("--journal", type=Path, help="Also keep incidents in this SQLite file")
    parser.add_argument("--journal-scope", help="Name for this server and profile in the journal")
    args = parser.parse_args()
    incidents = None
    if args.journal:
        from journal import Journal, profile_scope, valid_scope

        try:
            scope = valid_scope(args.journal_scope) if args.journal_scope else None
        except argparse.ArgumentTypeError as exc:
            parser.error(f"--journal-scope: {exc}")
        incidents = Journal(args.journal, scope or profile_scope(args.profile))
    elif args.journal_scope:
        parser.error("--journal-scope needs --journal")
    target = args.profile / "nas-status.json"
    if args.once:
        sys.exit(0 if asyncio.run(publish(target, incidents)) else 1)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(collect(target, args.events, incidents))
