"""Configuration gates shared by discovery, OAuth and execution."""

import pytest
from mcp.client import Client
from pydantic import ValidationError

from tests.conftest import make_settings, offline_api
from unraid_mcp.errors import UnraidConfigError
from unraid_mcp.oauth import READ_SCOPE, WRITE_SCOPE
from unraid_mcp.server import build_server
from unraid_mcp.tools import enabled_tool_scopes


def test_monitor_settings_from_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("UNRAID_MCP_HISTORY_PATH", str(tmp_path / "history.db"))
    monkeypatch.setenv("UNRAID_MCP_RECOVERY_DB", str(tmp_path / "cooldown.db"))
    monkeypatch.setenv("UNRAID_MCP_RECOVERY_CONTAINERS", " TV-1, app_2,TV-1, db.prod ")
    cfg = make_settings()
    assert cfg.history_path == tmp_path / "history.db"
    assert cfg.recovery_db == tmp_path / "cooldown.db"
    assert cfg.recovery_containers == ("TV-1", "app_2", "db.prod")
    assert cfg.recovery_cooldown_seconds == 1800
    assert "recover_container" not in enabled_tool_scopes(cfg)


def test_compose_blanks_disable_storage():
    settings = make_settings(history_path="", recovery_db="", recovery_containers="")
    assert settings.history_path is settings.recovery_db is None
    assert settings.recovery_containers == ()


@pytest.mark.parametrize(
    "bad",
    [
        {"history_path": "local.db"},
        {"history_path": "/srv/../history.db"},
        {"recovery_db": "/"},
        {"history_path": "/same", "recovery_db": "/same"},
        {"recovery_containers": "plex,*"},
        {"recovery_containers": "app,,"},
        {"recovery_containers": "./app"},
        {"recovery_cooldown_seconds": 0},
        {"recovery_cooldown_seconds": -1},
    ],
)
def test_reject_bad_policy(bad):
    with pytest.raises(ValidationError):
        make_settings(**bad)


@pytest.mark.parametrize(
    "tools",
    [
        "",
        "recover_container,docker_container_power",
        "recover_container,run_graphql_query",
        "whoami",
    ],
)
def test_recovery_refuses_an_unsafe_or_missing_filter(tmp_path, tools):
    with pytest.raises(UnraidConfigError, match="recover_container"):
        build_server(
            make_settings(
                tools=tools,
                allow_mutations=True,
                allow_raw_query=True,
                recovery_containers="web",
                recovery_db=tmp_path / "actions.db",
            )
        )


async def test_recovery_and_history_have_independent_gates_and_scopes(tmp_path):
    names = "get_watch_status,get_storage_history,recover_container"
    read = {"get_watch_status": (READ_SCOPE,)}
    assert enabled_tool_scopes(make_settings(tools=names, allow_mutations=True)) == read
    recovery = {"recovery_containers": "web", "recovery_db": tmp_path / "actions.db"}
    assert enabled_tool_scopes(make_settings(tools=names, **recovery)) == read
    cfg = make_settings(
        tools=names, allow_mutations=True, history_path=tmp_path / "samples.db", **recovery
    )
    scopes = enabled_tool_scopes(cfg)
    assert scopes == {
        **read,
        "get_storage_history": (READ_SCOPE,),
        "recover_container": (READ_SCOPE, WRITE_SCOPE),
    }
    with offline_api():
        async with Client(build_server(cfg)) as session:
            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert tools.keys() == scopes.keys()
            assert tools["get_storage_history"].annotations.read_only_hint
            assert not tools["recover_container"].annotations.read_only_hint
            assert (await session.call_tool("recover_container", {"name": "web"})).is_error
    assert not list(tmp_path.iterdir())


async def test_scheduled_recovery_and_history_over_mcp(tmp_path, monkeypatch):
    import json
    from unittest.mock import AsyncMock

    import httpx
    import respx
    from deploy.recovery.recover import attempt

    from tests.conftest import URL
    from tests.test_watch import Box
    from unraid_mcp import queries
    from unraid_mcp.tools import recovery

    monkeypatch.setattr(recovery, "VERIFY_DELAY_S", 0)
    box = Box()
    box.replies.update(
        {
            queries.ARRAY_STATUS: {"array": box.array},
            queries.API_PROBE: {"info": {}},
            queries.ME: {"me": {}},
        }
    )
    row = box.containers[0]
    row.update(id="de" * 32, state="EXITED", status="Exited (1) 5 minutes ago")
    starts = []

    def respond(request):
        body = json.loads(request.content)
        if body["query"] == queries.START_CONTAINER:
            starts.append(body["variables"])
            row.update(state="RUNNING", status="Up")
            return httpx.Response(200, json={"data": {"docker": {"start": row}}})
        return box._respond(request)

    cfg = make_settings(
        tools="get_watch_status,get_storage_history,recover_container",
        allow_mutations=True,
        history_path=tmp_path / "capacity.db",
        recovery_db=tmp_path / "attempts.db",
        recovery_containers="plex",
    )
    with respx.mock:
        respx.post(URL).mock(side_effect=respond)
        async with Client(build_server(cfg)) as session:
            result = await attempt(session, "plex", confirm=True, sleep=AsyncMock())
            assert "verified" in result
            assert starts == [{"id": row["id"]}]
            saved = await session.call_tool("get_storage_history", {})
            assert saved.structured_content["sample_count"] == 1
            row.update(state="EXITED", status="Exited (1) 1 minute ago")
            blocked = await session.call_tool(
                "recover_container", {"name": "plex", "confirm": True}
            )
            assert blocked.is_error and "already attempted" in blocked.content[0].text
            assert len(starts) == 1


@pytest.mark.parametrize("kind", ["directory_alias", "hardlink"])
def test_policy_rejects_aliased_databases(tmp_path, kind):
    store = tmp_path / "state.db"
    if kind == "directory_alias":
        alias = tmp_path / "alias"
        alias.symlink_to(tmp_path, target_is_directory=True)
        other = alias / store.name
    else:
        store.touch()
        other = tmp_path / "second.db"
        other.hardlink_to(store)
    with pytest.raises(ValidationError, match="must differ"):
        make_settings(history_path=store, recovery_db=other)


@pytest.mark.parametrize("mode", ["watch", "recovery"])
async def test_monitoring_clients_leave_read_deadline_to_outer_timeout(mode, monkeypatch):
    from types import SimpleNamespace

    from deploy.hermes import collect
    from deploy.recovery import recover

    class Inspected(Exception):
        pass

    def inspect_client(url, *, http_client):
        assert http_client.timeout.read is None
        raise Inspected

    module = collect if mode == "watch" else recover
    monkeypatch.setattr(module, "streamable_http_client", inspect_client)
    monkeypatch.setenv("NAS_MCP_TOKEN", "example-only")
    monkeypatch.setenv("NAS_RECOVERY_TOKEN", "example-only")
    monkeypatch.delenv("NAS_WATCH_OPTIONS", raising=False)
    with pytest.raises(Inspected):
        if mode == "watch":
            await collect.snapshot()
        else:
            await recover.run(SimpleNamespace(name="web", confirm=False))
