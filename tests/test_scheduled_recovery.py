"""Scheduled recovery stays separate from Hermes and rechecks before confirming."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from deploy.recovery.recover import attempt


def _reading(*findings, **checks):
    return SimpleNamespace(
        is_error=False,
        structured_content={
            "array_state": "STARTED",
            "overall": "critical" if findings else "ok",
            "checks": {"containers": "ok", **checks},
            "findings": list(findings),
        },
    )


EXIT = {"code": "container_not_running", "observed": "EXITED", "entity": "web"}
DOWN = _reading(EXIT)


async def test_recovery_rechecks_and_confirms_once():
    client = AsyncMock()
    verified = SimpleNamespace(is_error=False, structured_content={"verified": True, "name": "web"})
    client.call_tool.side_effect = [DOWN, DOWN, verified]
    wait = AsyncMock()
    assert "verified" in await attempt(client, "web", confirm=True, sleep=wait)
    wait.assert_awaited_once_with(60)
    assert client.call_tool.await_args_list == [
        call("get_watch_status", {"required_containers": ["web"]}),
        call("get_watch_status", {"required_containers": ["web"]}),
        call("recover_container", {"name": "web", "confirm": True}),
    ]


@pytest.mark.parametrize(
    "last",
    [
        _reading(EXIT, ups="failed"),
        _reading(EXIT, {"code": "disk_unhealthy"}),
        _reading({**EXIT, "entity": "other"}),
        _reading({**EXIT, "observed": "PAUSED"}),
        SimpleNamespace(is_error=True),
    ],
)
async def test_any_other_problem_blocks_recovery(last):
    client = AsyncMock()
    client.call_tool.side_effect = [DOWN, last]
    with pytest.raises(ValueError):
        await attempt(client, "web", confirm=True, sleep=AsyncMock())
    assert client.call_tool.await_count == 2


@pytest.mark.parametrize("last,confirm", [(DOWN, False), (_reading(), True)])
async def test_no_start_in_dry_run_or_after_self_recovery(last, confirm):
    client = AsyncMock()
    client.call_tool.side_effect = [DOWN, last]
    await attempt(client, "web", confirm=confirm, sleep=AsyncMock())
    assert client.call_tool.await_count == 2
