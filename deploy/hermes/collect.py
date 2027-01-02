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


async def snapshot():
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
            # Never inject alert messages, logs, or volatile measurements into
            # the scheduler's comparison. Re-read details on a changed tick.
            return {
                "policy": options,
                "overall": data["overall"],
                "change_key": data["change_key"],
                "issues": sorted({f["code"] for f in data["findings"]}),
            }


async def publish(path):
    try:
        value = await asyncio.wait_for(snapshot(), 35)
    except Exception:
        print("NAS watch failed. Check the MCP service, token and policy.", file=sys.stderr)
        value = {"overall": "unavailable"}
    # Replace atomically so a simultaneous Hermes poll sees one complete reading.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        json.dump({"at": time.time(), "snapshot": value}, tmp)
    Path(tmp.name).replace(path)
    return value["overall"] != "unavailable"


async def read_signals(reader, trigger):
    while line := await reader.readline():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") in ("event", "resync", "disconnected"):
            trigger.set()
    print("Event stream closed. Continuing periodic checks.", file=sys.stderr)


async def collect(path, events=False):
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
            await publish(path)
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
    args = parser.parse_args()
    target = args.profile / "nas-status.json"
    if args.once:
        sys.exit(0 if asyncio.run(publish(target)) else 1)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(collect(target, args.events))
