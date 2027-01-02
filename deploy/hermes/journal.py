"""Optional incident journal for the collector: one private SQLite file, no network.

``Journal.record`` stores what a watch reading proves. ``read_journal`` and the command
line print it as JSON. The contract is documented in ``journal.md``.
"""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
from contextlib import closing, contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path

APPLICATION_ID = 0x4E41534A  # "NASJ"
VERSION = 1
BUSY_TIMEOUT_S = 5.0
RETENTION_S = 90 * 86400
MAX_OPEN = 1000
MAX_CLOSED = 1000
MAX_TRANSITIONS = 100
MAX_ENTITY_CHARS = 255
# Two collectors can finish out of order by about one read. More is a clock change.
REORDER_S = 120

# Finding code -> the checks that must be ok before its absence means anything.
# Codes with severity "unknown" are missing evidence, so they only affect coverage.
CHECKS = {
    "array_not_started": ("array",),
    "disk_unhealthy": ("array",),
    "parity_errors": ("array",),
    "capacity_high": ("array", "capacity"),
    "ups_on_battery": ("ups",),
    "ups_low_battery": ("ups",),
    "ups_charge_low": ("ups",),
    "ups_runtime_low": ("ups",),
    "temperature_high": ("temperature",),
    "unread_alert": ("alerts", "notifications"),
    "unread_warning": ("alerts", "notifications"),
    "container_not_running": ("containers",),
    "container_missing": ("containers",),
    "vm_not_running": ("vms",),
    "vm_missing": ("vms",),
}
COVERAGE_CODES = {
    "capacity_unknown": "capacity",
    "container_state_unknown": "containers",
    "vm_state_unknown": "vms",
    "check_failed": None,
}
ALWAYS_CHECKED = ("array", "capacity", "ups", "notifications", "alerts", "temperature")
SERVICES = {"container": "containers", "vm": "vms"}
DOWN = ("not_running", "missing")
STATUSES = ("ok", "failed", "partial", "skipped", "not_configured")
# Stands for unread notifications that came without an id.
UNIDENTIFIED = "notifications"

_SCHEMA = (
    """CREATE TABLE scopes (
        scope TEXT PRIMARY KEY,
        observed_at INTEGER NOT NULL,
        unrecorded INTEGER NOT NULL
    )""",
    """CREATE TABLE coverage (
        scope TEXT NOT NULL,
        name TEXT NOT NULL,
        status TEXT NOT NULL,
        since INTEGER NOT NULL,
        last_ok INTEGER,
        PRIMARY KEY (scope, name)
    )""",
    """CREATE TABLE coverage_changes (
        id INTEGER PRIMARY KEY,
        scope TEXT NOT NULL,
        name TEXT NOT NULL,
        at INTEGER NOT NULL,
        status TEXT NOT NULL
    )""",
    "CREATE INDEX coverage_changes_by_check ON coverage_changes (scope, name)",
    """CREATE TABLE incidents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        scope TEXT NOT NULL,
        code TEXT NOT NULL,
        entity TEXT NOT NULL,
        severity TEXT NOT NULL,
        first_seen INTEGER NOT NULL,
        opened_at INTEGER NOT NULL,
        last_seen INTEGER NOT NULL,
        closed_at INTEGER,
        recurrences INTEGER NOT NULL DEFAULT 0,
        evidence TEXT NOT NULL,
        warning_pct INTEGER,
        critical_pct INTEGER,
        content TEXT,
        UNIQUE (scope, code, entity)
    )""",
    """CREATE TABLE transitions (
        id INTEGER PRIMARY KEY,
        incident INTEGER NOT NULL REFERENCES incidents (id) ON DELETE CASCADE,
        at INTEGER NOT NULL,
        kind TEXT NOT NULL,
        severity TEXT NOT NULL,
        previous TEXT
    )""",
    "CREATE INDEX transitions_by_incident ON transitions (incident)",
)


class JournalError(Exception):
    """Safe to print: never carries a path, a name or the cause's text."""


def profile_scope(profile):
    """Default identity of a profile. The path is hashed, so two profiles never share one."""
    path = Path(profile).resolve()
    return f"{path.name}-{hashlib.sha256(str(path).encode()).hexdigest()[:12]}"


def valid_scope(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value):
        raise argparse.ArgumentTypeError("use 1-64 letters, digits, dots, dashes or underscores")
    return value


# ── Store ──────────────────────────────────────────────────────────────


def _is_empty(db):
    """True for a new file, False for a journal. Anything else is refused untouched."""
    application = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if (application, version) == (APPLICATION_ID, VERSION):
        return False
    tables = db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]
    if (application, version, tables) == (0, 0, 0):
        return True
    raise JournalError("The file is not a compatible journal. It was left unchanged.")


@contextmanager
def _open(path, *, write):
    """One transaction. Leaving it by an exception rolls everything back."""
    try:
        if write:
            # Create it private: SQLite would use the umask.
            with suppress(FileExistsError):
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and info.st_mode & 0o077):
            raise JournalError("The journal must be a regular file with mode 0600.")
        uri = f"{Path(path).absolute().as_uri()}?mode={'rw' if write else 'ro'}"
        with closing(
            sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_S, isolation_level=None)
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.execute("COMMIT")
    except FileNotFoundError:
        raise JournalError("The journal or its directory does not exist.") from None
    except (sqlite3.Error, OSError, ValueError):
        raise JournalError("The journal is locked, damaged or not accessible.") from None


# ── Judging a reading ──────────────────────────────────────────────────


def _percent(policy, name, default):
    """The limit as the watch tool reads it: it also accepts "90", 90.0 and "90.0"."""
    return int(float(policy.get(name, default)))


def _digest(prefix, text):
    return f"{prefix}:{hashlib.sha256(text.encode()).hexdigest()[:32]}"


def _entity(code, finding):
    """What to store for the finding's entity, or None for a notification without an id."""
    entity, observed = str(finding["entity"]), finding.get("observed")
    if code.startswith("unread_"):
        # The watch tool falls back to the title, then to "unnamed", and reports a bare
        # count as a number. Unraid builds ids from the event title, so hash those too.
        if observed == entity or (observed is None and entity == "unnamed"):
            return None
        return _digest("notification", entity) if isinstance(observed, str | None) else None
    return entity if len(entity) <= MAX_ENTITY_CHARS else _digest("name", entity)


class _Reading:
    """The parts of a watch result the journal relies on, without text or measurements."""

    def __init__(self, policy, data):
        self.array_state = data.get("array_state")
        self.alerts_omitted = data.get("alerts_omitted")
        self.warning_pct = _percent(policy, "warning_pct", 90)
        self.critical_pct = _percent(policy, "critical_pct", 95)
        self.required = {
            kind: set(policy.get(f"required_{check}") or []) for kind, check in SERVICES.items()
        }
        self.found = {}  # (code, entity) -> severity
        self.contents = {}  # (code, entity) -> digest of a notification's title
        self.unidentified = set()  # codes
        self.unknown = set()  # entities whose state could not be read
        self.unrecorded = 0
        gaps = set()
        for finding in data["findings"]:
            code, severity = finding["code"], finding["severity"]
            if code in COVERAGE_CODES:
                gaps.add(COVERAGE_CODES[code])
                self.unknown.add((code.partition("_")[0], finding["entity"]))
            elif code not in CHECKS or severity not in ("warning", "critical"):
                self.unrecorded += 1
            elif (entity := _entity(code, finding)) is None:
                self.unidentified.add(code)
            elif self.found.get((code, entity)) != "critical":
                # Two sensors can share a name. Keep the worse one.
                self.found[code, entity] = severity
                if code.startswith("unread_") and finding.get("observed") is not None:
                    self.contents[code, entity] = _digest("title", finding["observed"])

        reported = data["checks"]
        self.coverage = {}
        self.services_ok = set()  # checks that listed every service
        for name in (*ALWAYS_CHECKED, *SERVICES.values()):
            watched = name in ALWAYS_CHECKED or policy.get(f"required_{name}")
            if name not in reported and not watched:
                continue
            status = reported.get(name)
            self.coverage[name] = status if status in STATUSES else "failed"
            if status == "ok" and name in SERVICES.values():
                self.services_ok.add(name)
            if name in gaps and status == "ok":
                self.coverage[name] = "partial"
        if self.coverage["alerts"] == "ok":
            if self.alerts_omitted != 0:
                self.coverage["alerts"] = "truncated"
            elif self.unidentified:
                self.coverage["alerts"] = "unidentified"

    def _none_unread(self, code):
        # The watch tool reports a counter above zero unless it lists or omits an alert.
        return (
            self.coverage["notifications"] == "ok"
            and self.alerts_omitted == 0
            and code not in self.unidentified
            and not any(found == code for found, _ in self.found)
        )

    def explain_absence(self, incident):
        """Why an open incident is not in this reading. Only "absent" is a recovery."""
        code, entity = incident["code"], incident["entity"]
        kind = code.partition("_")[0]
        if kind in SERVICES and entity not in self.required[kind]:
            return "not_watched"
        if kind in SERVICES:
            # One service with an unreadable state does not hide the others.
            if SERVICES[kind] not in self.services_ok or (kind, entity) in self.unknown:
                return "incomplete"
            # Stopped, then missing: still down, whichever finding says so.
            if any((f"{kind}_{problem}", entity) in self.found for problem in DOWN):
                return "still_down"
        elif entity == UNIDENTIFIED and code.startswith("unread_") and self._none_unread(code):
            return "absent"  # the counter that opened it is enough to close it
        elif any(self.coverage.get(check) != "ok" for check in CHECKS[code]):
            return "incomplete"
        elif code == "array_not_started" and self.array_state != "STARTED":
            return "not_watched"  # expect_array_started is now false
        elif code == "capacity_high":
            # Under a raised limit the same usage is no longer a finding.
            if self.warning_pct > incident["warning_pct"]:
                return "not_watched"
        elif (
            code in ("ups_charge_low", "ups_runtime_low")
            and ("ups_on_battery", entity) in self.found
        ):
            # They are only judged on battery, and the reading may be missing there.
            return "incomplete"
        return "absent"


# ── Recording ──────────────────────────────────────────────────────────


class Journal:
    def __init__(self, path, scope):
        self.path = Path(path)
        self.scope = scope

    def record(self, at, policy=None, data=None):
        """Apply one reading taken at Unix second ``at``; ``data=None`` if it failed.

        Returns the number of findings that could not be stored, or None when this
        reading, or a newer one, was already applied. Blocking: call it from a thread.
        """
        try:
            reading = None if data is None else _Reading(policy or {}, data)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise JournalError("The watch result has an unexpected shape.") from None
        with _open(self.path, write=True) as db:
            if _is_empty(db):
                for statement in _SCHEMA:
                    db.execute(statement)
                db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                db.execute(f"PRAGMA user_version = {VERSION}")
            previous = db.execute(
                "SELECT observed_at FROM scopes WHERE scope = ?", (self.scope,)
            ).fetchone()
            if previous and at <= previous[0]:
                if previous[0] - at > REORDER_S:
                    raise JournalError("The clock is earlier than the last journal entry.")
                return None
            return _Update(db, self.scope, at).apply(reading)


class _Update:
    def __init__(self, db, scope, at):
        self.db, self.scope, self.at = db, scope, at

    def apply(self, reading):
        # First, so a problem that returns after the retention period starts afresh.
        self.db.execute(
            "DELETE FROM incidents WHERE scope = ? AND closed_at < ?",
            (self.scope, self.at - RETENTION_S),
        )
        unrecorded = 0
        if reading is None:
            self.db.execute(
                "UPDATE incidents SET evidence = 'unavailable'"
                " WHERE scope = ? AND closed_at IS NULL",
                (self.scope,),
            )
        else:
            unrecorded = reading.unrecorded + self._incidents(reading)
        self._coverage(reading)
        self.db.execute(
            "INSERT OR REPLACE INTO scopes VALUES (?, ?, ?)", (self.scope, self.at, unrecorded)
        )
        self._prune()
        return unrecorded

    def _open_incidents(self):
        return self.db.execute(
            "SELECT * FROM incidents WHERE scope = ? AND closed_at IS NULL", (self.scope,)
        ).fetchall()

    def _incidents(self, reading):
        unrecorded = 0
        for (code, entity), severity in sorted(reading.found.items()):
            unrecorded += not self._seen(reading, code, entity, severity)
        for code in sorted(reading.unidentified):
            # Probably an alert we already track, in a reading that lost its id.
            known = any(
                row["code"] == code and row["entity"] != UNIDENTIFIED
                for row in self._open_incidents()
            )
            if not known or self._find(code, UNIDENTIFIED, only_open=True):
                unrecorded += not self._seen(reading, code, UNIDENTIFIED, "warning")

        rows = self._open_incidents()
        for row in rows:
            if row["last_seen"] == self.at:
                continue
            reason = reading.explain_absence(row)
            if reason == "absent" and row["code"].startswith("unread_"):
                reason = self._explain_notification(row, rows)
            if reason in ("absent", "superseded"):
                self.db.execute(
                    "UPDATE incidents SET closed_at = ?, evidence = ? WHERE id = ?",
                    (self.at, reason, row["id"]),
                )
                kind = "resolved" if reason == "absent" else reason
                self._transition(row["id"], kind, row["severity"], row["severity"])
            else:
                self.db.execute(
                    "UPDATE incidents SET evidence = ? WHERE id = ?", (reason, row["id"])
                )
        return unrecorded

    def _explain_notification(self, row, rows):
        listed = [r for r in rows if r["code"] == row["code"] and r["last_seen"] == self.at]
        if row["entity"] == UNIDENTIFIED:
            # Its ids are known again, and have incidents of their own.
            return "superseded" if listed else "absent"
        # Unraid hides an unread notification behind a newer one with the same content.
        for newer in listed:
            possible = None in (row["content"], newer["content"])
            if newer["opened_at"] > row["last_seen"] and (
                possible or newer["content"] == row["content"]
            ):
                return "incomplete"
        return "absent"

    def _find(self, code, entity, *, only_open=False):
        return self.db.execute(
            "SELECT * FROM incidents WHERE scope = ? AND code = ? AND entity = ?"
            + (" AND closed_at IS NULL" if only_open else ""),
            (self.scope, code, entity),
        ).fetchone()

    def _seen(self, reading, code, entity, severity):
        """Open, reopen or refresh one incident. False if the store is full."""
        limits = (None, None)
        if code == "capacity_high":
            limits = (reading.warning_pct, reading.critical_pct)
        content = reading.contents.get((code, entity))
        row = self._find(code, entity)
        if (row is None or row["closed_at"] is not None) and len(
            self._open_incidents()
        ) >= MAX_OPEN:
            return False
        if row is None:
            cursor = self.db.execute(
                "INSERT INTO incidents (scope, code, entity, severity, first_seen, opened_at,"
                " last_seen, evidence, warning_pct, critical_pct, content)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 'confirmed', ?, ?, ?)",
                (self.scope, code, entity, severity, self.at, self.at, self.at, *limits, content),
            )
            self._transition(cursor.lastrowid, "opened", severity, None)
            return True
        if row["closed_at"] is not None:
            self.db.execute(
                "UPDATE incidents SET opened_at = ?, closed_at = NULL,"
                " recurrences = recurrences + 1 WHERE id = ?",
                (self.at, row["id"]),
            )
            self._transition(row["id"], "reopened", severity, row["severity"])
        elif row["severity"] != severity:
            same_limits = limits == (row["warning_pct"], row["critical_pct"])
            kind = "severity" if same_limits else "reclassified"
            self._transition(row["id"], kind, severity, row["severity"])
        self.db.execute(
            "UPDATE incidents SET severity = ?, last_seen = ?, evidence = 'confirmed',"
            " warning_pct = ?, critical_pct = ? WHERE id = ?",
            (severity, self.at, *limits, row["id"]),
        )
        return True

    def _transition(self, incident, kind, severity, previous):
        self.db.execute(
            "INSERT INTO transitions (incident, at, kind, severity, previous)"
            " VALUES (?, ?, ?, ?, ?)",
            (incident, self.at, kind, severity, previous),
        )
        self.db.execute(
            "DELETE FROM transitions WHERE id IN (SELECT id FROM transitions"
            " WHERE incident = ? ORDER BY id DESC LIMIT -1 OFFSET ?)",
            (incident, MAX_TRANSITIONS),
        )

    def _coverage(self, reading):
        before = {
            row["name"]: row
            for row in self.db.execute("SELECT * FROM coverage WHERE scope = ?", (self.scope,))
        }
        if reading is None:
            now = {
                name: "unavailable"
                for name, row in before.items()
                if row["status"] != "not_watched"
            }
            now["watch"] = "unavailable"
        else:
            now = {**dict.fromkeys(before, "not_watched"), "watch": "ok", **reading.coverage}
        for name, status in now.items():
            row = before.get(name)
            changed = row is None or row["status"] != status
            since = self.at if changed else row["since"]
            last_ok = self.at if status == "ok" else row["last_ok"] if row else None
            self.db.execute(
                "INSERT OR REPLACE INTO coverage VALUES (?, ?, ?, ?, ?)",
                (self.scope, name, status, since, last_ok),
            )
            if changed:
                self.db.execute(
                    "INSERT INTO coverage_changes (scope, name, at, status) VALUES (?, ?, ?, ?)",
                    (self.scope, name, self.at, status),
                )
                self.db.execute(
                    "DELETE FROM coverage_changes WHERE id IN (SELECT id FROM coverage_changes"
                    " WHERE scope = ? AND name = ? ORDER BY id DESC LIMIT -1 OFFSET ?)",
                    (self.scope, name, MAX_TRANSITIONS),
                )

    def _prune(self):
        self.db.execute(
            "DELETE FROM incidents WHERE id IN (SELECT id FROM incidents"
            " WHERE scope = ? AND closed_at IS NOT NULL"
            " ORDER BY closed_at DESC, id DESC LIMIT -1 OFFSET ?)",
            (self.scope, MAX_CLOSED),
        )


# ── Reading it back ────────────────────────────────────────────────────


def _iso(at):
    return None if at is None else datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _incident(db, row):
    return {
        "id": row["id"],
        "code": row["code"],
        "entity": row["entity"],
        "open": row["closed_at"] is None,
        "severity": row["severity"],
        "evidence": row["evidence"],
        "first_seen": _iso(row["first_seen"]),
        "opened_at": _iso(row["opened_at"]),
        "last_seen": _iso(row["last_seen"]),
        "closed_at": _iso(row["closed_at"]),
        "recurrences": row["recurrences"],
        "transitions": [
            {
                "at": _iso(t["at"]),
                "kind": t["kind"],
                "severity": t["severity"],
                "previous": t["previous"],
            }
            for t in db.execute(
                "SELECT * FROM transitions WHERE incident = ? ORDER BY id", (row["id"],)
            )
        ],
    }


def _check(db, row):
    return {
        "status": row["status"],
        "since": _iso(row["since"]),
        "last_ok": _iso(row["last_ok"]),
        "changes": [
            {"at": _iso(c["at"]), "status": c["status"]}
            for c in db.execute(
                "SELECT * FROM coverage_changes WHERE scope = ? AND name = ? ORDER BY id",
                (row["scope"], row["name"]),
            )
        ],
    }


def read_journal(path, scope=None):
    """Everything stored, per scope, or for one scope. Opens the file read-only."""
    with _open(path, write=False) as db:
        if _is_empty(db):
            return {"version": VERSION, "scopes": {}}
        scopes = {}
        for row in db.execute(
            "SELECT * FROM scopes WHERE ? IS NULL OR scope = ? ORDER BY scope", (scope, scope)
        ):
            name = row["scope"]
            scopes[name] = {
                "observed_at": _iso(row["observed_at"]),
                "unrecorded": row["unrecorded"],
                "coverage": {
                    check["name"]: _check(db, check)
                    for check in db.execute(
                        "SELECT * FROM coverage WHERE scope = ? ORDER BY name", (name,)
                    )
                },
                "incidents": [
                    _incident(db, incident)
                    for incident in db.execute(
                        "SELECT * FROM incidents WHERE scope = ?"
                        " ORDER BY closed_at IS NOT NULL, closed_at DESC, id",
                        (name,),
                    )
                ],
            }
        return {"version": VERSION, "scopes": scopes}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Print the incident journal as JSON")
    parser.add_argument("journal", type=Path)
    parser.add_argument("--scope", help="Print only this scope")
    args = parser.parse_args()
    try:
        print(json.dumps(read_journal(args.journal, args.scope), indent=2))
    except JournalError as exc:
        sys.exit(str(exc))
