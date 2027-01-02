"""Storage history: recording capacity samples and the tool that reads them."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, TypeVar

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from ..client import UnraidClient
from ..config import Settings
from ..history import (
    RETENTION_DAYS,
    HistoryError,
    StorageHistory,
    read_history,
    record_sample,
    sample_from_capacity,
    server_key,
)
from ..logging import get_logger
from ..types import Capacity
from ._base import READ_ONLY, guarded
from ._sdk import ToolCollector

log = get_logger(__name__)

T = TypeVar("T")

# How long a caller waits for the file. Longer than SQLite's own lock timeout.
IO_TIMEOUT_S = 5.0
# One thread of our own: it serializes this process's access, and a hung disk can't
# use up the event loop's default executor, which also resolves host names.
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="unraid-mcp-history")


async def _in_worker(fn: Callable[[], T]) -> T:
    try:
        async with asyncio.timeout(IO_TIMEOUT_S):
            return await asyncio.get_running_loop().run_in_executor(_worker, fn)
    except TimeoutError:
        raise HistoryError("TimeoutError") from None


async def record_capacity(settings: Settings, capacity: Capacity | None) -> None:
    """Add ``capacity`` to the history, at most once an hour. Best effort.

    Does nothing when history is off or the capacity is missing or partial. A
    storage failure is logged and never raised, so it cannot fail the caller.
    """
    path = settings.history_path
    sample = sample_from_capacity(capacity, int(time.time()))
    if path is None or sample is None:
        return
    server = server_key(settings.api_url)
    try:
        await _in_worker(lambda: record_sample(path, server, sample))
    except HistoryError as exc:
        # The type only: the message could name the file.
        log.warning("Could not record storage history (%s).", exc)


async def fetch_storage_history(
    _client: UnraidClient, settings: Settings, *, days: int = 30
) -> StorageHistory:
    """Read the local history. Makes no request to Unraid."""
    path = settings.history_path
    if path is None:
        raise ToolError("Storage history is off. Set UNRAID_MCP_HISTORY_PATH to enable it.")
    server, now = server_key(settings.api_url), int(time.time())
    try:
        return await _in_worker(lambda: read_history(path, server, days=days, now=now))
    except HistoryError:
        raise ToolError(
            "Storage history could not be read. Check that UNRAID_MCP_HISTORY_PATH is a "
            "SQLite file this server can read and write."
        ) from None


def register(mcp: ToolCollector, settings: Settings) -> None:
    @mcp.tool(title="Get Storage History", annotations=READ_ONLY)
    async def get_storage_history(
        ctx: Context, days: Annotated[int, Field(ge=1, le=RETENTION_DAYS)] = 30
    ) -> StorageHistory:
        """Array capacity over the last days (1..365): growth and a time-to-full
        forecast. Reads local watch samples (at most one an hour), so it is
        empty until monitoring runs. Use forecast.days_to_full only
        when forecast.status is "ok"; otherwise forecast.reason says why there is no
        date. Forecasts need at least 7 days of samples. growth compares only
        samples of the current array size. samples is thinned to 30 points."""
        return await guarded(ctx, fetch_storage_history, settings, days=days)
