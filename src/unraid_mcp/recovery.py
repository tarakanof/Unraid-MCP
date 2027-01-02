"""Persistent cooldown for automatic container recovery.

One SQLite row per server and container holds the time of the last attempt. The
row is written *before* the start request, so a crash, a timeout or a failed
start still uses up the attempt: the store limits attempts, not successes.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

# How long a process waits for another one that is writing the same database.
_BUSY_TIMEOUT_S = 5.0

_CREATE = """
CREATE TABLE IF NOT EXISTS recovery_attempts (
    server TEXT NOT NULL,
    container TEXT NOT NULL,
    attempted_at REAL NOT NULL,
    PRIMARY KEY (server, container)
)
"""


def claim_attempt(
    db: Path, server: str, container: str, *, cooldown_s: float, now: float
) -> float | None:
    """Record an attempt and return None, or return the seconds left to wait.

    The check and the write share one ``BEGIN IMMEDIATE`` transaction, so of several
    processes racing for a target exactly one gets None. ``now`` is wall-clock time
    (it must survive restarts). A clock set back reads as "still cooling down".
    Blocking: call it from a thread. Raises ``sqlite3.Error`` if the store fails.
    """
    with closing(sqlite3.connect(db, timeout=_BUSY_TIMEOUT_S, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Closing without COMMIT rolls back.
        conn.execute(_CREATE)
        row = conn.execute(
            "SELECT attempted_at FROM recovery_attempts WHERE server = ? AND container = ?",
            (server, container),
        ).fetchone()
        if row is not None and (left := row[0] + cooldown_s - now) > 0:
            return left
        conn.execute(
            "INSERT OR REPLACE INTO recovery_attempts VALUES (?, ?, ?)", (server, container, now)
        )
        conn.execute("COMMIT")
    return None
