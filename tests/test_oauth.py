"""OAuth resource-server mode over the real HTTP stack (#241).

Tokens are signed here and the key set is served by a local HTTP server, so the
whole path runs: PyJWT's key client, the SDK's authentication, our scope checks.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import jwt
import pytest
import respx
import uvicorn
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from mcp.client import Client
from mcp.shared.exceptions import MCPError

from unraid_mcp import cli
from unraid_mcp.errors import UnraidConfigError
from unraid_mcp.logging import configure_logging
from unraid_mcp.oauth import DANGEROUS_SCOPE, RAW_SCOPE, READ_SCOPE, WRITE_SCOPE, JWTVerifier
from unraid_mcp.server import CACHE_HINTS, build_server
from unraid_mcp.tools import build_tools, enabled_tool_scopes
from unraid_mcp.tools._sdk import is_read_only

from .conftest import KEY, URL, make_settings
from .test_health_endpoint_integration import INITIALIZE, _drive_lifespan, _rpc_body

ISSUER = "https://auth.example.com/realms/home"
RESOURCE = "https://mcp.example.com/mcp"
METADATA_PATH = "/.well-known/oauth-protected-resource/mcp"
METADATA_URL = f"https://mcp.example.com{METADATA_PATH}"
ALL_SCOPES = f"{READ_SCOPE} {WRITE_SCOPE} {DANGEROUS_SCOPE} {RAW_SCOPE}"
ALL_TIERS = {"allow_mutations": True, "allow_dangerous": True, "allow_raw_query": True}
MODERN = "2026-07-28"

SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
EC_KEY = ec.generate_private_key(ec.SECP256R1())


def jwk(key, kid, **extra):
    algorithm = jwt.algorithms.ECAlgorithm if key is EC_KEY else jwt.algorithms.RSAAlgorithm
    return {**algorithm.to_jwk(key.public_key(), as_dict=True), "kid": kid, **extra}


class KeyServer:
    """A JWKS endpoint whose answer tests can change."""

    def __init__(self) -> None:
        self.keys = [jwk(SIGNING_KEY, "k1", use="sig"), jwk(EC_KEY, "ec1")]
        self.status = 200
        self.requests: list[dict[str, str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.requests.append({k.lower(): v for k, v in self.headers.items()})
                self.send_response(outer.status)
                self.end_headers()
                self.wfile.write(json.dumps({"keys": outer.keys}).encode())

            def log_message(self, *args):
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}/jwks"
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def jwks():
    server = KeyServer()
    yield server
    server.close()


def mint(scope=READ_SCOPE, *, key=SIGNING_KEY, kid="k1", alg="RS256", drop=(), **claims):
    now = int(time.time())
    payload = {
        "iss": ISSUER,
        "aud": RESOURCE,
        "sub": "alice",
        "client_id": "claude",
        "iat": now,
        "exp": now + 300,
        "scope": scope,
        **claims,
    }
    payload = {k: v for k, v in payload.items() if k not in drop}
    return jwt.encode(payload, key, algorithm=alg, headers={"kid": kid} if kid else None)


def oauth_settings(jwks, **overrides):
    return make_settings(
        **{
            "transport": "streamable-http",
            "host": "0.0.0.0",
            "auth_mode": "oauth",
            "oauth_issuer": ISSUER,
            "oauth_jwks_url": jwks.url,
            "oauth_resource_url": RESOURCE,
            **overrides,
        }
    )


class Http:
    """Posts JSON-RPC to the composed app, and sees what reached Unraid."""

    def __init__(self, client, api) -> None:
        self.client = client
        self.api = api

    async def post(self, method, params=None, *, token=None, modern=False, headers=None):
        params = dict(params or {})
        sent = {"accept": "application/json, text/event-stream"}
        if token is not None:
            sent["authorization"] = f"Bearer {token}"
        if modern:
            params["_meta"] = {
                "io.modelcontextprotocol/protocolVersion": MODERN,
                "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}},
            }
            sent |= {"mcp-protocol-version": MODERN, "mcp-method": method}
            if "name" in params or "uri" in params:
                sent["mcp-name"] = params.get("name") or params["uri"]
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        self.api.calls.clear()
        return await self.client.post("/mcp", json=body, headers={**sent, **(headers or {})})

    async def tools(self, token, **kwargs):
        response = await self.post("tools/list", token=token, **kwargs)
        assert response.status_code == 200
        return {tool["name"] for tool in _rpc_body(response)["result"]["tools"]}


@contextlib.asynccontextmanager
async def serve(settings, base_url="http://test"):
    with respx.mock(assert_all_called=False) as router:
        api = router.post(URL).mock(return_value=httpx.Response(200, json={"data": {}}))
        app = cli._build_http_app(build_server(settings), settings)
        stop = await _drive_lifespan(app)
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
                yield Http(client, api)
        finally:
            await stop()


def challenge(response):
    header = response.headers["www-authenticate"]
    assert header.startswith("Bearer ")
    return dict(re.findall(r'(\w+)="([^"]*)"', header))


MODES = pytest.mark.parametrize("modern", [True, False], ids=["modern", "legacy"])

# ── Configuration ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"bearer_token": "x" * 40}, "UNRAID_MCP_BEARER_TOKEN must not be set"),
        ({"transport": "stdio"}, "needs UNRAID_MCP_TRANSPORT=streamable-http"),
        ({"oauth_issuer": None}, "also needs UNRAID_MCP_OAUTH_ISSUER"),
        ({"oauth_jwks_url": " "}, "also needs UNRAID_MCP_OAUTH_JWKS_URL"),
        ({"oauth_resource_url": ""}, "also needs UNRAID_MCP_OAUTH_RESOURCE_URL"),
        ({"auth_mode": "bearer"}, "set without UNRAID_MCP_AUTH_MODE=oauth"),
        ({"auth_mode": "none"}, "auth_mode"),
        ({"oauth_issuer": "http://auth.example.com"}, "ISSUER must use https"),
        ({"oauth_jwks_url": "http://auth.example.com/jwks"}, "JWKS_URL must use https"),
        ({"oauth_jwks_url": "file:///etc/passwd"}, "must be an https:// URL"),
        ({"oauth_resource_url": "http://tower.local:6750/mcp"}, "RESOURCE_URL must use https"),
        ({"oauth_resource_url": "https://mcp.example.com:443/mcp"}, "canonical form"),
        ({"oauth_resource_url": "https://MCP.example.com/mcp"}, "canonical form"),
        ({"oauth_resource_url": "https://mcp.example.com/mcp?a=1"}, "must not contain"),
        ({"oauth_resource_url": "https://mcp.example.com/mcp#x"}, "must not contain"),
        ({"oauth_issuer": "https://user:hunter2@auth.example.com"}, "must not contain"),
    ],
)
def test_invalid_configuration_is_refused(jwks, monkeypatch, overrides, message):
    from unraid_mcp import config

    monkeypatch.setitem(config.Settings.model_config, "env_file", None)
    values = {
        "api_url": URL,
        "api_key": KEY,
        "transport": "streamable-http",
        "auth_mode": "oauth",
        "oauth_issuer": ISSUER,
        "oauth_jwks_url": jwks.url,
        "oauth_resource_url": RESOURCE,
        **overrides,
    }
    with pytest.raises(UnraidConfigError) as error:
        config.load_settings(**values)
    assert message in str(error.value)
    assert "hunter2" not in str(error.value)


def test_trailing_slash_of_the_issuer_is_significant(jwks):
    for issuer in ("https://auth.example.com", "https://auth.example.com/"):
        assert oauth_settings(jwks, oauth_issuer=issuer).oauth_issuer == issuer


def test_settings_read_the_documented_variables(monkeypatch, jwks):
    for name, value in {
        "UNRAID_API_URL": URL,
        "UNRAID_API_KEY": KEY,
        "UNRAID_MCP_TRANSPORT": "streamable-http",
        "UNRAID_MCP_BEARER_TOKEN": "",  # what Compose passes for a blank value
        "UNRAID_MCP_AUTH_MODE": "oauth",
        "UNRAID_MCP_OAUTH_ISSUER": ISSUER,
        "UNRAID_MCP_OAUTH_JWKS_URL": jwks.url,
        "UNRAID_MCP_OAUTH_RESOURCE_URL": RESOURCE,
    }.items():
        monkeypatch.setenv(name, value)
    from unraid_mcp.config import Settings

    settings = Settings(_env_file=None)
    assert settings.auth_mode == "oauth"
    assert settings.oauth_resource_url == RESOURCE


def test_no_static_token_is_generated_in_oauth_mode(jwks, caplog):
    settings = oauth_settings(jwks, host="127.0.0.1")
    assert cli._http_token(settings) is None
    assert settings.bearer_token is None
    assert "generated" not in caplog.text


def test_bearer_mode_still_refuses_to_start_unguarded():
    settings = make_settings(transport="streamable-http")
    with pytest.raises(ValueError, match="non-empty token"):
        cli._build_http_app(build_server(settings), settings)


# ── Discovery ────────────────────────────────────────────────────────────────


async def test_metadata_is_public_and_names_the_issuer_exactly(jwks):
    async with serve(oauth_settings(jwks)) as http:
        response = await http.client.get(METADATA_PATH)
    assert response.status_code == 200
    metadata = response.json()
    assert metadata["resource"] == RESOURCE
    assert metadata["authorization_servers"] == [ISSUER]
    assert metadata["scopes_supported"] == [READ_SCOPE]
    assert metadata["bearer_methods_supported"] == ["header"]


async def test_missing_token_gets_the_discovery_challenge(jwks):
    async with serve(oauth_settings(jwks)) as http:
        response = await http.post("tools/list")
        assert not http.api.called
    assert response.status_code == 401
    assert challenge(response) == {"resource_metadata": METADATA_URL, "scope": READ_SCOPE}
    assert jwks.requests == []


async def test_bearer_mode_serves_no_oauth_metadata():
    settings = make_settings(transport="streamable-http", host="0.0.0.0")
    with respx.mock(assert_all_called=False):
        app = cli._build_http_app(build_server(settings), settings, "t" * 40)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(METADATA_PATH)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer realm="unraid-mcp"'


# ── Token validation ─────────────────────────────────────────────────────────


@MODES
async def test_valid_token_is_served(jwks, modern):
    async with serve(oauth_settings(jwks)) as http:
        call = {"name": "get_system_info", "arguments": {}}
        response = await http.post("tools/call", call, token=mint(), modern=modern)
        assert response.status_code == 200
        assert _rpc_body(response)["result"].get("isError") is not True
        assert http.api.called


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(lambda: mint(aud=["https://other.example", RESOURCE]), id="audience-list"),
        pytest.param(lambda: mint(key=EC_KEY, kid="ec1", alg="ES256"), id="es256"),
        pytest.param(lambda: mint(drop=["scope"], scp=[READ_SCOPE]), id="scp-list"),
        pytest.param(lambda: mint(drop=["scope"], scp=READ_SCOPE), id="scp-string"),
        pytest.param(lambda: mint(drop=["client_id"]), id="no-client-id"),
        pytest.param(lambda: mint(nbf=int(time.time()) + 10), id="small-clock-skew"),
    ],
)
async def test_accepted_token_shapes(jwks, token):
    async with serve(oauth_settings(jwks)) as http:
        assert (await http.post("tools/list", token=token())).status_code == 200


def _hs256_with_public_key():
    # Algorithm confusion: the published key used as an HMAC secret.
    return mint(key=jwk(SIGNING_KEY, "k1")["n"], alg="HS256")


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(lambda: "not-a-jwt", id="garbage"),
        pytest.param(lambda: "", id="empty"),
        pytest.param(lambda: mint(exp=int(time.time()) - 5), id="expired-within-leeway"),
        pytest.param(lambda: mint(exp=int(time.time()) - 3600), id="expired"),
        pytest.param(lambda: mint(nbf=int(time.time()) + 600), id="not-yet-valid"),
        pytest.param(lambda: mint(aud="https://other.example/mcp"), id="wrong-audience"),
        pytest.param(lambda: mint(aud=f"{RESOURCE}/"), id="almost-the-audience"),
        pytest.param(lambda: mint(aud="claude"), id="id-token-audience"),
        pytest.param(lambda: mint(iss="https://evil.example"), id="wrong-issuer"),
        pytest.param(lambda: mint(iss=f"{ISSUER}/"), id="almost-the-issuer"),
        pytest.param(lambda: mint(drop=["exp"]), id="no-expiry"),
        pytest.param(lambda: mint(drop=["aud"]), id="no-audience"),
        pytest.param(lambda: mint(drop=["iss"]), id="no-issuer"),
        pytest.param(lambda: mint(drop=["sub"]), id="no-subject"),
        pytest.param(lambda: mint(key=OTHER_KEY), id="wrong-signature"),
        pytest.param(lambda: mint(key=OTHER_KEY, kid="k2"), id="unknown-key"),
        pytest.param(lambda: mint(kid=None), id="no-key-id"),
        pytest.param(lambda: mint(key=None, alg="none"), id="unsigned"),
        pytest.param(_hs256_with_public_key, id="hs256"),
        pytest.param(lambda: mint(key="s" * 40, kid="shared", alg="HS256"), id="symmetric-jwk"),
    ],
)
async def test_invalid_token_is_401_and_reaches_nothing(jwks, caplog, token):
    jwks.keys.append({"kty": "oct", "kid": "shared", "k": "c3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nzc3Nz"})
    value = token()
    caplog.set_level(logging.DEBUG)
    async with serve(oauth_settings(jwks)) as http:
        call = {"name": "get_system_info", "arguments": {}}
        response = await http.post("tools/call", call, token=value)
        assert not http.api.called
    assert response.status_code == 401
    assert challenge(response)["resource_metadata"] == METADATA_URL
    if value:
        assert challenge(response)["error"] == "invalid_token"
        assert value not in response.text
        assert value not in caplog.text


async def test_deeply_nested_token_is_401_not_a_crash(jwks):
    nested = jwt.utils.base64url_encode(b"[" * 40_000).decode()
    async with serve(oauth_settings(jwks)) as http:
        for token in (f"{nested}.e30.c2ln", f"{jwt.encode({}, 'k' * 32).split('.')[0]}.{nested}.x"):
            assert (await http.post("tools/list", token=token)).status_code == 401


async def test_credentials_other_than_one_bearer_header_are_refused(jwks):
    token = mint()
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    async with serve(oauth_settings(jwks)) as http:
        for url, headers in [
            (f"/mcp?access_token={token}", []),
            ("/mcp", [("authorization", f"Basic {token}")]),
            ("/mcp", [("authorization", f"Bearer {token}")] * 2),
            ("/mcp", [("authorization", f"Bearer {token}"), ("authorization", "Bearer x")]),
        ]:
            response = await http.client.post(url, headers=headers, json=body)
            assert response.status_code == 401
            assert challenge(response)["resource_metadata"] == METADATA_URL


async def test_websocket_is_closed(jwks):
    settings = oauth_settings(jwks)
    app = cli._build_http_app(build_server(settings), settings)
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "websocket.connect"}

    headers = [(b"authorization", f"Bearer {mint(ALL_SCOPES)}".encode())]
    scope = {"type": "websocket", "path": "/mcp", "headers": headers, "query_string": b""}
    await app(scope, receive, send)
    assert [message["type"] for message in sent] == ["websocket.close"]


async def test_access_token_stays_out_of_logs_and_upstream_requests(jwks, caplog):
    caplog.set_level(logging.DEBUG)
    token = mint()
    async with serve(oauth_settings(jwks)) as http:
        call = {"name": "get_system_info", "arguments": {}}
        await http.post("tools/call", call, token=token)
        upstream = [call.request for call in http.api.calls]
    assert upstream
    for request in upstream:
        assert "authorization" not in request.headers
        assert token not in str(request.headers) + request.content.decode()
    assert all("authorization" not in headers for headers in jwks.requests)
    assert token not in caplog.text
    assert token.split(".")[2] not in caplog.text


def test_access_log_drops_query_strings(capsys):
    configure_logging("INFO")
    args = ("127.0.0.1:1", "POST", f"/mcp?access_token={mint()}", "1.1", 401)
    logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', *args)
    logged = capsys.readouterr().err
    assert '"POST /mcp HTTP/1.1" 401' in logged
    assert "access_token" not in logged


@pytest.mark.parametrize("upgrade", [False, True], ids=["http", "websocket"])
def test_real_server_logs_no_token_at_debug(jwks, monkeypatch, capsys, upgrade):
    """uvicorn has its own request logging, and a second one for websockets."""
    settings = oauth_settings(jwks, host="127.0.0.1", port=0, log_level="DEBUG")
    configure_logging("DEBUG")
    served = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: served.append(uvicorn.Config(app, **kw)))
    with respx.mock(assert_all_called=False) as router:
        router.post(URL).mock(return_value=httpx.Response(200, json={"data": {}}))
        cli._serve_http(build_server(settings), settings)
        server = uvicorn.Server(served[0])
        thread = threading.Thread(target=server.run)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.01)
            address = server.servers[0].sockets[0].getsockname()
            in_url, in_header = mint(jti="url"), mint(jti="header")
            lines = [
                f"GET /mcp?access_token={in_url} HTTP/1.1",
                "Host: 127.0.0.1",
                f"Authorization: Bearer {in_header}",
                "Connection: Upgrade" if upgrade else "Connection: close",
            ]
            if upgrade:
                lines += [
                    "Upgrade: websocket",
                    "Sec-WebSocket-Version: 13",
                    "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==",
                ]
            with socket.create_connection(address, timeout=10) as client:
                client.sendall("\r\n".join([*lines, "", ""]).encode())
                assert client.recv(4096).startswith(b"HTTP/1.1 4")
        finally:
            server.should_exit = True
            thread.join(10)
    configure_logging("INFO")
    logged = capsys.readouterr().err
    assert "/mcp" in logged
    assert in_url.split(".")[2] not in logged
    assert in_header.split(".")[2] not in logged


@pytest.mark.parametrize("age", [0, 5])
async def test_expired_token_is_refused_and_logged_without_leeway(jwks, caplog, age):
    caplog.set_level(logging.INFO)
    token = mint(exp=int(time.time()) - age)
    assert await JWTVerifier(oauth_settings(jwks)).verify_token(token) is None
    assert "Access token refused: ExpiredSignatureError" in caplog.text


async def test_ps256_works_when_the_key_names_it(jwks):
    jwks.keys = [jwk(SIGNING_KEY, "k1", alg="PS256")]
    verifier = JWTVerifier(oauth_settings(jwks))
    assert await verifier.verify_token(mint(alg="PS256"))
    assert await verifier.verify_token(mint(alg="RS256")) is None


# ── Key set ──────────────────────────────────────────────────────────────────


async def test_keys_are_cached_and_a_new_key_is_picked_up(jwks):
    verifier = JWTVerifier(oauth_settings(jwks))
    for _ in range(3):
        assert await verifier.verify_token(mint())
    assert len(jwks.requests) == 1

    jwks.keys = [jwk(OTHER_KEY, "k2")]
    rotated = mint(key=OTHER_KEY, kid="k2")
    for _ in range(5):  # made-up key ids cannot cause a fetch each
        assert await verifier.verify_token(rotated) is None
    assert len(jwks.requests) == 1
    verifier._keys.cooldown_duration = 0
    assert await verifier.verify_token(rotated)
    assert await verifier.verify_token(mint()) is None  # the old key is gone


async def test_unreachable_key_set_refuses_access_then_recovers(jwks, caplog):
    jwks.status = 503
    verifier = JWTVerifier(oauth_settings(jwks))
    for _ in range(5):
        assert await verifier.verify_token(mint()) is None
    assert len(jwks.requests) == 1  # no fetch per request during an outage
    assert caplog.text.count("UNRAID_MCP_OAUTH_JWKS_URL") == 1

    jwks.status = 200
    verifier._keys._retry_at = 0
    assert await verifier.verify_token(mint())


# ── Scopes ───────────────────────────────────────────────────────────────────

CHALLENGED = [
    ("stop_docker_container", f"{READ_SCOPE} {WRITE_SCOPE}", READ_SCOPE),
    ("stop_docker_container", f"{READ_SCOPE} {WRITE_SCOPE}", f"{READ_SCOPE} {RAW_SCOPE}"),
    (
        "remove_docker_container",
        f"{READ_SCOPE} {WRITE_SCOPE} {DANGEROUS_SCOPE}",
        f"{READ_SCOPE} {WRITE_SCOPE}",
    ),
    (
        "remove_docker_container",
        f"{READ_SCOPE} {WRITE_SCOPE} {DANGEROUS_SCOPE}",
        f"{READ_SCOPE} {DANGEROUS_SCOPE}",
    ),
    ("run_graphql_query", f"{READ_SCOPE} {RAW_SCOPE}", f"{READ_SCOPE} {WRITE_SCOPE}"),
]


@MODES
@pytest.mark.parametrize(("tool", "needed", "granted"), CHALLENGED)
async def test_tool_call_without_its_scope_is_challenged(jwks, modern, tool, needed, granted):
    async with serve(oauth_settings(jwks, **ALL_TIERS)) as http:
        call = {"name": tool, "arguments": {"container_id": "c1", "confirm": True}}
        response = await http.post("tools/call", call, token=mint(granted), modern=modern)
        assert not http.api.called
    assert response.status_code == 403
    fields = challenge(response)
    assert fields["error"] == "insufficient_scope"
    assert fields["scope"] == needed
    assert fields["resource_metadata"] == METADATA_URL


@pytest.mark.parametrize(
    "method", ["tools/list", "resources/list", "prompts/list", "initialize", "ping"]
)
@pytest.mark.parametrize("scope", ["", "openid profile", f"{WRITE_SCOPE} {DANGEROUS_SCOPE}"])
async def test_every_request_needs_the_read_scope(jwks, method, scope):
    async with serve(oauth_settings(jwks, **ALL_TIERS)) as http:
        response = await http.post(method, INITIALIZE["params"], token=mint(scope))
        assert not http.api.called
    assert response.status_code == 403
    assert challenge(response)["scope"] == READ_SCOPE


@pytest.mark.parametrize("claim", [None, 7, {"unraid:read": True}, [READ_SCOPE, 7]])
async def test_malformed_scope_claims_grant_nothing(jwks, claim):
    async with serve(oauth_settings(jwks)) as http:
        assert (await http.post("tools/list", token=mint(claim))).status_code == 403


@MODES
async def test_tool_list_shows_only_what_the_token_allows(jwks, modern):
    settings = oauth_settings(jwks, **ALL_TIERS)
    scopes = enabled_tool_scopes(settings)
    async with serve(settings) as http:
        for granted in (
            READ_SCOPE,
            f"{READ_SCOPE} {WRITE_SCOPE}",
            f"{READ_SCOPE} {DANGEROUS_SCOPE}",
            f"{READ_SCOPE} {RAW_SCOPE}",
            ALL_SCOPES,
        ):
            expected = {n for n, needed in scopes.items() if set(needed) <= set(granted.split())}
            assert await http.tools(mint(granted), modern=modern) == expected
        assert await http.tools(mint(ALL_SCOPES), modern=modern) == set(scopes)


def test_every_tool_that_is_not_read_only_needs_more_than_the_read_scope(jwks):
    settings = oauth_settings(jwks, **ALL_TIERS)
    scopes = enabled_tool_scopes(settings)
    for tool in build_tools(settings):
        if tool.name == "run_graphql_query":
            assert scopes[tool.name] == (READ_SCOPE, RAW_SCOPE)
        else:
            assert (WRITE_SCOPE in scopes[tool.name]) is not is_read_only(tool), tool.name


async def test_scopes_never_enable_a_tier_or_a_filtered_tool(jwks):
    everything = mint(ALL_SCOPES)
    async with serve(oauth_settings(jwks)) as http:
        names = await http.tools(everything)
        assert not names & {"stop_docker_container", "run_graphql_query"}
        call = {"name": "stop_docker_container", "arguments": {"confirm": True}}
        response = await http.post("tools/call", call, token=everything)
        assert "Unknown tool" in response.text
        assert not http.api.called
    async with serve(oauth_settings(jwks, **ALL_TIERS, tools="list_shares")) as http:
        assert await http.tools(everything) == {"list_shares"}


@MODES
async def test_instructions_name_only_the_callers_tools(jwks, modern):
    settings = oauth_settings(jwks, **ALL_TIERS, tools="list_shares,stop_docker_container")
    method, params = ("server/discover", {}) if modern else ("initialize", INITIALIZE["params"])
    async with serve(settings) as http:
        reader = await http.post(method, params, token=mint(), modern=modern)
        writer = await http.post(
            method, params, token=mint(f"{READ_SCOPE} {WRITE_SCOPE}"), modern=modern
        )
    shown = _rpc_body(reader)["result"]["instructions"]
    assert "list_shares" in shown
    assert "stop_docker_container" not in shown
    assert "stop_docker_container" in _rpc_body(writer)["result"]["instructions"]


@MODES
async def test_read_scope_covers_resources_and_prompts(jwks, modern):
    async with serve(oauth_settings(jwks)) as http:
        for method, params in [
            ("resources/list", {}),
            ("resources/read", {"uri": "unraid://system-info"}),
            ("prompts/list", {}),
            ("prompts/get", {"name": "triage"}),
        ]:
            response = await http.post(method, params, token=mint(), modern=modern)
            assert response.status_code == 200
            assert "result" in _rpc_body(response), method


async def test_scopes_hold_without_the_http_challenge(jwks, monkeypatch):
    """The MCP layer decides on its own; the HTTP layer only words the refusal."""
    from unraid_mcp.oauth import ScopeChallengeMiddleware

    async def passthrough(self, scope, receive, send):
        await self._app(scope, receive, send)

    monkeypatch.setattr(ScopeChallengeMiddleware, "__call__", passthrough)
    async with serve(oauth_settings(jwks, **ALL_TIERS)) as http:
        for tool, needed, granted in CHALLENGED:
            call = {"name": tool, "arguments": {"container_id": "c1", "confirm": True}}
            response = await http.post("tools/call", call, token=mint(granted))
            assert f"this needs {needed}" in _rpc_body(response)["error"]["message"]
            assert not http.api.called


async def test_without_an_http_identity_nothing_is_served(jwks):
    with respx.mock(assert_all_called=False) as router:
        router.post(URL).mock(return_value=httpx.Response(200, json={"data": {}}))
        with pytest.raises((MCPError, ExceptionGroup)):
            async with Client(build_server(oauth_settings(jwks))) as client:
                await client.list_tools()


@pytest.mark.parametrize("body", [b"", b"[]", b"{", b"[" * 100_000, b'{"params": 3}', b"\xff"])
async def test_unreadable_bodies_are_left_to_the_sdk(jwks, body):
    headers = {
        "authorization": f"Bearer {mint()}",
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
    }
    async with serve(oauth_settings(jwks)) as http:
        http.api.calls.clear()  # the startup probes
        response = await http.client.post("/mcp", content=body, headers=headers)
        assert response.status_code == 400
        assert not http.api.called


async def test_refused_calls_are_not_charged_to_the_shared_budget(jwks):
    settings = oauth_settings(jwks, **ALL_TIERS, calls_per_minute=1)
    async with serve(settings) as http:
        denied = {"name": "stop_docker_container", "arguments": {}}
        for _ in range(3):
            assert (await http.post("tools/call", denied, token=mint())).status_code == 403
        allowed = {"name": "get_system_info", "arguments": {}}
        first = await http.post("tools/call", allowed, token=mint())
        assert "Rate limit" not in first.text
        # The budget protects the server, so another user does not get a new one.
        second = await http.post("tools/call", allowed, token=mint(sub="bob"))
        assert "Rate limit" in second.text


# ── Cross-user isolation ─────────────────────────────────────────────────────


@pytest.mark.parametrize("method", sorted(CACHE_HINTS))
async def test_results_are_never_shareable_between_users(jwks, method):
    params = {"uri": "unraid://system-info"} if method == "resources/read" else {}
    async with serve(oauth_settings(jwks)) as http:
        response = await http.post(method, params, token=mint(), modern=True)
    result = _rpc_body(response)["result"]
    assert result["cacheScope"] == "private"
    by_scope = method in ("tools/list", "server/discover")
    assert result["ttlMs"] == (0 if by_scope else CACHE_HINTS[method].ttl_ms)


async def test_approval_form_belongs_to_the_user_who_asked(jwks):
    token = mint(f"{READ_SCOPE} {WRITE_SCOPE}")
    call = {"name": "stop_array", "arguments": {"confirm": True}}
    async with serve(oauth_settings(jwks, **ALL_TIERS)) as http:
        asked = _rpc_body(await http.post("tools/call", call, token=token, modern=True))["result"]
        answer = {
            **call,
            "requestState": asked["requestState"],
            "inputResponses": {
                key: {"action": "accept", "content": {"proceed": True}}
                for key in asked["inputRequests"]
            },
        }
        for other in ({"sub": "bob"}, {"client_id": "another-app"}):
            stolen = mint(f"{READ_SCOPE} {WRITE_SCOPE}", **other)
            response = await http.post("tools/call", answer, token=stolen, modern=True)
            assert "Invalid or expired requestState" in response.text
            assert not http.api.called
        # The same user, but with a token that no longer allows the change.
        response = await http.post("tools/call", answer, token=mint(), modern=True)
        assert response.status_code == 403
        assert not http.api.called
        response = await http.post("tools/call", answer, token=token, modern=True)
        assert response.status_code == 200
        assert http.api.called


# ── Health, Origin and Host ──────────────────────────────────────────────────


async def test_health_origin_and_host_checks_are_unchanged(jwks):
    settings = oauth_settings(jwks, allowed_hosts="mcp.example.com")
    async with serve(settings, base_url="https://mcp.example.com") as http:
        evil = {"origin": "https://evil.example"}
        health = await http.client.get("/health", headers={**evil, "host": "anything"})
        assert (health.status_code, health.json()) == (200, {"status": "ok"})
        assert (await http.post("tools/list", token=mint(), headers=evil)).status_code == 403
        assert (await http.client.get(METADATA_PATH, headers=evil)).status_code == 403
        assert (await http.post("tools/list", headers=evil)).status_code == 403
        bad_host = await http.post("tools/list", token=mint(), headers={"host": "evil.example"})
        assert bad_host.status_code == 421
        assert (await http.post("tools/list", token=mint())).status_code == 200
