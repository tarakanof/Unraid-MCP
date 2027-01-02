"""Optional scheduled recovery on a dedicated, loopback-only MCP instance."""

import argparse
import asyncio
import os
import sys

import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client


async def _read(client, tool, **arguments):
    result = await client.call_tool(tool, arguments)
    if result.is_error or not result.structured_content:
        raise ValueError("No confirmed result")
    return result.structured_content


async def attempt(client, name, *, confirm=False, sleep=asyncio.sleep):
    """Only an isolated, sustained EXITED finding is eligible. No retries."""
    for step in range(2):
        if step:
            await sleep(60)
        status = await _read(client, "get_watch_status", required_containers=[name])
        if status["overall"] == "ok" and not status["findings"]:
            return "Healthy. No action."
        if len(status["findings"]) != 1 or status["array_state"] != "STARTED":
            raise ValueError("Requires investigation")
        finding = status["findings"][0]
        if (
            finding["code"] != "container_not_running"
            or finding["entity"] != name
            or finding["observed"] != "EXITED"
            or status["checks"].get("containers") != "ok"
            or any(v not in ("ok", "not_configured") for v in status["checks"].values())
        ):
            raise ValueError("Unsafe or incomplete reading")
    if not confirm:
        return "Exited on both checks. Dry run only."
    result = await _read(client, "recover_container", name=name, confirm=True)
    if result.get("verified") is not True or result.get("name") != name:
        raise ValueError("Start not verified")
    return "One start requested. Container verified running."


async def run(args):
    headers = {"Authorization": "Bearer " + os.environ["NAS_RECOVERY_TOKEN"]}
    # The outer wait_for bounds the entire operation, including slow tool replies.
    async with httpx2.AsyncClient(
        headers=headers,
        trust_env=False,
        follow_redirects=False,
        timeout=httpx2.Timeout(5, read=None),
    ) as http:
        transport = streamable_http_client("http://127.0.0.1:6751/mcp", http_client=http)
        async with Client(transport) as client:
            return await attempt(client, args.name, confirm=args.confirm)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", help="Exact allowlisted container name")
    parser.add_argument("--confirm", action="store_true", help="Authorize one start if eligible")
    args = parser.parse_args()
    try:
        print(asyncio.run(asyncio.wait_for(run(args), 180)))
    except Exception:
        sys.exit("Recovery blocked or unverified. Inspect NAS state before any further action.")
