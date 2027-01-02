"""The collector's optional incident journal, on temporary files with a fake clock."""

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from deploy.hermes import collect, journal
from deploy.hermes.journal import Journal, JournalError, read_journal

from unraid_mcp.tools.misc import HealthInputs
from unraid_mcp.watch import Inventory, build_watch_status

HERMES = Path(journal.__file__).parent
CHECKS = ("array", "capacity", "ups", "notifications", "alerts", "temperature")


def finding(code, entity, severity="warning", observed=None):
    return {"code": code, "entity": entity, "severity": severity, "observed": observed}


def watch(*findings, omitted=0, state="STARTED", **checks):
    return {
        "checks": {**dict.fromkeys(CHECKS, "ok"), **checks},
        "findings": list(findings),
        "alerts_omitted": omitted,
        "array_state": state,
        "change_key": "key",
        "overall": "attention" if findings else "ok",
    }


def rows(path, table):
    with sqlite3.connect(path) as db:
        return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


@pytest.fixture
def path(tmp_path):
    return tmp_path / "incidents.db"


@pytest.fixture
def nas(path):
    return Journal(path, "nas")


def incidents(path, scope="nas"):
    return read_journal(path)["scopes"][scope]["incidents"]


def only(path):
    (incident,) = incidents(path)
    return incident


def kinds(incident):
    return [t["kind"] for t in incident["transitions"]]


def test_lifecycle_across_restarts(path):
    def record(at, data):
        # A new object each time: nothing may depend on process memory.
        assert Journal(path, "nas").record(at, {}, data) == 0

    hot = finding("capacity_high", "disk1", "warning", 91)
    record(100, watch())
    assert rows(path, "incidents") == 0
    record(200, watch(hot))
    record(300, watch(hot))
    assert (rows(path, "incidents"), rows(path, "transitions")) == (1, 1)
    record(400, watch({**hot, "severity": "critical"}))
    record(500, watch(finding("check_failed", "capacity", "unknown"), capacity="failed"))
    Journal(path, "nas").record(550)
    incident = only(path)
    assert incident["open"] and incident["evidence"] == "unavailable"
    assert incident["last_seen"] == "1970-01-01T00:06:40Z"
    record(600, watch())
    closed = only(path)
    assert closed["closed_at"] == "1970-01-01T00:10:00Z"
    assert closed["last_seen"] == "1970-01-01T00:06:40Z"
    record(700, watch(hot))

    assert only(path) == {
        "id": 1,
        "code": "capacity_high",
        "entity": "disk1",
        "open": True,
        "severity": "warning",
        "evidence": "confirmed",
        "first_seen": "1970-01-01T00:03:20Z",
        "opened_at": "1970-01-01T00:11:40Z",
        "last_seen": "1970-01-01T00:11:40Z",
        "closed_at": None,
        "recurrences": 1,
        "transitions": [
            {"at": at, "kind": kind, "severity": severity, "previous": previous}
            for at, kind, severity, previous in (
                ("1970-01-01T00:03:20Z", "opened", "warning", None),
                ("1970-01-01T00:06:40Z", "severity", "critical", "warning"),
                ("1970-01-01T00:10:00Z", "resolved", "critical", "critical"),
                ("1970-01-01T00:11:40Z", "reopened", "warning", "critical"),
            )
        ],
    }
    assert (rows(path, "incidents"), rows(path, "transitions")) == (1, 4)


def test_replayed_and_reordered_readings_change_nothing(nas, path):
    bad = watch(finding("parity_errors", "parity"))
    nas.record(1000, {}, bad)
    before = read_journal(path)
    assert nas.record(1000, {}, bad) is None
    assert nas.record(990, {}, watch()) is None
    assert read_journal(path) == before
    with pytest.raises(JournalError, match="clock"):
        nas.record(500, {}, watch())
    assert read_journal(path) == before


@pytest.mark.parametrize(
    ("code", "entity", "check"),
    [
        ("array_not_started", "array", "array"),
        ("disk_unhealthy", "disk1", "array"),
        ("parity_errors", "parity", "array"),
        ("capacity_high", "disk1", "capacity"),
        ("ups_on_battery", "ups", "ups"),
        ("temperature_high", "CPU", "temperature"),
        ("unread_alert", "id-1", "alerts"),
        ("unread_warning", "id-1", "notifications"),
        ("container_missing", "web", "containers"),
        ("vm_not_running", "web", "vms"),
    ],
)
def test_only_a_successful_check_resolves(nas, path, code, entity, check):
    policy = {"required_containers": ["web"], "required_vms": ["web"]}
    services = {"containers": "ok", "vms": "ok"}
    nas.record(1, policy, watch(finding(code, entity, observed="Title"), **services))
    at = 1
    for status in ("failed", "partial", "skipped", "not_configured", "something new"):
        at += 1
        nas.record(at, policy, watch(**{**services, check: status}))
        assert only(path)["open"], status
        assert only(path)["evidence"] == "incomplete", status
    without = watch(**services)
    del without["checks"][check]
    nas.record(at + 1, policy, without)
    assert only(path)["evidence"] == "incomplete"
    nas.record(at + 2, policy, watch(**services))
    assert not only(path)["open"]


def test_policy_edits_are_not_recovery(nas, path):
    down = finding("container_not_running", "web", "critical", "EXITED")
    hot = finding("capacity_high", "disk1", "critical", 96)
    stopped = finding("array_not_started", "array", "critical", "STOPPED")
    policy = {"required_containers": ["web"]}
    nas.record(1, policy, watch(down, hot, containers="ok"))
    relaxed = {"warning_pct": 97, "critical_pct": 98}
    nas.record(2, relaxed, watch())
    assert {i["evidence"] for i in incidents(path)} == {"not_watched"}
    assert read_journal(path)["scopes"]["nas"]["coverage"]["containers"]["status"] == "not_watched"
    nas.record(3, {"required_containers": ["web"]}, watch(containers="ok"))
    assert not any(i["open"] for i in incidents(path))

    nas.record(4, {}, watch(stopped, state="STOPPED"))
    nas.record(5, {"expect_array_started": False}, watch(state="STOPPED", capacity="skipped"))
    array = next(i for i in incidents(path) if i["code"] == "array_not_started")
    assert array["evidence"] == "not_watched"


def test_a_threshold_edit_is_not_a_severity_change(nas, path):
    hot = finding("capacity_high", "disk1", "critical", 96)
    nas.record(1, {}, watch(hot))
    nas.record(2, {"critical_pct": 99}, watch({**hot, "severity": "warning"}))
    assert kinds(only(path)) == ["opened", "reclassified"]
    # Last confirmed at 80, so leaving a later 90 limit proves nothing.
    nas.record(3, {"warning_pct": 80}, watch({**hot, "severity": "warning"}))
    nas.record(4, {"warning_pct": 90}, watch())
    assert only(path)["open"]


def test_a_service_stays_down_until_it_runs(nas, path):
    policy = {"required_containers": ["web", "db"]}
    nas.record(1, policy, watch(finding("container_not_running", "web"), containers="ok"))
    nas.record(2, policy, watch(finding("container_missing", "web"), containers="ok"))
    assert {i["code"]: i["evidence"] for i in incidents(path)} == {
        "container_not_running": "still_down",
        "container_missing": "confirmed",
    }
    unknown = finding("container_state_unknown", "web", "unknown")
    nas.record(3, policy, watch(unknown, containers="ok"))
    assert all(i["open"] for i in incidents(path))
    assert read_journal(path)["scopes"]["nas"]["coverage"]["containers"]["status"] == "partial"
    # Another service's unknown state does not matter.
    nas.record(4, policy, watch({**unknown, "entity": "db"}, containers="ok"))
    assert not any(i["open"] for i in incidents(path))


def test_ups_charge_is_not_judged_recovered_on_battery(nas, path):
    battery = finding("ups_on_battery", "ups", observed="ONBATT")
    low = finding("ups_low_battery", "ups", "critical", "ONBATT LOWBATT")
    nas.record(1, {}, watch(battery, low, finding("ups_charge_low", "ups", "critical", 5)))
    nas.record(2, {}, watch(battery))
    # The status was readable, so its low battery flag is known to be gone.
    assert {i["code"]: i["open"] for i in incidents(path)} == {
        "ups_on_battery": True,
        "ups_charge_low": True,
        "ups_low_battery": False,
    }
    nas.record(3, {}, watch())
    assert not any(i["open"] for i in incidents(path))


def test_omitted_and_hidden_alerts_stay_open(nas, path):
    first = finding("unread_alert", "First_1.notify", observed="First")
    second = finding("unread_alert", "First_2.notify", observed="First")
    nas.record(1, {}, watch(first))
    nas.record(2, {}, watch(omitted=3))
    assert only(path)["open"]
    assert read_journal(path)["scopes"]["nas"]["coverage"]["alerts"]["status"] == "truncated"
    # A newer notification with the same content hides the older one.
    nas.record(3, {}, watch(second))
    assert [i["open"] for i in incidents(path)] == [True, True]
    nas.record(4, {}, watch())
    assert [i["open"] for i in incidents(path)] == [False, False]


def test_an_unrelated_new_alert_does_not_hide_a_cleared_one(nas, path):
    nas.record(1, {}, watch(finding("unread_alert", "a.notify", observed="Disk")))
    nas.record(2, {}, watch(finding("unread_alert", "b.notify", observed="Power")))
    assert [i["open"] for i in incidents(path)] == [True, False]
    # Without a title it could be the same one.
    nas.record(3, {}, watch(finding("unread_alert", "c.notify")))
    assert [i["open"] for i in incidents(path)] == [True, True, False]


def test_the_unread_counter_closes_what_it_opened(nas, path):
    def record(at, *findings, **options):
        nas.record(at, {}, watch(*findings, **{"alerts": "failed", **options}))

    count = finding("unread_alert", "notifications", observed=2)
    record(1, count)
    record(2, notifications="failed")
    record(3, omitted=1)
    assert only(path)["open"]
    record(4)
    assert kinds(only(path)) == ["opened", "resolved"]
    record(5, count)
    assert only(path)["recurrences"] == 1
    # The counter does not speak for an alert that had an id.
    nas.record(6, {}, watch(finding("unread_warning", "w.notify", observed="W")))
    record(7)
    assert [i["code"] for i in incidents(path) if i["open"]] == ["unread_warning"]


@pytest.mark.parametrize("limit", ["90", "90.0", 90.0, 90])
def test_limits_are_read_like_the_watch_tool_reads_them(nas, path, limit):
    nas.record(1, {"warning_pct": limit}, watch(finding("capacity_high", "disk1")))
    nas.record(2, {"warning_pct": limit}, watch())
    assert not only(path)["open"]


def test_notifications_without_an_id(nas, path):
    count = finding("unread_alert", "notifications", observed=2)
    title = finding("unread_alert", "Secret title", observed="Secret title")
    nas.record(1, {}, watch(count, alerts="failed"))
    nas.record(2, {}, watch(title, finding("unread_alert", "unnamed")))
    assert only(path)["entity"] == "notifications"
    assert read_journal(path)["scopes"]["nas"]["coverage"]["alerts"]["status"] == "unidentified"
    nas.record(3, {}, watch(finding("unread_alert", "a.notify", observed="Secret title")))
    identified, aggregate = incidents(path)
    assert kinds(aggregate) == ["opened", "superseded"]
    # Losing the id again must not add a second incident for the same alert.
    nas.record(4, {}, watch(count, alerts="failed"))
    assert [i["open"] for i in incidents(path)] == [True, False]
    assert incidents(path)[0]["id"] == identified["id"]


def test_matches_the_real_watch_result(nas, path):
    """Guards the code names, check names and title fallback against changes in watch.py."""
    alerts = [
        {"id": None, "title": "No id", "importance": "ALERT"},
        {"id": "x.notify", "title": "Disk warm", "importance": "WARNING"},
    ]
    sensor = {"name": "CPU", "level": "critical", "current": {"value": 99, "unit": "C"}}
    ups = {"id": "u", "name": "ups", "status": "ONBATT LOWBATT"}
    ups["battery"] = {"chargeLevel": 1, "estimatedRuntime": 1}
    size = {"used": {"bytes": 99}, "total": {"bytes": 100}}

    def result(alerts, state="STARTED"):
        array = {"state": state, "capacity": size, "parity_check": {"errors": 2}}
        array["data_disks"] = [{"name": "disk1", "color": "red-on", "health": "failed"}]
        health = HealthInputs(
            array=array,
            ups=[ups],
            overview={"unread": {"alert": 1, "warning": 1}},
            alerts=alerts,
            alerts_ok=True,
            sensors=[sensor],
            checks=dict.fromkeys(("array", "ups", "notifications", "temperature"), "ok"),
            members_complete=True,
        )
        return build_watch_status(
            health,
            required_containers=["a", "b", "c"],
            containers=Inventory({"a": "EXITED", "c": None}, ok=True),
            required_vms=["a", "b", "c"],
            vms=Inventory({"a": "PAUSED", "c": None}, ok=True),
            expect_array_started=True,
            warning_pct=90,
            critical_pct=95,
        )

    policy = {"required_containers": ["a", "b", "c"], "required_vms": ["a", "b", "c"]}
    assert nas.record(1, policy, result(alerts)) == 0
    assert nas.record(2, policy, result([], "STOPPED")) == 0
    found = incidents(path)
    assert {i["code"] for i in found} == set(journal.CHECKS)
    by_code = {i["code"]: i for i in found}
    assert by_code["unread_alert"]["entity"] == "notifications"
    assert by_code["unread_warning"]["entity"].startswith("notification:")
    assert by_code["unread_warning"]["open"]
    assert set(read_journal(path)["scopes"]["nas"]["coverage"]) == {
        *CHECKS,
        "containers",
        "vms",
        "watch",
    }


def test_coverage_changes_are_kept(nas, path):
    nas.record(60, {}, watch())
    nas.record(120)
    nas.record(180)
    nas.record(240, {}, watch(ups="not_configured"))
    coverage = read_journal(path)["scopes"]["nas"]["coverage"]
    assert coverage["watch"] == {
        "status": "ok",
        "since": "1970-01-01T00:04:00Z",
        "last_ok": "1970-01-01T00:04:00Z",
        "changes": [
            {"at": "1970-01-01T00:01:00Z", "status": "ok"},
            {"at": "1970-01-01T00:02:00Z", "status": "unavailable"},
            {"at": "1970-01-01T00:04:00Z", "status": "ok"},
        ],
    }
    assert coverage["ups"]["last_ok"] == "1970-01-01T00:01:00Z"


def test_profiles_do_not_share_incidents(path, tmp_path):
    policy = {"required_containers": ["web"]}
    one, two = (journal.profile_scope(tmp_path / home / "nas") for home in ("a", "b"))
    assert one != two
    for scope in (one, two):
        Journal(path, scope).record(
            1, policy, watch(finding("container_missing", "web"), containers="ok")
        )
    Journal(path, one).record(2, policy, watch(containers="ok"))
    assert [i["open"] for i in incidents(path, one)] == [False]
    assert [i["open"] for i in incidents(path, two)] == [True]
    assert list(read_journal(path, two)["scopes"]) == [two]


def test_simultaneous_writers(path):
    data = watch(finding("parity_errors", "parity"))

    def write(i):
        # Half replay one reading of a shared scope, half create the store for their own.
        return Journal(path, "nas" if i % 2 else f"nas-{i}").record(5, {}, data)

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(write, range(16)))
    assert results.count(0) == 9 and results.count(None) == 7
    assert (rows(path, "incidents"), rows(path, "transitions")) == (9, 9)


def test_retention(nas, path, monkeypatch):
    monkeypatch.setattr(journal, "MAX_OPEN", 3)
    monkeypatch.setattr(journal, "MAX_CLOSED", 2)
    monkeypatch.setattr(journal, "MAX_TRANSITIONS", 4)
    disks = [finding("disk_unhealthy", f"disk{i}") for i in range(4)]
    assert nas.record(1, {}, watch(*disks)) == 1
    assert read_journal(path)["scopes"]["nas"]["unrecorded"] == 1
    nas.record(2, {}, watch(disks[0]))
    assert [i["entity"] for i in incidents(path)] == ["disk0", "disk1", "disk2"]
    for at in range(3, 20):
        nas.record(at, {}, watch({**disks[0], "severity": ("warning", "critical")[at % 2]}))
    assert rows(path, "transitions") == 4 + 2 + 2

    later = 2 + journal.RETENTION_S
    nas.record(later, {}, watch(disks[0]))
    assert rows(path, "incidents") == 3
    nas.record(later + 1, {}, watch(disks[0], disks[1]))
    # The active one stays however old it is, and disk1 starts afresh.
    assert [(i["entity"], i["recurrences"]) for i in incidents(path)] == [
        ("disk0", 0),
        ("disk1", 0),
    ]
    assert rows(path, "transitions") == 4 + 1


def test_unusable_stores_are_refused_and_kept(nas, path, tmp_path):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE capacity_samples (x)")
    path.chmod(0o600)
    before = path.read_bytes()
    for use in (lambda: nas.record(1, {}, watch()), lambda: read_journal(path)):
        with pytest.raises(JournalError, match="not a compatible"):
            use()
    assert path.read_bytes() == before

    path.write_bytes(b"not a database, but long enough to have a header" * 20)
    with pytest.raises(JournalError, match="damaged"):
        nas.record(1, {}, watch())
    with pytest.raises(JournalError, match="does not exist"):
        Journal(tmp_path / "missing" / "x.db", "nas").record(1, {}, watch())
    with pytest.raises(JournalError, match="does not exist"):
        read_journal(tmp_path / "x.db")
    assert not (tmp_path / "x.db").exists()


def test_a_newer_version_is_refused(nas, path):
    nas.record(1, {}, watch())
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version = 2")
    with pytest.raises(JournalError, match="not a compatible"):
        nas.record(2, {}, watch())
    assert rows(path, "scopes") == 1


def test_locked_read_only_and_shared_files(nas, path, monkeypatch):
    monkeypatch.setattr(journal, "BUSY_TIMEOUT_S", 0.05)
    nas.record(1, {}, watch())
    assert path.stat().st_mode & 0o777 == 0o600
    before = read_journal(path)
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    with pytest.raises(JournalError, match="locked"):
        nas.record(2, {}, watch())
    other.close()
    if os.geteuid():
        path.chmod(0o400)
        with pytest.raises(JournalError, match="not accessible"):
            nas.record(2, {}, watch())
    path.chmod(0o644)
    with pytest.raises(JournalError, match="0600"):
        nas.record(2, {}, watch())
    path.chmod(0o600)
    assert read_journal(path) == before


def test_a_failed_update_is_rolled_back(nas, path, monkeypatch):
    nas.record(1, {}, watch())
    before = read_journal(path)

    def crash(self):
        raise RuntimeError

    with monkeypatch.context() as patch:
        patch.setattr(journal._Update, "_prune", crash)
        with pytest.raises(RuntimeError):
            nas.record(2, {}, watch(finding("parity_errors", "parity")))
    assert read_journal(path) == before
    assert nas.record(2, {}, watch(finding("parity_errors", "parity"))) == 0


async def test_collector_keeps_text_out_of_the_store(tmp_path, path, monkeypatch, capsys):
    data = watch(
        finding("unread_alert", "SENSITIVE_name_1.notify", observed="SENSITIVE title"),
        finding("unread_warning", "SENSITIVE other", observed="SENSITIVE other"),
        finding("ups_on_battery", "ups", observed="SENSITIVE status"),
        finding("code_from_the_future", "SENSITIVE entity"),
        finding("parity_errors", "parity", observed=987654321),
    )
    policy = {"required_containers": []}
    plain = {"overall": "attention", "change_key": "key"}

    async def snapshot(keep=None):
        if keep:
            keep(policy, data)
        return plain

    target = tmp_path / "nas-status.json"
    monkeypatch.setattr(collect, "snapshot", snapshot)
    assert not await collect.publish(target, Journal(path, "nas"))
    output = capsys.readouterr()
    assert "could not store 1 findings" in output.err and not output.out
    stored = path.read_bytes() + json.dumps(read_journal(path)).encode()
    for text in (b"SENSITIVE", b"987654321", b"from_the_future"):
        assert text not in stored
    # The Hermes comparison is the same with and without a journal.
    with_journal = json.loads(target.read_text())["snapshot"]
    assert await collect.publish(target)
    assert json.loads(target.read_text())["snapshot"] == with_journal == plain


async def test_journal_failure_does_not_stop_the_snapshot(tmp_path, monkeypatch, capsys):
    async def snapshot(keep=None):
        keep({}, {"findings": None, "secret": "SENSITIVE"})
        return {"overall": "ok"}

    target = tmp_path / "nas-status.json"
    monkeypatch.setattr(collect, "snapshot", snapshot)
    for store in (tmp_path / "missing" / "x.db", tmp_path / "x.db"):
        assert not await collect.publish(target, Journal(store, "nas"))
        assert json.loads(target.read_text())["snapshot"] == {"overall": "ok"}
    error = capsys.readouterr().err
    assert error.count("Incident journal not updated") == 2
    assert str(tmp_path) not in error and "SENSITIVE" not in error


async def test_failed_read_is_recorded_as_lost_coverage(tmp_path, nas, path, monkeypatch):
    nas.record(1, {}, watch(finding("parity_errors", "parity")))

    async def snapshot(keep=None):
        keep({}, watch())
        raise TimeoutError  # after the data arrived

    monkeypatch.setattr(collect, "snapshot", snapshot)
    assert not await collect.publish(tmp_path / "nas-status.json", nas)
    assert only(path)["evidence"] == "unavailable"


def test_command_line(tmp_path, path):
    def run(script, *args):
        return subprocess.run(
            [sys.executable, str(HERMES / script), *map(str, args)],
            # A blank token fails before any connection is made.
            env={**os.environ, "NAS_MCP_TOKEN": " ", "NAS_WATCH_OPTIONS": "{}"},
            capture_output=True,
            text=True,
            timeout=60,
        )

    done = run("collect.py", tmp_path, "--once", "--journal", path, "--journal-scope", "tower")
    assert done.returncode == 1 and "journal" not in done.stderr
    shown = run("journal.py", path, "--scope", "tower")
    assert shown.returncode == 0
    coverage = json.loads(shown.stdout)["scopes"]["tower"]["coverage"]
    assert coverage["watch"]["status"] == "unavailable"
    assert run("journal.py", tmp_path / "none.db").returncode == 1
    bad = run("collect.py", tmp_path, "--once", "--journal", path, "--journal-scope", "http://x/")
    assert bad.returncode == 2
    assert run("collect.py", tmp_path, "--once", "--journal-scope", "tower").returncode == 2
