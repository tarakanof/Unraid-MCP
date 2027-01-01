"""Tests for settings/config loading and validation."""

from __future__ import annotations

import ssl

import pytest

from unraid_mcp.config import load_settings
from unraid_mcp.errors import UnraidConfigError

REQUIRED = {
    "UNRAID_API_URL": "https://tower.local/graphql",
    "UNRAID_API_KEY": "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4",
}
TOKEN = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def clean_env(monkeypatch):
    for var in (
        "UNRAID_API_URL",
        "UNRAID_API_KEY",
        "UNRAID_VERIFY_SSL",
        "UNRAID_CA_BUNDLE",
        "UNRAID_MCP_TRANSPORT",
        "UNRAID_MCP_HOST",
        "UNRAID_MCP_PORT",
        "UNRAID_MCP_BEARER_TOKEN",
        "UNRAID_MCP_ALLOW_MUTATIONS",
        "UNRAID_MCP_ALLOW_DANGEROUS",
        "UNRAID_MCP_ALLOW_RAW_QUERY",
        "UNRAID_MCP_TIMEOUT",
        "UNRAID_MCP_LONG_TIMEOUT",
        "UNRAID_MCP_CALLS_PER_MINUTE",
        "UNRAID_MCP_MUTATIONS_PER_MINUTE",
        "UNRAID_MCP_MAX_CONCURRENCY",
        "UNRAID_MCP_LOG_LEVEL",
        "UNRAID_MCP_ALLOWED_HOSTS",
        "UNRAID_MCP_ALLOWED_ORIGINS",
        "UNRAID_MCP_TLS_CERT",
        "UNRAID_MCP_TLS_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def test_tls_enabled_requires_both_cert_and_key(clean_env):
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    assert load_settings(_env_file=None).tls_enabled is False
    clean_env.setenv("UNRAID_MCP_TLS_CERT", "/etc/ssl/cert.pem")
    assert load_settings(_env_file=None).tls_enabled is False  # key still missing
    clean_env.setenv("UNRAID_MCP_TLS_KEY", "/etc/ssl/key.pem")
    assert load_settings(_env_file=None).tls_enabled is True


def test_missing_required_raises_config_error(clean_env):
    with pytest.raises(UnraidConfigError) as exc:
        load_settings(_env_file=None)
    msg = str(exc.value)
    assert "UNRAID_API_URL" in msg
    assert "UNRAID_API_KEY" in msg


def test_defaults(clean_env):
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    s = load_settings(_env_file=None)
    assert s.transport == "stdio"
    assert s.host == "127.0.0.1"
    assert s.port == 6750
    assert s.verify_ssl is True
    assert s.allow_mutations is False
    assert s.allow_dangerous is False
    assert s.allow_raw_query is False
    assert s.timeout == 30.0
    assert s.long_timeout == 600.0
    assert s.log_level == "INFO"
    assert s.ca_bundle is None


def test_url_normalization_appends_graphql(clean_env):
    clean_env.setenv(
        "UNRAID_API_KEY", "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4"
    )
    clean_env.setenv("UNRAID_API_URL", "https://tower.local")
    assert load_settings(_env_file=None).api_url == "https://tower.local/graphql"


def test_url_normalization_trailing_slash(clean_env):
    clean_env.setenv(
        "UNRAID_API_KEY", "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4"
    )
    clean_env.setenv("UNRAID_API_URL", "https://tower.local/")
    assert load_settings(_env_file=None).api_url == "https://tower.local/graphql"


def test_url_with_path_left_intact(clean_env):
    clean_env.setenv(
        "UNRAID_API_KEY", "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4"
    )
    clean_env.setenv("UNRAID_API_URL", "http://10.0.0.5:8080/graphql")
    assert load_settings(_env_file=None).api_url == "http://10.0.0.5:8080/graphql"


def test_invalid_scheme_rejected_without_leaking_secret(clean_env):
    clean_env.setenv(
        "UNRAID_API_KEY", "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4"
    )
    clean_env.setenv("UNRAID_API_URL", "ftp://tower.local")
    with pytest.raises(UnraidConfigError) as exc:
        load_settings(_env_file=None)
    assert "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4" not in str(exc.value)


def test_api_key_is_secret_and_not_in_repr(clean_env):
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    s = load_settings(_env_file=None)
    assert (
        s.api_key.get_secret_value()
        == "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4"
    )
    assert "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4" not in repr(s)
    assert "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4" not in str(s)


def test_blank_bearer_token_is_treated_as_unset(clean_env):
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    clean_env.setenv("UNRAID_MCP_BEARER_TOKEN", "")
    assert load_settings(_env_file=None).bearer_token is None


def test_valid_bearer_token_is_secret(clean_env):
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    clean_env.setenv("UNRAID_MCP_BEARER_TOKEN", TOKEN)
    s = load_settings(_env_file=None)
    assert s.bearer_token is not None
    assert s.bearer_token.get_secret_value() == TOKEN
    assert TOKEN not in repr(s)


@pytest.mark.parametrize(
    "token",
    [
        "short-token",
        "change-me-to-a-long-random-token",
        " replace-me-with-a-32-character-token ",
    ],
)
def test_insecure_bearer_token_rejected_without_leaking_value(clean_env, token):
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    clean_env.setenv("UNRAID_MCP_BEARER_TOKEN", token)
    with pytest.raises(UnraidConfigError) as exc:
        load_settings(_env_file=None)
    msg = str(exc.value)
    assert "UNRAID_MCP_BEARER_TOKEN" in msg
    assert token not in msg


@pytest.mark.parametrize(
    "key",
    ["abcd", "short-key", "changeme", "Your-Key", " " + "a1b2c3d4" * 8, "a1b2c3d4" * 3 + "a1b2c3d"],
)
def test_insecure_api_key_rejected_without_leaking_value(clean_env, key):
    clean_env.setenv("UNRAID_API_URL", "https://tower.local/graphql")
    clean_env.setenv("UNRAID_API_KEY", key)
    with pytest.raises(UnraidConfigError) as exc:
        load_settings(_env_file=None)
    msg = str(exc.value)
    assert "UNRAID_API_KEY" in msg
    assert key not in msg


def test_api_key_at_minimum_length_accepted(clean_env):
    clean_env.setenv("UNRAID_API_URL", "https://tower.local/graphql")
    clean_env.setenv("UNRAID_API_KEY", "a" * 32)
    assert load_settings(_env_file=None).api_key.get_secret_value() == "a" * 32


@pytest.mark.parametrize(
    "raw,expected",
    [("true", True), ("1", True), ("yes", True), ("false", False), ("0", False)],
)
def test_bool_parsing(clean_env, raw, expected):
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    clean_env.setenv("UNRAID_MCP_ALLOW_MUTATIONS", raw)
    assert load_settings(_env_file=None).allow_mutations is expected


@pytest.mark.parametrize(
    "raw,expected",
    [("true", True), ("1", True), ("yes", True), ("false", False), ("0", False)],
)
def test_allow_dangerous_parsing(clean_env, raw, expected):
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    clean_env.setenv("UNRAID_MCP_ALLOW_DANGEROUS", raw)
    assert load_settings(_env_file=None).allow_dangerous is expected


@pytest.mark.parametrize(
    "api_url,expected",
    [
        ("https://tower.local/graphql", "wss://tower.local/graphql"),
        ("http://10.0.0.5:8080/graphql", "ws://10.0.0.5:8080/graphql"),
        ("https://tower.local", "wss://tower.local/graphql"),  # path appended first
    ],
)
def test_ws_url_derives_scheme_from_api_url(clean_env, api_url, expected):
    clean_env.setenv(
        "UNRAID_API_KEY", "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4"
    )
    clean_env.setenv("UNRAID_API_URL", api_url)
    assert load_settings(_env_file=None).ws_url() == expected


def test_ssl_context_verify_true_is_default_verifying(clean_env):
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    ctx = load_settings(_env_file=None).ssl_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.check_hostname is True
    assert ctx.verify_mode is ssl.CERT_REQUIRED


def test_ssl_context_verify_false_disables_verification(clean_env):
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    clean_env.setenv("UNRAID_VERIFY_SSL", "false")
    ctx = load_settings(_env_file=None).ssl_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.check_hostname is False
    assert ctx.verify_mode is ssl.CERT_NONE


def test_ssl_context_ca_bundle_takes_precedence_and_verifies(clean_env):
    # A CA bundle is trusted (verifying) even when verify_ssl is false — parity
    # with tls_verify(), which returns the bundle path over the bool. Uses the
    # system default cafile as a real, loadable PEM.
    cafile = ssl.get_default_verify_paths().cafile
    if not cafile:
        pytest.skip("no system default CA bundle available to load")
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    clean_env.setenv("UNRAID_VERIFY_SSL", "false")
    clean_env.setenv("UNRAID_CA_BUNDLE", cafile)
    ctx = load_settings(_env_file=None).ssl_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.check_hostname is True
    assert ctx.verify_mode is ssl.CERT_REQUIRED


def test_ssl_context_is_none_for_plaintext_ws(clean_env):
    clean_env.setenv(
        "UNRAID_API_KEY", "a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4a1b2c3d4"
    )
    clean_env.setenv("UNRAID_API_URL", "http://10.0.0.5:8080/graphql")
    assert load_settings(_env_file=None).ssl_context() is None


def test_port_and_timeout_coerced_from_strings(clean_env):
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    clean_env.setenv("UNRAID_MCP_PORT", "7000")
    clean_env.setenv("UNRAID_MCP_TIMEOUT", "12.5")
    s = load_settings(_env_file=None)
    assert s.port == 7000
    assert s.timeout == 12.5


@pytest.mark.parametrize("var", ["UNRAID_MCP_TIMEOUT", "UNRAID_MCP_LONG_TIMEOUT"])
@pytest.mark.parametrize("bad", ["0", "-5"])
def test_timeouts_must_be_positive(clean_env, var, bad):
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    clean_env.setenv(var, bad)
    with pytest.raises(UnraidConfigError):
        load_settings(_env_file=None)


@pytest.mark.parametrize("userinfo", ["admin:private", "private", ":private", ""])
def test_api_url_rejects_userinfo_without_echoing_it(userinfo):
    with pytest.raises(UnraidConfigError) as exc:
        load_settings(
            _env_file=None,
            api_url=f"https://{userinfo}@tower.local/graphql",
            api_key=REQUIRED["UNRAID_API_KEY"],
        )
    assert "Remove credentials" in str(exc.value)
    assert "private" not in str(exc.value)


def test_host_label_preserves_ipv6_and_port_only():
    from unraid_mcp.config import host_label

    assert host_label("wss://admin:private@[::1]:443/graphql?key=hidden") == "[::1]:443"
    assert "private" not in host_label("https://host:private/")


LIMITS = {
    "UNRAID_MCP_CALLS_PER_MINUTE": ("calls_per_minute", 120),
    "UNRAID_MCP_MUTATIONS_PER_MINUTE": ("mutations_per_minute", 20),
    "UNRAID_MCP_MAX_CONCURRENCY": ("max_concurrency", 8),
}


@pytest.mark.parametrize("var", LIMITS)
def test_limits_default_and_parse(clean_env, var):
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    field, default = LIMITS[var]
    assert getattr(load_settings(_env_file=None), field) == default
    clean_env.setenv(var, "3")
    assert getattr(load_settings(_env_file=None), field) == 3


@pytest.mark.parametrize(
    "var,bad",
    [(var, bad) for var in LIMITS for bad in ("0", "-1", "1.5", "inf", "")]
    + [("UNRAID_MCP_MAX_CONCURRENCY", "101")],
)
def test_limits_cannot_be_disabled_or_invalid(clean_env, var, bad):
    for k, v in REQUIRED.items():
        clean_env.setenv(k, v)
    clean_env.setenv(var, bad)
    with pytest.raises(UnraidConfigError) as exc:
        load_settings(_env_file=None)
    assert var in str(exc.value)
