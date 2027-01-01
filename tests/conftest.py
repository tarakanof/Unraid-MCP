"""Shared test fixtures: a respx-mocked GraphQL client and a Settings factory."""

from __future__ import annotations

import contextlib
import socket

import httpx
import pytest
import respx

from unraid_mcp.client import UnraidClient
from unraid_mcp.config import Settings

URL = "https://tower.local/graphql"
KEY = "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4"


@contextlib.contextmanager
def offline_api():
    """Answer the server lifespan's startup probes without touching the network.

    Wrap only code that enters a real lifespan and has no router of its own: an
    outer router would capture requests before an inner one could record them.
    """
    with respx.mock(assert_all_called=False) as router:
        router.post(URL).mock(return_value=httpx.Response(200, json={"data": {}}))
        yield


@contextlib.asynccontextmanager
async def _mocked_client(responses):
    """Yield ``(client, route)`` with the GraphQL endpoint mocked.

    ``responses`` is a single ``httpx.Response`` (returned every call) or a list
    consumed in order (``side_effect``) for multi-request flows.
    """
    with respx.mock:
        route = respx.post(URL)
        if isinstance(responses, list):
            route.mock(side_effect=responses)
        else:
            route.mock(return_value=responses)
        async with httpx.AsyncClient() as http:
            yield UnraidClient(URL, KEY, http, host_label="tower.local"), route


@pytest.fixture
def mocked_client():
    return _mocked_client


def make_settings(**overrides) -> Settings:
    base = {"api_url": URL, "api_key": KEY}
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[arg-type]


@pytest.fixture
def settings_factory():
    return make_settings


@pytest.fixture(autouse=True)
def offline_tower(request, monkeypatch):
    """Never resolve the fixture host via mDNS during unmocked startup probes."""
    if request.node.get_closest_marker("live"):
        return
    resolve = socket.getaddrinfo

    def local_only(host, *args, **kwargs):
        if host in ("tower.local", b"tower.local"):
            raise socket.gaierror(socket.EAI_NONAME, "offline test host")
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", local_only)
