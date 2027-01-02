"""Array capacity history: a small SQLite store and the time-to-full forecast.

Everything here is synchronous and free of MCP; ``tools/history.py`` runs it on a
worker thread. The behaviour is documented in ``docs/history.md``.
"""

from __future__ import annotations

import hashlib
import sqlite3
import statistics
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from itertools import combinations
from pathlib import Path
from typing import Any, Literal, NamedTuple
from urllib.parse import urlparse

from typing_extensions import TypedDict

from .errors import UnraidError
from .formatting import human_size
from .types import Capacity, Size

HOUR = 3600
DAY = 24 * HOUR
# One sample per server per hour for a year: at most ~8,800 rows per server.
SAMPLE_INTERVAL_S = HOUR
RETENTION_DAYS = 365
BUSY_TIMEOUT_S = 2.0
# SQLite integers are signed 64-bit.
MAX_BYTES = 2**63 - 1

MAX_POINTS = 30
# Totals within this fraction of the latest one count as the same array size.
SAME_SIZE_TOLERANCE = 0.001
MIN_FORECAST_DAYS = 7
MAX_SAMPLE_AGE_S = 2 * DAY
# Slopes between closer samples are mostly noise.
MIN_PAIR_GAP_S = DAY / 2
HORIZON_DAYS = 5 * 365

_SCHEMA = """
CREATE TABLE IF NOT EXISTS capacity_samples (
    server TEXT NOT NULL,
    hour INTEGER NOT NULL,
    at INTEGER NOT NULL,
    total INTEGER NOT NULL,
    used INTEGER NOT NULL,
    free INTEGER NOT NULL,
    PRIMARY KEY (server, hour)
) WITHOUT ROWID
"""

ForecastStatus = Literal[
    "ok", "full", "not_growing", "unreliable", "beyond_horizon", "insufficient_data"
]


class HistoryError(UnraidError):
    """The history file could not be used. Never carries its path or the cause's text."""


class Sample(NamedTuple):
    at: int  # Unix seconds
    total: int
    used: int
    free: int


class HistoryPoint(TypedDict):
    at: str
    total: Size
    used: Size


class LatestCapacity(TypedDict):
    at: str
    total: Size
    used: Size
    free: Size
    used_pct: float


class Growth(TypedDict):
    change: Size
    span_days: float
    per_day: Size | None


class DaysToFullRange(TypedDict):
    earliest: float
    latest: float | None


class Forecast(TypedDict):
    status: ForecastStatus
    reason: str
    days_to_full: float | None
    full_at: str | None
    days_to_full_range: DaysToFullRange | None


class StorageHistory(TypedDict):
    window_days: int
    sample_count: int
    resized_samples_excluded: int
    latest: LatestCapacity | None
    growth: Growth | None
    forecast: Forecast
    samples: list[HistoryPoint]


# ── Store ──────────────────────────────────────────────────────────────


def server_key(api_url: str) -> str:
    """Hash of the configured endpoint, so the file never holds its address."""
    url = urlparse(api_url)
    port = url.port or (443 if url.scheme == "https" else 80)
    return hashlib.sha256(f"{url.hostname}:{port}{url.path}".encode()).hexdigest()


def sample_from_capacity(capacity: Capacity | None, at: int) -> Sample | None:
    """``capacity`` as a sample, or None when it is missing, partial or implausible."""
    if not isinstance(capacity, dict):
        return None
    values: list[int] = []
    for key in ("total", "used", "free"):
        size: Any = capacity.get(key)
        value = size.get("bytes") if isinstance(size, dict) else None
        if type(value) is not int or not 0 <= value <= MAX_BYTES:
            return None
        values.append(value)
    total, used, free = values
    # A stopped array reports no capacity at all: that is not an empty array.
    if total == 0 or used > total or free > total:
        return None
    return Sample(at, total, used, free)


@contextmanager
def _database(path: Path, *, read_only: bool) -> Iterator[sqlite3.Connection]:
    """A connection for one operation; every failure becomes a bare ``HistoryError``."""
    try:
        uri = f"{path.absolute().as_uri()}?mode={'ro' if read_only else 'rwc'}"
        with closing(
            sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_S, isolation_level=None)
        ) as db:
            yield db
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise HistoryError(type(exc).__name__) from None


def record_sample(path: Path, server: str, sample: Sample) -> bool:
    """Store the first sample of each hour and prune expired ones. True if stored."""
    with _database(path, read_only=False) as db:
        # Take the write lock up front: other server processes may share the file.
        db.execute("BEGIN IMMEDIATE")
        db.execute(_SCHEMA)
        stored = (
            db.execute(
                "INSERT OR IGNORE INTO capacity_samples VALUES (?, ?, ?, ?, ?, ?)",
                (server, sample.at // SAMPLE_INTERVAL_S, *sample),
            ).rowcount
            == 1
        )
        if stored:
            db.execute(
                "DELETE FROM capacity_samples WHERE at < ?", (sample.at - RETENTION_DAYS * DAY,)
            )
        db.execute("COMMIT")
        return stored


def load_samples(path: Path, server: str, since: int, until: int) -> list[Sample]:
    """This server's samples in the period, oldest first. Never creates the file."""
    with _database(path, read_only=True) as db:
        # Nothing recorded yet, in a file that exists but has no table.
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'capacity_samples'"
        ).fetchone():
            return []
        rows = db.execute(
            "SELECT at, total, used, free FROM capacity_samples"
            " WHERE server = ? AND at BETWEEN ? AND ? ORDER BY at",
            (server, since, until),
        )
        return [Sample(*row) for row in rows]


# ── Analysis ───────────────────────────────────────────────────────────


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _size(num_bytes: int) -> Size:
    """A ``Size`` that also reads well for a decrease."""
    human = human_size(abs(num_bytes))
    return {"bytes": num_bytes, "human": f"-{human}" if num_bytes < 0 else human}


def _thin(samples: list[Sample], limit: int = MAX_POINTS) -> list[Sample]:
    """At most ``limit`` evenly spaced samples, always with the first and the last."""
    if len(samples) <= limit:
        return samples
    step = (len(samples) - 1) / (limit - 1)
    return [samples[round(i * step)] for i in range(limit)]


def _daily_growth(samples: list[Sample]) -> tuple[float, float, float] | None:
    """Lower quartile, median and upper quartile of bytes added per day.

    Taken over the slope between every pair of days (Theil-Sen), so gaps don't
    matter and one large copy or cleanup doesn't dominate as it would in a line
    fit. None until the samples cover ``MIN_FORECAST_DAYS``.
    """
    daily = list({s.at // DAY: s for s in samples}.values())  # the last sample of each UTC day
    if len(daily) < MIN_FORECAST_DAYS or samples[-1].at - samples[0].at < MIN_FORECAST_DAYS * DAY:
        return None
    slopes = [
        (b.used - a.used) / (b.at - a.at) * DAY
        for a, b in combinations(daily, 2)
        if b.at - a.at >= MIN_PAIR_GAP_S
    ]
    low, median, high = statistics.quantiles(slopes, n=4, method="inclusive")
    return low, median, high


def _no_date(status: ForecastStatus, reason: str) -> Forecast:
    return {
        "status": status,
        "reason": reason,
        "days_to_full": None,
        "full_at": None,
        "days_to_full_range": None,
    }


def _forecast(
    latest: Sample | None, rates: tuple[float, float, float] | None, now: int
) -> Forecast:
    if latest is None:
        return _no_date("insufficient_data", "No samples in this period.")
    if now - latest.at > MAX_SAMPLE_AGE_S:
        return _no_date("insufficient_data", "The latest sample is more than 2 days old.")
    if latest.free == 0:
        return _no_date("full", "The latest sample has no free space.")
    if rates is None:
        return _no_date(
            "insufficient_data",
            f"Needs samples on at least {MIN_FORECAST_DAYS} days, spanning at least "
            f"{MIN_FORECAST_DAYS} days, at the current array size.",
        )
    low, median, high = rates
    if median <= 0:
        return _no_date("not_growing", "Used space is typically flat or shrinking.")
    if low <= 0:
        return _no_date("unreliable", "Growth is too uneven to project a date.")

    def days_left(rate: float) -> float:
        return max(0.0, (latest.at - now) / DAY + latest.free / rate)

    days = days_left(median)
    if days > HORIZON_DAYS:
        return _no_date(
            "beyond_horizon", f"More than {HORIZON_DAYS // 365} years away at the typical rate."
        )
    slowest = days_left(low)
    return {
        "status": "ok",
        "reason": "Assumes the typical daily growth in this period continues.",
        "days_to_full": round(days, 1),
        "full_at": _iso(now + days * DAY),
        "days_to_full_range": {
            "earliest": round(days_left(high), 1),
            "latest": round(slowest, 1) if slowest <= HORIZON_DAYS else None,
        },
    }


def summarize(samples: list[Sample], *, window_days: int, now: int) -> StorageHistory:
    """Shape ``samples`` (oldest first) into the tool result."""
    latest = samples[-1] if samples else None
    # Adding, removing or replacing a disk moves ``used`` for reasons other than
    # growth, so only samples of the current array size are compared.
    same_size = [
        s
        for s in samples
        if latest and abs(s.total - latest.total) <= latest.total * SAME_SIZE_TOLERANCE
    ]
    rates = _daily_growth(same_size)
    growth: Growth | None = None
    if len(same_size) > 1:
        first, last = same_size[0], same_size[-1]
        growth = {
            "change": _size(last.used - first.used),
            "span_days": round((last.at - first.at) / DAY, 1),
            "per_day": _size(round(rates[1])) if rates else None,
        }
    return {
        "window_days": window_days,
        "sample_count": len(samples),
        "resized_samples_excluded": len(samples) - len(same_size),
        "latest": {
            "at": _iso(latest.at),
            "total": _size(latest.total),
            "used": _size(latest.used),
            "free": _size(latest.free),
            "used_pct": round(100 * latest.used / latest.total, 1),
        }
        if latest
        else None,
        "growth": growth,
        "forecast": _forecast(latest, rates, now),
        "samples": [
            {"at": _iso(s.at), "total": _size(s.total), "used": _size(s.used)}
            for s in _thin(samples)
        ],
    }


def read_history(path: Path, server: str, *, days: int, now: int) -> StorageHistory:
    try:
        exists = path.exists()
    except (OSError, ValueError) as exc:
        raise HistoryError(type(exc).__name__) from None
    samples = load_samples(path, server, now - days * DAY, now) if exists else []
    return summarize(samples, window_days=days, now=now)
