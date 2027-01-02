"""Turn health inputs into stable, machine-readable findings for a scheduled caller.

Pure functions, no I/O: ``tools/watch.py`` fetches, this module judges. The rules
for disks, UPS, parity, temperature and notifications match
``formatting.summarize_health``; ``tests/test_watch.py`` checks that they agree.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from typing_extensions import TypedDict

from .formatting import _NVME_CRITICAL_C
from .types import Capacity

if TYPE_CHECKING:  # tools.misc is above this module
    from .tools.misc import HealthInputs

Severity = Literal["critical", "warning", "unknown"]
CheckStatus = Literal["ok", "failed", "partial", "skipped", "not_configured"]

_SEVERITIES: tuple[Severity, ...] = ("critical", "warning", "unknown")
_OVERALL = {"critical": "critical", "warning": "attention", "unknown": "degraded"}

UPS_MIN_CHARGE_PCT = 20
UPS_MIN_RUNTIME_S = 300
# Notifications reported one by one; the rest still count towards ``change_key``.
MAX_ALERT_FINDINGS = 20

# Unraid names the extra devices of a pool <pool>2, <pool>3...; only the first
# device carries the pool's file system usage.
_POOL_MEMBER = re.compile(r"(.*\D)\d+")


class WatchFinding(TypedDict):
    code: str
    entity: str
    severity: Severity
    observed: int | float | str | None
    threshold: int | float | str | None
    unit: str | None


class WatchStatus(TypedDict):
    # Semantics are in the get_watch_status docstring and docs/watch.md.
    overall: Literal["ok", "attention", "critical", "degraded"]
    checks: dict[str, CheckStatus]
    findings: list[WatchFinding]
    change_key: str
    array_state: str | None
    capacity: Capacity | None
    alerts_omitted: int


@dataclass(frozen=True)
class Inventory:
    """Observed state per exact name. ``ok`` is false when the list is unusable or
    incomplete, so a name absent from it proves nothing."""

    states: dict[str, str | None]
    ok: bool


@dataclass
class _Findings:
    items: list[WatchFinding] = field(default_factory=list)
    # A list, so a second sensor with the same name still changes the key.
    keys: list[tuple[str, str, str]] = field(default_factory=list)

    def add(
        self,
        code: str,
        entity: str | None,
        severity: Severity,
        observed: Any = None,
        threshold: Any = None,
        unit: str | None = None,
        *,
        key: str | None = None,
        listed: bool = True,
    ) -> None:
        """``key`` replaces ``entity`` in the change key when it is more stable."""
        entity = entity or "unnamed"
        self.keys.append((code, key or entity, severity))
        if listed:
            self.items.append(
                {
                    "code": code,
                    "entity": entity,
                    "severity": severity,
                    "observed": observed,
                    "threshold": threshold,
                    "unit": unit,
                }
            )

    def change_key(self) -> str:
        return hashlib.sha256(json.dumps(sorted(self.keys)).encode()).hexdigest()[:16]


def _used_pct(used: dict[str, Any], other: dict[str, Any], *, other_is_total: bool) -> float | None:
    used_bytes, other_bytes = used.get("bytes"), other.get("bytes")
    if used_bytes is None or other_bytes is None:
        return None
    total = other_bytes if other_is_total else used_bytes + other_bytes
    # Compare before rounding so e.g. 94.99% does not cross a 95% threshold.
    if used_bytes < 0 or other_bytes < 0 or total <= 0 or used_bytes > total:
        return None
    return 100 * used_bytes / total


def _installed(disks: list[dict[str, Any] | None] | None) -> list[dict[str, Any]]:
    return [d for d in disks or [] if d and d.get("health") != "empty"]


def _check_disks(out: _Findings, array: dict[str, Any]) -> None:
    for group in ("parities", "data_disks", "caches"):
        for disk in _installed(array.get(group)):
            color = (disk.get("color") or "").lower()
            health = disk.get("health")
            if color.startswith("red"):
                observed = "red"
            elif color.startswith("yellow"):
                observed = "yellow"
            elif health in ("healthy", None):
                continue
            else:
                observed = health
            critical = observed == "red" or health in ("failed", "missing")
            out.add(
                "disk_unhealthy",
                disk.get("name"),
                "critical" if critical else "warning",
                observed,
                "healthy",
            )


def _check_capacity(
    out: _Findings, array: dict[str, Any], warning_pct: int, critical_pct: int
) -> CheckStatus:
    data_disks, caches = _installed(array.get("data_disks")), _installed(array.get("caches"))
    pools = {d.get("name") for d in caches}
    usage: list[tuple[str | None, float | None]] = []
    # A server with pools only has no array capacity to measure.
    capacity = array.get("capacity") or {}
    if data_disks or (capacity.get("total") or {}).get("bytes"):
        total_pct = _used_pct(
            capacity.get("used") or {}, capacity.get("total") or {}, other_is_total=True
        )
        usage.append(("array", total_pct))
    for disk in data_disks + caches:
        name = disk.get("name")
        pct = _used_pct(disk.get("fs_used") or {}, disk.get("fs_free") or {}, other_is_total=False)
        member = _POOL_MEMBER.fullmatch(name or "")
        if pct is None and member and member[1] in pools:
            continue
        usage.append((name, pct))

    complete = True
    for name, pct in usage:
        if pct is None:
            complete = False
            out.add("capacity_unknown", name, "unknown")
        elif pct >= critical_pct:
            out.add("capacity_high", name, "critical", round(pct, 2), critical_pct, "percent")
        elif pct >= warning_pct:
            out.add("capacity_high", name, "warning", round(pct, 2), warning_pct, "percent")
    return "ok" if complete else "partial"


def _check_ups(out: _Findings, devices: list[dict[str, Any]]) -> None:
    for ups in devices:
        name, key = ups.get("name"), ups.get("id")
        raw = ups.get("status")
        status = (raw or "").upper().split()
        if "LOWBATT" in status or status == ["LOW", "BATTERY"]:
            out.add("ups_low_battery", name, "critical", raw, key=key)
        if "ONBATT" not in status and status != ["ON", "BATTERY"]:
            continue
        out.add("ups_on_battery", name, "warning", raw, key=key)
        battery = ups.get("battery") or {}
        charge, runtime = battery.get("chargeLevel"), battery.get("estimatedRuntime")
        if charge is not None and charge < UPS_MIN_CHARGE_PCT:
            out.add(
                "ups_charge_low", name, "critical", charge, UPS_MIN_CHARGE_PCT, "percent", key=key
            )
        if runtime is not None and runtime < UPS_MIN_RUNTIME_S:
            out.add(
                "ups_runtime_low", name, "critical", runtime, UPS_MIN_RUNTIME_S, "seconds", key=key
            )


def _check_temperature(out: _Findings, sensors: list[dict[str, Any]]) -> None:
    for sensor in sensors:
        level = sensor.get("level")
        if sensor.get("ignored") or level not in ("warning", "critical"):
            continue
        current = sensor.get("current") or {}
        # NVMe drives routinely reach their default 60 C critical under load.
        soft = sensor.get("nvme") and round(sensor.get("celsius") or 0, 6) < _NVME_CRITICAL_C
        out.add(
            "temperature_high",
            sensor.get("name"),
            "critical" if level == "critical" and not soft else "warning",
            current.get("value"),
            sensor.get(level),
            current.get("unit"),
        )


def _check_notifications(
    out: _Findings, unread: dict[str, Any], alerts: list[dict[str, Any]]
) -> int:
    """Report unread warnings/alerts; return how many were left out of the list."""
    listed = set()
    for index, item in enumerate(alerts):
        importance = "alert" if item.get("importance") == "ALERT" else "warning"
        listed.add(importance)
        title = item.get("title")
        out.add(
            f"unread_{importance}",
            item.get("id") or title,
            "warning",
            title,
            key=item.get("id") or f"{title}|{item.get('timestamp')}",
            listed=index < MAX_ALERT_FINDINGS,
        )
    # The list may be unavailable while the counters still show something unread.
    for importance in ("alert", "warning"):
        if unread.get(importance) and importance not in listed:
            out.add(f"unread_{importance}", "notifications", "warning", unread[importance], 0)
    return max(0, len(alerts) - MAX_ALERT_FINDINGS)


def _check_required(
    out: _Findings, kind: str, required: list[str], inventory: Inventory
) -> CheckStatus:
    for name in required:
        if name in inventory.states:
            state = inventory.states[name]
            if state is None:
                out.add(f"{kind}_state_unknown", name, "unknown", None, "RUNNING")
            elif state != "RUNNING":
                out.add(f"{kind}_not_running", name, "critical", state, "RUNNING")
        elif inventory.ok:
            out.add(f"{kind}_missing", name, "critical", None, "RUNNING")
    return "ok" if inventory.ok else "failed"


def build_watch_status(
    inputs: HealthInputs,
    *,
    required_containers: list[str],
    containers: Inventory | None,
    required_vms: list[str],
    vms: Inventory | None,
    expect_array_started: bool,
    warning_pct: int,
    critical_pct: int,
) -> WatchStatus:
    """Judge the fetched inputs. An inventory of ``None`` was not requested
    and gets no entry in ``checks``."""
    out = _Findings()
    array = inputs.array
    state = array.get("state")
    unread = inputs.overview.get("unread")
    checks: dict[str, Any] = dict(inputs.checks)
    # Stricter than the health summary: an answer without the field is not evidence.
    if state is None or (state == "STARTED" and not inputs.members_complete):
        checks["array"] = "failed"
    if not isinstance(unread, dict):
        checks["notifications"] = "failed"
    checks["alerts"] = "ok" if inputs.alerts_ok and inputs.alerts is not None else "failed"

    if expect_array_started and state not in (None, "STARTED"):
        out.add("array_not_started", "array", "critical", state, "STARTED")
    _check_disks(out, array)
    if state is None:
        checks["capacity"] = "failed"
    elif state != "STARTED":
        checks["capacity"] = "skipped"  # file systems are not mounted
    else:
        capacity = _check_capacity(out, array, warning_pct, critical_pct)
        # A failed array query may have dropped disks from the answer.
        checks["capacity"] = capacity if checks["array"] == "ok" else "partial"
    parity_errors = (array.get("parity_check") or {}).get("errors") or 0
    if parity_errors > 0:
        out.add("parity_errors", "parity", "warning", parity_errors, 0)
    _check_ups(out, inputs.ups)
    _check_temperature(out, inputs.sensors)
    alerts_omitted = _check_notifications(out, unread or {}, inputs.alerts or [])
    if containers is not None:
        checks["containers"] = _check_required(out, "container", required_containers, containers)
    if vms is not None:
        checks["vms"] = _check_required(out, "vm", required_vms, vms)
    for name, status in checks.items():
        if status == "failed":
            out.add("check_failed", name, "unknown")

    findings = sorted(out.items, key=lambda f: _SEVERITIES.index(f["severity"]))
    return {
        "overall": _OVERALL[findings[0]["severity"]] if findings else "ok",
        "checks": checks,
        "findings": findings,
        "change_key": out.change_key(),
        "array_state": state,
        "capacity": array.get("capacity"),
        "alerts_omitted": alerts_omitted,
    }
