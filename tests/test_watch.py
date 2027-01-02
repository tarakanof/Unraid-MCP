"""``get_watch_status``: findings, coverage, change key and verdict."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import httpx
import pytest
import respx
from mcp.server.mcpserver.exceptions import ToolError

from tests.conftest import KEY, URL, make_settings
from unraid_mcp import queries
from unraid_mcp.client import UnraidClient
from unraid_mcp.errors import UnraidAuthError, UnraidConnectionError
from unraid_mcp.tools import watch
from unraid_mcp.tools._base import READ_ONLY
from unraid_mcp.tools._sdk import ToolCollector
from unraid_mcp.tools.misc import fetch_health

HEALTH_QUERIES = 5


def _disk(name: str, used: Any = 50, free: Any = 50, **extra: Any) -> dict[str, Any]:
    return {"name": name, "status": "DISK_OK", "fsUsed": used, "fsFree": free, **extra}


def _sensor(value: float, status: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": "ipmi:cpu",
        "name": "CPU",
        "type": "CPU_PACKAGE",
        "current": {"value": value, "unit": "CELSIUS", "status": status},
        "warning": 70,
        "critical": 85,
        **extra,
    }


def _alert(alert_id: str, importance: str = "WARNING") -> dict[str, Any]:
    return {"id": alert_id, "title": f"title {alert_id}", "importance": importance}


class Box:
    """A healthy server; tests change the parts they are about.

    A value in ``replies`` that is a list is sent as GraphQL errors, an exception is
    raised, and a response is returned as it is.
    """

    def __init__(self) -> None:
        self.array: dict[str, Any] = {
            "state": "STARTED",
            "capacity": {"kilobytes": {"total": "200", "used": "100", "free": "100"}},
            "parities": [{"name": "parity", "status": "DISK_OK"}],
            "disks": [_disk("disk1"), _disk("disk2")],
            "caches": [_disk("cache")],
            "parityCheckStatus": {"errors": 0},
        }
        self.ups: list[dict[str, Any]] = [
            {
                "id": "ups1",
                "name": "ups",
                "status": "ONLINE",
                "battery": {"chargeLevel": 100, "estimatedRuntime": 3600},
            }
        ]
        self.unread: dict[str, Any] = {"alert": 0, "warning": 0}
        self.alerts: list[dict[str, Any]] = []
        self.sensors = [_sensor(50, "NORMAL")]
        self.containers: list[dict[str, Any]] = [{"names": ["/plex"], "state": "RUNNING"}]
        self.vms: list[dict[str, Any]] = [{"id": "v1", "name": "win11", "state": "RUNNING"}]
        self.replies: dict[str, Any] = {}
        self.sent: list[str] = []

    def _data(self, query: str) -> dict[str, Any]:
        return {
            queries.ARRAY_STATUS_LEGACY: {"array": self.array},
            queries.UPS_DEVICES_LEGACY: {"upsDevices": self.ups},
            queries.UPS_CONFIGURATION: {"upsConfiguration": {"service": "disable"}},
            queries.NOTIFICATIONS_OVERVIEW: {
                "notifications": {"overview": {"unread": self.unread}}
            },
            queries.WARNINGS_AND_ALERTS: {"notifications": {"warningsAndAlerts": self.alerts}},
            queries.HEALTH_TEMPERATURE: {"metrics": {"temperature": {"sensors": self.sensors}}},
            queries.LIST_CONTAINERS_CONCISE_BASIC: {"docker": {"containers": self.containers}},
            queries.LIST_VMS: {"vms": {"domains": self.vms}},
            queries.LIST_VMS_LEGACY: {"vms": {"domain": self.vms}},
        }[query]

    def _respond(self, request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        self.sent.append(query)
        reply = self.replies.get(query)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx.Response):
            return reply
        if isinstance(reply, list):
            return httpx.Response(200, json={"data": None, "errors": reply})
        return httpx.Response(200, json={"data": reply or self._data(query)})

    async def _run(self, fetch: Any, **kwargs: Any) -> Any:
        with respx.mock:
            respx.post(URL).mock(side_effect=self._respond)
            async with httpx.AsyncClient() as http:
                return await fetch(UnraidClient(URL, KEY, http, host_label="tower.local"), **kwargs)

    async def watch(self, **kwargs: Any) -> Any:
        return await self._run(watch.fetch_watch, **kwargs)

    async def health(self) -> Any:
        return await self._run(fetch_health)


@pytest.fixture
def box() -> Box:
    return Box()


def _brief(out: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(f["code"], f["entity"], f["severity"]) for f in out["findings"]]


def _only(out: dict[str, Any]) -> dict[str, Any]:
    assert len(out["findings"]) == 1, out["findings"]
    return out["findings"][0]


async def test_healthy_server_has_no_findings_and_no_extra_queries(box):
    out = await box.watch()
    assert out["overall"] == "ok"
    assert out["findings"] == []
    assert out["checks"] == dict.fromkeys(
        ("array", "ups", "notifications", "temperature", "alerts", "capacity"), "ok"
    )
    assert out["capacity"] == (await box.health())["capacity"]
    assert out["capacity"]["used"]["bytes"] == 100 * 1024
    assert len(box.sent) == 2 * HEALTH_QUERIES
    assert queries.LIST_DISKS not in box.sent


@pytest.mark.parametrize(
    "used,expected",
    [(899, None), (900, ("warning", 90)), (949, ("warning", 90)), (950, ("critical", 95))],
)
@pytest.mark.parametrize("entity", ["array", "disk1", "cache"])
async def test_capacity_bands(box, entity, used, expected):
    if entity == "array":
        box.array["capacity"]["kilobytes"] = {"total": 1000, "used": used, "free": 1000 - used}
    else:
        group = "disks" if entity == "disk1" else "caches"
        box.array[group][0] = _disk(entity, used, 1000 - used)
    out = await box.watch()
    if expected is None:
        assert out["findings"] == []
        return
    severity, threshold = expected
    assert _only(out) == {
        "code": "capacity_high",
        "entity": entity,
        "severity": severity,
        "observed": used / 10,
        "threshold": threshold,
        "unit": "percent",
    }
    assert out["overall"] == ("attention" if severity == "warning" else "critical")


async def test_custom_capacity_thresholds(box):
    out = await box.watch(warning_pct=40, critical_pct=50)
    assert _brief(out) == [
        ("capacity_high", entity, "critical") for entity in ("array", "disk1", "disk2", "cache")
    ]


async def test_unmeasured_disk_is_unknown_but_pool_members_are_not(box):
    box.array["disks"][1] = _disk("disk2", None, None)
    box.array["caches"] += [_disk("cache2", None, None), _disk("fast", 0, 0)]
    out = await box.watch()
    assert _brief(out) == [
        ("capacity_unknown", "disk2", "unknown"),
        ("capacity_unknown", "fast", "unknown"),
    ]
    assert out["checks"]["capacity"] == "partial"
    assert out["overall"] == "degraded"


async def test_pool_only_server_needs_no_array_capacity(box):
    box.array["disks"] = [{"name": "disk1", "status": "DISK_NP"}]
    box.array["capacity"] = {"kilobytes": {"total": "0", "used": "0", "free": "0"}}
    out = await box.watch()
    assert out["overall"] == "ok"
    assert out["checks"]["capacity"] == "ok"


async def test_stopped_array(box):
    box.array["state"] = "STOPPED"
    box.array["disks"][0] = _disk("disk1", 99, 1)
    out = await box.watch()
    finding = _only(out)
    assert (finding["code"], finding["severity"]) == ("array_not_started", "critical")
    assert (finding["observed"], finding["threshold"]) == ("STOPPED", "STARTED")
    assert out["checks"]["capacity"] == "skipped"

    planned = await box.watch(expect_array_started=False)
    assert planned["findings"] == []
    assert planned["checks"]["capacity"] == "skipped"
    assert planned["array_state"] == "STOPPED"


@pytest.mark.parametrize(
    "disk,severity,observed",
    [
        ({"status": "DISK_DSBL"}, "critical", "failed"),
        ({"status": "DISK_NP_MISSING"}, "critical", "missing"),
        ({"status": "DISK_NEW"}, "warning", "new"),
        ({"color": "red-on"}, "critical", "red"),
        ({"color": "yellow-on"}, "warning", "yellow"),
    ],
)
async def test_disk_findings(box, disk, severity, observed):
    box.array["parities"][0].update(disk)
    finding = _only(await box.watch())
    assert (finding["code"], finding["entity"]) == ("disk_unhealthy", "parity")
    assert (finding["severity"], finding["observed"]) == (severity, observed)


async def test_ups_findings(box):
    box.ups[0].update(status="ONBATT LOWBATT", battery={"chargeLevel": 10, "estimatedRuntime": 120})
    out = await box.watch()
    evidence = {f["code"]: (f["observed"], f["threshold"], f["unit"]) for f in out["findings"]}
    assert evidence == {
        "ups_low_battery": ("ONBATT LOWBATT", None, None),
        "ups_charge_low": (10, 20, "percent"),
        "ups_runtime_low": (120, 300, "seconds"),
        "ups_on_battery": ("ONBATT LOWBATT", None, None),
    }
    assert out["findings"][-1]["severity"] == "warning"


async def test_no_ups_is_not_a_finding(box):
    box.ups = []
    out = await box.watch()
    assert out["overall"] == "ok"
    assert out["checks"]["ups"] == "not_configured"


async def test_temperature_findings(box):
    box.sensors = [
        _sensor(90, "CRITICAL"),
        _sensor(62, "CRITICAL", id="disk:n1", name="nvme0", type="NVME", critical=60),
        _sensor(99, "CRITICAL", id="ipmi:x", name="ignored"),
    ]
    out = await box.watch(ignore_sensors=("ignored",))
    assert _brief(out) == [
        ("temperature_high", "CPU", "critical"),
        ("temperature_high", "nvme0", "warning"),
    ]
    first = out["findings"][0]
    assert (first["observed"], first["threshold"], first["unit"]) == (90, 85, "CELSIUS")


async def test_second_sensor_with_the_same_name_changes_the_key(box):
    box.sensors = [_sensor(75, "WARNING", id="a")]
    one = await box.watch()
    box.sensors.append(_sensor(75, "WARNING", id="b"))
    assert (await box.watch())["change_key"] != one["change_key"]


async def test_alerts_by_id(box):
    box.unread = {"alert": 1, "warning": 1}
    box.alerts = [_alert("a"), _alert("b", "ALERT")]
    out = await box.watch()
    assert _brief(out) == [("unread_warning", "a", "warning"), ("unread_alert", "b", "warning")]
    assert out["findings"][0]["observed"] == "title a"
    assert out["overall"] == "attention"


async def test_alert_counts_stand_in_for_a_failed_list(box):
    box.unread = {"alert": 0, "warning": 3}
    box.replies[queries.WARNINGS_AND_ALERTS] = [{"message": "boom"}]
    out = await box.watch()
    assert _brief(out) == [
        ("unread_warning", "notifications", "warning"),
        ("check_failed", "alerts", "unknown"),
    ]
    assert out["findings"][0]["observed"] == 3


async def test_omitted_alerts_still_change_the_key(box):
    box.alerts = [_alert(f"n{i}") for i in range(25)]
    first = await box.watch()
    assert len(first["findings"]) == 20
    assert first["alerts_omitted"] == 5
    box.alerts[-1] = _alert("other")
    second = await box.watch()
    assert second["findings"] == first["findings"]
    assert second["change_key"] != first["change_key"]


async def test_change_key_ignores_routine_numbers(box):
    box.array["disks"][0] = _disk("disk1", 910, 90)
    box.array["parityCheckStatus"] = {"errors": 1}
    box.sensors = [_sensor(75, "WARNING")]
    box.ups[0]["status"] = "ONBATT"
    first = await box.watch()
    box.array["disks"][0] = _disk("disk1", 930, 70)
    box.array["disks"].reverse()
    box.array["parityCheckStatus"] = {"errors": 7}
    box.sensors = [_sensor(78, "WARNING")]
    box.ups[0]["battery"]["chargeLevel"] = 60
    second = await box.watch()
    assert first["findings"] != second["findings"]
    assert first["change_key"] == second["change_key"]


async def test_change_key_tracks_problems(box):
    healthy = await box.watch()
    keys = [healthy["change_key"]]
    for used in (90, 96):  # warning band, then critical
        box.array["disks"][0] = _disk("disk1", used, 100 - used)
        keys.append((await box.watch())["change_key"])
    box.array["disks"][0] = _disk("disk1")
    for alert_id in ("a", "b"):  # one warning replaced by another, count unchanged
        box.unread["warning"] = 1
        box.alerts = [_alert(alert_id)]
        keys.append((await box.watch())["change_key"])
    assert len(set(keys)) == len(keys)
    box.unread["warning"], box.alerts = 0, []
    assert (await box.watch())["change_key"] == healthy["change_key"]


@pytest.mark.parametrize("kind", ["container", "vm"])
async def test_required_services(box, kind):
    param = f"required_{kind}s"
    rows = box.containers if kind == "container" else box.vms
    name = "plex" if kind == "container" else "win11"
    out = await box.watch(**{param: [name, name]})
    assert out["overall"] == "ok"
    assert out["checks"][f"{kind}s"] == "ok"
    assert len(box.sent) == HEALTH_QUERIES + 1

    rows[0]["state"] = "PAUSED"
    finding = _only(await box.watch(**{param: [name]}))
    assert (finding["code"], finding["severity"]) == (f"{kind}_not_running", "critical")
    assert (finding["observed"], finding["threshold"]) == ("PAUSED", "RUNNING")

    rows[0]["state"] = None
    assert _brief(await box.watch(**{param: [name]})) == [
        (f"{kind}_state_unknown", name, "unknown")
    ]

    # Exact and case-sensitive.
    for other in (name.upper(), name[:-1], f" {name}"):
        assert _brief(await box.watch(**{param: [other]})) == [
            (f"{kind}_missing", other, "critical")
        ]


@pytest.mark.parametrize("kind", ["container", "vm"])
async def test_empty_inventory_is_missing_but_failed_query_is_unknown(box, kind):
    args = {f"required_{kind}s": ["app"]}
    box.containers, box.vms = [], []
    assert _brief(await box.watch(**args)) == [(f"{kind}_missing", "app", "critical")]

    query = queries.LIST_CONTAINERS_CONCISE_BASIC if kind == "container" else queries.LIST_VMS
    root = "docker" if kind == "container" else "vms"
    for reply in ([{"message": "boom"}], {root: None}, httpx.Response(403)):
        box.replies[query] = reply
        out = await box.watch(**args)
        assert _brief(out) == [("check_failed", f"{kind}s", "unknown")]
        assert out["checks"][f"{kind}s"] == "failed"
        assert out["overall"] == "degraded"


async def test_partial_inventory_reports_only_what_it_saw(box):
    box.replies[queries.LIST_CONTAINERS_CONCISE_BASIC] = httpx.Response(
        200,
        json={
            "data": {"docker": {"containers": [{"names": ["/plex"], "state": "EXITED"}, None]}},
            "errors": [{"message": "boom"}],
        },
    )
    out = await box.watch(required_containers=["plex", "db"])
    assert _brief(out) == [
        ("container_not_running", "plex", "critical"),
        ("check_failed", "containers", "unknown"),
    ]


async def test_legacy_vm_field(box):
    box.replies[queries.LIST_VMS] = [{"message": 'Cannot query field "domains" on type "Vms".'}]
    out = await box.watch(required_vms=["win11"])
    assert out["overall"] == "ok"
    assert queries.LIST_VMS_LEGACY in box.sent


@pytest.mark.parametrize("data", [{"array": None}, {"array": {"disks": []}}])
async def test_missing_array_data_is_not_ok(box, data):
    box.replies[queries.ARRAY_STATUS_LEGACY] = data
    out = await box.watch()
    assert _brief(out) == [
        ("check_failed", "array", "unknown"),
        ("check_failed", "capacity", "unknown"),
    ]
    assert out["overall"] == "degraded"


async def test_partial_array_data_keeps_capacity_partial(box):
    array = {**deepcopy(box.array), "disks": None}
    box.replies[queries.ARRAY_STATUS_LEGACY] = httpx.Response(
        200, json={"data": {"array": array}, "errors": [{"message": "boom"}]}
    )
    out = await box.watch()
    assert _brief(out) == [("check_failed", "array", "unknown")]
    assert out["checks"]["capacity"] == "partial"


@pytest.mark.parametrize(
    "query,check",
    [(queries.NOTIFICATIONS_OVERVIEW, "notifications"), (queries.WARNINGS_AND_ALERTS, "alerts")],
)
async def test_answer_without_the_field_fails_the_check(box, query, check):
    box.replies[query] = {"notifications": None}
    out = await box.watch()
    assert _brief(out) == [("check_failed", check, "unknown")]


@pytest.mark.parametrize(
    "failure,error",
    [
        (httpx.Response(401), UnraidAuthError),
        (httpx.ConnectError("refused"), UnraidConnectionError),
    ],
)
async def test_unreachable_server_raises(box, failure, error):
    box.replies[queries.ARRAY_STATUS_LEGACY] = failure
    with pytest.raises(error):
        await box.watch(required_containers=["plex"])


def _set(path: str, value: Any) -> Any:
    def change(box: Box) -> None:
        if path in ("ups", "sensors", "alerts", "unread"):
            setattr(box, path, value)
        else:
            box.array[path] = value

    return change


@pytest.mark.parametrize(
    "change",
    [
        lambda box: None,
        _set("parities", [{"name": "parity", "status": "DISK_DSBL"}]),
        _set("parities", [{"name": "parity", "status": None}]),
        _set("caches", [_disk("cache", color="yellow-blink")]),
        _set("caches", [_disk("cache", color="red-off")]),
        _set("parityCheckStatus", {"errors": 2}),
        _set("parityCheckStatus", None),
        _set("ups", [{"name": "u", "status": "ONBATT", "battery": None}]),
        _set("ups", [{"name": "u", "status": "On Battery", "battery": {"chargeLevel": 19}}]),
        _set("ups", [{"name": "u", "status": "ONBATT", "battery": {"estimatedRuntime": 299}}]),
        _set("ups", [{"name": "u", "status": "Low Battery"}]),
        _set("ups", []),
        _set("sensors", [_sensor(75, "WARNING")]),
        _set("sensors", [_sensor(90, "CRITICAL")]),
        _set("sensors", [_sensor(74, "CRITICAL", type="NVME")]),
        _set("sensors", [_sensor(75, "CRITICAL", type="NVME")]),
        _set("unread", {"alert": 1, "warning": 0}),
        _set("alerts", [_alert("a")]),
        lambda box: box.replies.update({queries.HEALTH_TEMPERATURE: [{"message": "boom"}]}),
        lambda box: box.replies.update({queries.UPS_DEVICES_LEGACY: httpx.Response(403)}),
    ],
)
async def test_verdict_matches_health_summary(box, change):
    """The two share inputs but not rules, so a changed health rule must fail here."""
    change(box)
    assert (await box.watch())["overall"] == (await box.health())["overall"]


@pytest.mark.parametrize(
    "args",
    [
        {"warning_pct": 0},
        {"critical_pct": 101},
        {"warning_pct": 96},
        {"required_containers": [""]},
        {"required_vms": ["  "]},
        {"required_vms": ["x" * 256]},
        {"required_containers": [str(i) for i in range(51)]},
    ],
)
async def test_invalid_arguments_make_no_request(box, args):
    with pytest.raises(ToolError):
        await box.watch(**args)
    assert box.sent == []


def test_registers_one_read_only_tool_with_optional_arguments():
    collector = ToolCollector()
    watch.register(collector, make_settings())
    (tool,) = collector.tools
    assert tool.name == "get_watch_status"
    assert tool.annotations == READ_ONLY
    assert not tool.parameters.get("required")
    assert tool.parameters["properties"]["warning_pct"]["maximum"] == 100


async def test_capacity_threshold_uses_exact_reading(box):
    box.array["capacity"]["kilobytes"] = {"total": 10000, "used": 9499, "free": 501}
    out = await box.watch()
    assert _only(out)["severity"] == "warning"
    assert _only(out)["observed"] == 94.99


async def test_unknown_inventory_rows_do_not_prove_absence(box):
    box.containers = [None]
    out = await box.watch(required_containers=["plex"])
    assert _brief(out) == [("check_failed", "containers", "unknown")]


async def test_duplicate_vm_names_do_not_prove_health(box):
    box.vms.append({"id": "other", "name": "win11", "state": "RUNNING"})
    out = await box.watch(required_vms=["win11"])
    assert _brief(out) == [("vm_state_unknown", "win11", "unknown")]


async def test_required_names_cannot_echo_secrets(box):
    with pytest.raises(ToolError, match="credentials") as error:
        await box.watch(required_vms=[KEY])
    assert KEY not in str(error.value)
    assert not box.sent


@pytest.mark.parametrize("group", ["disks", "parities", "caches"])
@pytest.mark.parametrize("missing", [None, [None]])
async def test_missing_array_members_degrade_watch(box, group, missing):
    box.array[group] = missing
    out = await box.watch()
    assert out["overall"] == "degraded"
    assert out["checks"]["array"] == "failed"
    assert out["checks"]["capacity"] == "partial"
    assert ("check_failed", "array", "unknown") in _brief(out)


@pytest.mark.parametrize("expected", [True, False])
async def test_stopped_array_does_not_clear_missing_disk_evidence(box, expected):
    box.array.update(state="STOPPED", parities=[{"name": "parity", "status": "DISK_DSBL"}])
    before = await box.watch(expect_array_started=expected)
    assert ("disk_unhealthy", "parity", "critical") in _brief(before)
    box.array["parities"] = None
    after = await box.watch(expect_array_started=expected)
    assert after["checks"]["array"] == "failed"
    assert after["checks"]["capacity"] == "skipped"
    assert ("check_failed", "array", "unknown") in _brief(after)
    assert after["overall"] == ("critical" if expected else "degraded")
