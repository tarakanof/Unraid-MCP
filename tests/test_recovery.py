"""recover_container: every refusal sends no start, and an attempt sends exactly one."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from unraid_mcp.recovery import claim_attempt
from unraid_mcp.tools import recovery
from unraid_mcp.tools._base import guarded
from unraid_mcp.tools._sdk import ToolCollector

CID = "ab" * 32
OTHER_CID = "cd" * 32
DENIED = [{"message": "Forbidden resource", "extensions": {"code": "FORBIDDEN"}}]


def _disk(status="DISK_OK", name="disk1"):
    return {"name": name, "status": status}


def _array(state="STARTED", **members):
    return {
        "data": {
            "array": {"state": state, "disks": [_disk()], "caches": [], "parities": [], **members}
        }
    }


def _row(state="EXITED", status="Exited (1) 2 minutes ago", name="/web", cid=CID):
    return {"id": cid, "names": [name], "image": "web", "state": state, "status": status}


def _containers(*rows):
    return {"data": {"docker": {"containers": list(rows)}}}


RUNNING = _containers(_row("RUNNING", "Up 3 seconds"))
STARTED = {"data": {"docker": {"start": _row("RUNNING", "Up 1 second")}}}


class FakeUnraid:
    """Answers by operation. A list of container replies is consumed in order and
    its last entry repeats; an exception is raised instead of answered."""

    def __init__(self, *, array=None, containers=None, start=None):
        self.array = array or _array()
        self.containers = containers or [_containers(_row()), RUNNING]
        self.start = start or STARTED
        self.starts: list[dict] = []

    def __call__(self, request):
        body = json.loads(request.content)
        if "StartContainer" in body["query"]:
            self.starts.append(body["variables"])
            reply = self.start
        elif "GetArrayStatus" in body["query"]:
            reply = self.array
        else:
            assert "ListDockerContainers" in body["query"]
            reply = self.containers.pop(0) if len(self.containers) > 1 else self.containers[0]
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(recovery, "VERIFY_DELAY_S", 0)


@pytest.fixture
def settings(settings_factory, tmp_path):
    return settings_factory(recovery_containers=("web",), recovery_db=tmp_path / "recovery.db")


@pytest.fixture
def recover(mocked_client, settings):
    async def _recover(fake, name="web", confirm=True, settings=settings):
        async with mocked_client([]) as (client, route):
            route.mock(side_effect=fake)
            return await recovery.do_recover_container(client, name, confirm, settings=settings)

    return _recover


# ── Refusals before any I/O ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "confirm", "message"),
    [
        ("web", False, "without explicit confirmation"),
        ("db", True, "not in UNRAID_MCP_RECOVERY_CONTAINERS"),
        ("Web", True, "not in UNRAID_MCP_RECOVERY_CONTAINERS"),
        ("/web", True, "not in UNRAID_MCP_RECOVERY_CONTAINERS"),
        ("we", True, "not in UNRAID_MCP_RECOVERY_CONTAINERS"),
        (CID, True, "not in UNRAID_MCP_RECOVERY_CONTAINERS"),
    ],
)
async def test_blocked_calls_do_no_io(mocked_client, settings, name, confirm, message):
    async with mocked_client(httpx.Response(500)) as (client, route):
        with pytest.raises(ToolError, match=message):
            await recovery.do_recover_container(client, name, confirm, settings=settings)
        assert route.call_count == 0
    assert not settings.recovery_db.exists()


async def test_missing_database_setting_sends_nothing(mocked_client, settings_factory):
    settings = settings_factory(recovery_containers=("web",))
    async with mocked_client(httpx.Response(500)) as (client, route):
        with pytest.raises(ToolError, match="UNRAID_MCP_RECOVERY_DB"):
            await recovery.do_recover_container(client, "web", True, settings=settings)
        assert route.call_count == 0


# ── Success ─────────────────────────────────────────────────────────────────


async def test_starts_the_fresh_id_once_and_verifies(recover):
    fake = FakeUnraid(containers=[_containers(_row(), _row(name="/web2", cid=OTHER_CID)), RUNNING])
    assert await recover(fake) == {
        "name": "web",
        "id": CID[:12],
        "state": "RUNNING",
        "status": "Up 3 seconds",
        "verified": True,
        "start_acknowledged": True,
        "cooldown_seconds": 1800,
    }
    assert fake.starts == [{"id": CID}]


async def test_empty_slots_and_healthy_members_are_safe(recover):
    fake = FakeUnraid(array=_array(parities=[_disk("DISK_NP", "parity")], caches=[_disk()]))
    assert (await recover(fake))["verified"] is True


async def test_older_api_falls_back_to_the_legacy_array_query(mocked_client, settings):
    fake = FakeUnraid()
    unsupported = {
        "errors": [{"message": 'Cannot query field "bootDevices" on type "UnraidArray".'}]
    }

    def older(request):
        if "GetArrayStatus {" in json.loads(request.content)["query"]:
            return httpx.Response(400, json=unsupported)
        return fake(request)

    async with mocked_client([]) as (client, route):
        route.mock(side_effect=older)
        out = await recovery.do_recover_container(client, "web", True, settings=settings)
    assert out["verified"] is True


# ── Preconditions ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("fake", "message"),
    [
        (FakeUnraid(array=_array("STOPPED")), "STOPPED, not STARTED"),
        (FakeUnraid(array={"data": {"array": {"state": None}}}), "unknown state"),
        (FakeUnraid(array=_array(disks=[_disk("DISK_DSBL")])), r"disk1 \(DISK_DSBL\)"),
        (FakeUnraid(array=_array(parities=[_disk("DISK_INVALID", "parity")])), "parity"),
        (FakeUnraid(array=_array(caches=[_disk("DISK_NP_MISSING", "cache")])), "cache"),
        (FakeUnraid(array=_array(disks=[_disk(None)])), "no status"),
        (FakeUnraid(array=_array(disks=[None])), "unreadable member"),
        (FakeUnraid(array=_array(parities=None)), "member list unavailable"),
        (FakeUnraid(array=_array(disks=[{**_disk(), "color": "RED_ON"}])), "disk1"),
        (FakeUnraid(array=_array(caches=[{**_disk(), "color": "YELLOW_OFF"}])), "disk1"),
        (FakeUnraid(containers=[_containers(_row(cid=CID[:12]))]), "invalid full"),
        (FakeUnraid(containers=[_containers({**_row(), "names": ["/other", "/web"]})]), "alias"),
        (FakeUnraid(containers=[RUNNING]), "is not stopped"),
        (FakeUnraid(containers=[_containers(_row("PAUSED", "Up 1 hour (Paused)"))]), "not stopped"),
        # Upstream reports states it doesn't know as EXITED.
        (FakeUnraid(containers=[_containers(_row(status="Created"))]), "not stopped"),
        (FakeUnraid(containers=[_containers(_row(status="Restarting (1) now"))]), "not stopped"),
        (FakeUnraid(containers=[_containers(_row(status=None))]), "not stopped"),
        (FakeUnraid(containers=[_containers()]), "found 0"),
        (FakeUnraid(containers=[_containers(_row(), _row(cid=OTHER_CID))]), "found 2"),
        (FakeUnraid(containers=[_containers(_row(cid=None))]), "no id"),
        (FakeUnraid(containers=[{"data": {"docker": {}}}]), "no container list"),
    ],
)
async def test_unsafe_state_starts_nothing_and_keeps_the_attempt(recover, settings, fake, message):
    with pytest.raises(ToolError, match=message):
        await recover(fake)
    assert fake.starts == []
    assert not settings.recovery_db.exists()


@pytest.mark.parametrize("field", ["array", "containers"])
async def test_partial_read_errors_refuse(recover, field):
    good = {"array": _array(), "containers": _containers(_row())}[field]
    partial = {**good, "errors": [{"message": "resolver failed"}]}
    fake = FakeUnraid(**{field: [partial] if field == "containers" else partial})
    with pytest.raises(Exception, match="resolver failed"):
        await recover(fake)
    assert fake.starts == []


# ── Attempt limit ───────────────────────────────────────────────────────────


async def test_cooldown_blocks_a_second_start(recover):
    await recover(FakeUnraid())
    again = FakeUnraid()
    with pytest.raises(ToolError, match=r"next attempt is allowed in 1[78]\d\d s"):
        await recover(again)
    assert again.starts == []


async def test_concurrent_calls_send_one_start(mocked_client, settings):
    fake = FakeUnraid(containers=[_containers(_row()), _containers(_row()), RUNNING])
    async with mocked_client([]) as (client, route):
        route.mock(side_effect=fake)
        results = await asyncio.gather(
            *(
                recovery.do_recover_container(client, "web", True, settings=settings)
                for _ in range(2)
            ),
            return_exceptions=True,
        )
    assert len(fake.starts) == 1
    assert sum(isinstance(r, ToolError) for r in results) == 1


async def test_unusable_database_starts_nothing(recover, settings_factory, tmp_path):
    fake = FakeUnraid()
    settings = settings_factory(
        recovery_containers=("web",), recovery_db=tmp_path / "missing" / "recovery.db"
    )
    with pytest.raises(ToolError, match="recovery database could not be used") as err:
        await recover(fake, settings=settings)
    assert str(tmp_path) not in str(err.value)
    assert fake.starts == []


# ── One write, then a read-back ─────────────────────────────────────────────


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("lost reply"),
        httpx.Response(502),
        {"errors": [{"message": "finalize failed"}]},
    ],
    ids=["timeout", "502", "graphql"],
)
async def test_failed_reply_is_settled_by_the_read_back(recover, failure):
    fake = FakeUnraid(start=failure)
    out = await recover(fake)
    assert (out["verified"], out["start_acknowledged"]) == (True, False)
    assert len(fake.starts) == 1


@pytest.mark.parametrize(
    ("after", "message"),
    [
        (_containers(_row()), "it is not running"),
        (_containers(_row("RUNNING", "Up", cid=OTHER_CID)), "replaced meanwhile"),
        (_containers(), "could not be read"),
        (httpx.Response(502), "could not be read"),
    ],
)
async def test_unverified_start_is_an_error_and_is_not_retried(recover, after, message):
    fake = FakeUnraid(containers=[_containers(_row()), after])
    with pytest.raises(ToolError, match=message) as err:
        await recover(fake)
    assert "requested once" in str(err.value)
    assert len(fake.starts) == 1
    with pytest.raises(ToolError, match="already attempted"):
        await recover(FakeUnraid())


async def test_missing_permission_is_reported_and_not_retried(mocked_client, settings):
    fake = FakeUnraid(start={"data": {"docker": None}, "errors": DENIED})
    async with mocked_client([]) as (client, route):
        route.mock(side_effect=fake)
        app = SimpleNamespace(client=client, key_roles=("VIEWER",))
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=app))
        with pytest.raises(ToolError, match="lacks permission.*VIEWER"):
            await guarded(ctx, recovery.do_recover_container, "web", True, settings=settings)
    assert len(fake.starts) == 1


# ── Store ───────────────────────────────────────────────────────────────────


def test_claims_are_per_target_and_expire(tmp_path):
    db = tmp_path / "recovery.db"

    def claim(server, container, now):
        return claim_attempt(db, server, container, cooldown_s=100, now=now)

    assert claim("tower", "web", 1000) is None
    assert claim("tower", "web", 1040) == 60
    assert claim("tower", "db", 1040) is None
    assert claim("other", "web", 1040) is None
    assert claim("tower", "web", 900) == 200  # clock set back: still cooling down
    assert claim("tower", "web", 1100) is None  # a refusal didn't extend the cooldown
    assert claim("tower", "web", 1101) == 99


def test_only_one_of_many_racing_connections_claims(tmp_path):
    db = tmp_path / "recovery.db"
    with ThreadPoolExecutor(8) as pool:
        results = list(
            pool.map(
                lambda _: claim_attempt(db, "tower", "web", cooldown_s=100, now=1000), range(24)
            )
        )
    assert results.count(None) == 1


def test_corrupt_store_raises(tmp_path):
    db = tmp_path / "recovery.db"
    db.write_bytes(b"not a database" * 100)
    with pytest.raises(sqlite3.Error):
        claim_attempt(db, "tower", "web", cooldown_s=100, now=1000)


# ── Registration ────────────────────────────────────────────────────────────


def test_registers_one_non_destructive_write(settings_factory):
    collector = ToolCollector()
    recovery.register_mutations(collector, settings_factory())
    (tool,) = collector.tools
    assert tool.name == "recover_container"
    assert tool.annotations.read_only_hint is False
    assert tool.annotations.destructive_hint is False
    assert not tool.annotations.idempotent_hint
    assert set(tool.parameters["properties"]) == {"name", "confirm"}
    assert tool.parameters["required"] == ["name"]


@pytest.mark.parametrize(("scheme", "port"), [("https", 443), ("http", 80)])
async def test_default_port_spelling_shares_cooldown(recover, settings, scheme, port):
    def endpoint(suffix):
        return settings.model_copy(update={"api_url": f"{scheme}://tower{suffix}/graphql"})

    await recover(FakeUnraid(), settings=endpoint(""))
    again = FakeUnraid()
    with pytest.raises(ToolError, match="already attempted"):
        await recover(again, settings=endpoint(f":{port}"))
    assert again.starts == []
