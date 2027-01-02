"""Configuration for the Unraid MCP server, loaded from environment variables.

The API key is held as a ``SecretStr`` to protect its value in diagnostics.
"""

from __future__ import annotations

import re
import ssl
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlparse, urlunparse

from pydantic import (
    AnyHttpUrl,
    ConfigDict,
    Field,
    SecretStr,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from .errors import UnraidConfigError

Transport = Literal["stdio", "streamable-http"]
AuthMode = Literal["bearer", "oauth"]
MIN_BEARER_TOKEN_LENGTH = 32
# Real Unraid API keys are long (64-char) hex strings.
MIN_API_KEY_LENGTH = 32

_INSECURE_API_KEYS = {
    "change-me",
    "changeme",
    "replace-me",
    "key",
    "api-key",
    "apikey",
    "your-key",
    "your-api-key",
    "your-unraid-api-key",
}

_INSECURE_BEARER_TOKENS = {
    "change-me",
    "change-me-to-a-long-random-token",
    "changeme",
    "replace-me",
    "token",
    "your-token",
    "your-bearer-token",
    "your-unraid-mcp-bearer-token",
}


def host_label(url: str) -> str:
    """Return only the host and optional port, even for untrusted redirect URLs."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return "(invalid host)"
    if not host:
        return "(missing host)"
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{port}" if port is not None else host


_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
# Parses URLs the way the SDK's OAuth models do, so what we compare with a
# token's claims is exactly what the protected resource metadata publishes.
_HTTP_URL = TypeAdapter(AnyHttpUrl, config=ConfigDict(url_preserve_empty_path=True))


def _check_oauth_url(name: str, value: str, *, allow_query: bool) -> None:
    """Raise ``ValueError`` unless ``value`` is a safe URL in canonical form.

    Messages never repeat the value.
    """
    try:
        canonical = str(_HTTP_URL.validate_python(value))
        parsed = urlparse(value)
    except ValueError:
        raise ValueError(f"{name} must be an https:// URL") from None
    if parsed.scheme != "https" and parsed.hostname not in _LOOPBACK_HOSTS:
        raise ValueError(f"{name} must use https (plain http is accepted only for localhost)")
    if "@" in parsed.netloc or "#" in value or ("?" in value and not allow_query):
        raise ValueError(f"{name} must not contain credentials, a query or a fragment")
    if canonical != value:
        raise ValueError(
            f"{name} must be in canonical form: lowercase scheme and host, no default "
            "port, no spaces or unescaped characters"
        )


def _tool_names(value: str) -> frozenset[str]:
    return frozenset(name for part in value.split(",") if (name := part.strip()))


class BindSettings(BaseSettings):
    """The HTTP bind/TLS fields only, so the container healthcheck can resolve
    them with exactly the server's semantics (case-insensitive env)
    without needing the Unraid API key or bearer token."""

    model_config = SettingsConfigDict(
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        populate_by_name=True,
    )

    host: str = Field(default="127.0.0.1", validation_alias="UNRAID_MCP_HOST")
    port: int = Field(default=6750, validation_alias="UNRAID_MCP_PORT")
    # Serve the HTTP transport over TLS directly. Both must be set to enable it;
    # otherwise terminate TLS at a reverse proxy in front of this server.
    tls_cert: str | None = Field(default=None, validation_alias="UNRAID_MCP_TLS_CERT")
    tls_key: str | None = Field(default=None, validation_alias="UNRAID_MCP_TLS_KEY")

    @property
    def tls_enabled(self) -> bool:
        return bool(self.tls_cert and self.tls_key)


class Settings(BindSettings):
    """Validated runtime configuration."""

    # ── Unraid connection ──────────────────────────────────────────────
    api_url: str = Field(validation_alias="UNRAID_API_URL")
    api_key: SecretStr = Field(validation_alias="UNRAID_API_KEY")

    # ── TLS ────────────────────────────────────────────────────────────
    verify_ssl: bool = Field(default=True, validation_alias="UNRAID_VERIFY_SSL")
    ca_bundle: str | None = Field(default=None, validation_alias="UNRAID_CA_BUNDLE")

    # ── Transport ──────────────────────────────────────────────────────
    transport: Transport = Field(default="stdio", validation_alias="UNRAID_MCP_TRANSPORT")
    bearer_token: SecretStr | None = Field(default=None, validation_alias="UNRAID_MCP_BEARER_TOKEN")
    # "bearer" checks one shared static token; "oauth" accepts only access tokens
    # from an external authorization server (see oauth.py). Never both.
    auth_mode: AuthMode = Field(default="bearer", validation_alias="UNRAID_MCP_AUTH_MODE")
    # Required in oauth mode and refused otherwise. The issuer is compared with
    # the token's ``iss`` exactly, the resource URL with its ``aud``.
    oauth_issuer: str | None = Field(default=None, validation_alias="UNRAID_MCP_OAUTH_ISSUER")
    oauth_jwks_url: str | None = Field(default=None, validation_alias="UNRAID_MCP_OAUTH_JWKS_URL")
    oauth_resource_url: str | None = Field(
        default=None, validation_alias="UNRAID_MCP_OAUTH_RESOURCE_URL"
    )
    # Comma-separated Host / Origin allow-lists for the HTTP transport. Hosts are
    # required on a non-localhost bind to keep Host checking on; Origins are
    # enforced on every bind (see origin.py).
    allowed_hosts: str | None = Field(default=None, validation_alias="UNRAID_MCP_ALLOWED_HOSTS")
    allowed_origins: str | None = Field(default=None, validation_alias="UNRAID_MCP_ALLOWED_ORIGINS")

    # ── Safety switches ────────────────────────────────────────────────
    allow_mutations: bool = Field(default=False, validation_alias="UNRAID_MCP_ALLOW_MUTATIONS")
    # Third tier for high-blast-radius mutations (array topology, container
    # removal). Only takes effect when ``allow_mutations`` is ALSO true — enabling
    # this alone unlocks nothing (see tools._TIERS).
    allow_dangerous: bool = Field(default=False, validation_alias="UNRAID_MCP_ALLOW_DANGEROUS")
    allow_raw_query: bool = Field(default=False, validation_alias="UNRAID_MCP_ALLOW_RAW_QUERY")
    # Comma-separated exact tool names. Blank means no filter; otherwise only
    # these tools register. It narrows the flags above and never enables a tier.
    tools: str = Field(default="", validation_alias="UNRAID_MCP_TOOLS")

    # Local state is opt-in. The history and recovery databases have separate
    # lifecycles: clearing history must never reset an action cooldown.
    history_path: Path | None = Field(default=None, validation_alias="UNRAID_MCP_HISTORY_PATH")
    recovery_db: Path | None = Field(default=None, validation_alias="UNRAID_MCP_RECOVERY_DB")
    recovery_containers: Annotated[tuple[str, ...], NoDecode] = Field(
        default=(), validation_alias="UNRAID_MCP_RECOVERY_CONTAINERS"
    )
    recovery_cooldown_seconds: int = Field(
        default=1800, ge=60, le=604800, validation_alias="UNRAID_MCP_RECOVERY_COOLDOWN_SECONDS"
    )

    # ── Limits (per server process; see limits.py) ─────────────────────
    # Each budget is also the largest burst; it refills evenly over a minute.
    calls_per_minute: int = Field(default=120, ge=1, validation_alias="UNRAID_MCP_CALLS_PER_MINUTE")
    # Calls to tools not annotated read-only; they also count as calls.
    mutations_per_minute: int = Field(
        default=20, ge=1, validation_alias="UNRAID_MCP_MUTATIONS_PER_MINUTE"
    )
    # Simultaneous requests to Unraid, websocket samples included. httpx pools at
    # most 100 connections, so a higher cap would only move the queue there.
    max_concurrency: int = Field(
        default=8, ge=1, le=100, validation_alias="UNRAID_MCP_MAX_CONCURRENCY"
    )

    # ── Misc ───────────────────────────────────────────────────────────
    timeout: float = Field(default=30.0, gt=0, validation_alias="UNRAID_MCP_TIMEOUT")
    # Per-call HTTP timeout for mutations that block on slow work (image pulls,
    # array start/stop). Reads and quick mutations keep ``timeout``.
    long_timeout: float = Field(default=600.0, gt=0, validation_alias="UNRAID_MCP_LONG_TIMEOUT")
    # Comma-separated temperature sensors the health verdict ignores (exact label,
    # full name, or id; case-insensitive), e.g. unconnected motherboard pins.
    health_ignore_sensors: str = Field(
        default="", validation_alias="UNRAID_MCP_HEALTH_IGNORE_SENSORS"
    )
    log_level: str = Field(default="INFO", validation_alias="UNRAID_MCP_LOG_LEVEL")

    @field_validator("api_url")
    @classmethod
    def _normalize_url(cls, value: str) -> str:
        value = value.strip()
        try:
            parsed = urlparse(value)
            _ = parsed.port
        except ValueError:
            raise ValueError("UNRAID_API_URL has an invalid host or port") from None
        if parsed.username is not None:
            raise ValueError("Remove credentials from UNRAID_API_URL and use UNRAID_API_KEY")
        if parsed.scheme not in ("http", "https"):
            raise ValueError(
                "UNRAID_API_URL must be an http(s) URL, e.g. https://yourhash.myunraid.net/graphql"
            )
        if not parsed.hostname:
            raise ValueError(
                "UNRAID_API_URL must include a host, e.g. https://yourhash.myunraid.net/graphql"
            )
        # Append the GraphQL path if the user gave only a base URL.
        if parsed.path in ("", "/"):
            value = value.rstrip("/") + "/graphql"
        return value

    @field_validator("api_key", mode="before")
    @classmethod
    def _validate_api_key(cls, value: object) -> object:
        key = value.get_secret_value() if isinstance(value, SecretStr) else str(value)
        if key.strip() != key:
            raise ValueError("UNRAID_API_KEY must not have leading/trailing whitespace")
        if key.lower() in _INSECURE_API_KEYS:
            raise ValueError("UNRAID_API_KEY must be your real Unraid API key, not a placeholder")
        if len(key) < MIN_API_KEY_LENGTH:
            raise ValueError(
                f"UNRAID_API_KEY must be at least {MIN_API_KEY_LENGTH} characters "
                "(real Unraid API keys are long hex strings)"
            )
        return value

    @field_validator("bearer_token", mode="before")
    @classmethod
    def _validate_bearer_token(cls, value: object) -> object:
        if value is None:
            return None
        token = value.get_secret_value() if isinstance(value, SecretStr) else str(value)
        if not token:
            return None
        if token.strip() != token:
            raise ValueError("UNRAID_MCP_BEARER_TOKEN must not have leading/trailing whitespace")
        if token.lower() in _INSECURE_BEARER_TOKENS:
            raise ValueError(
                "UNRAID_MCP_BEARER_TOKEN must be a long random value, not a placeholder"
            )
        if len(token) < MIN_BEARER_TOKEN_LENGTH:
            raise ValueError(
                f"UNRAID_MCP_BEARER_TOKEN must be at least {MIN_BEARER_TOKEN_LENGTH} characters"
            )
        return value

    @field_validator("oauth_issuer", "oauth_jwks_url", "oauth_resource_url")
    @classmethod
    def _validate_oauth_url(cls, value: str | None, info: ValidationInfo) -> str | None:
        value = (value or "").strip()
        if not value:
            return None
        _check_oauth_url(
            f"UNRAID_MCP_{str(info.field_name).upper()}",
            value,
            allow_query=info.field_name == "oauth_jwks_url",
        )
        return value

    @model_validator(mode="after")
    def _validate_auth_mode(self) -> Settings:
        oauth = {
            "UNRAID_MCP_OAUTH_ISSUER": self.oauth_issuer,
            "UNRAID_MCP_OAUTH_JWKS_URL": self.oauth_jwks_url,
            "UNRAID_MCP_OAUTH_RESOURCE_URL": self.oauth_resource_url,
        }
        if self.auth_mode == "bearer":
            if extra := [name for name, value in oauth.items() if value]:
                raise ValueError(
                    f"{', '.join(extra)} set without UNRAID_MCP_AUTH_MODE=oauth: "
                    "set the mode, or remove the OAuth settings"
                )
            return self
        if self.transport != "streamable-http":
            raise ValueError(
                "UNRAID_MCP_AUTH_MODE=oauth needs UNRAID_MCP_TRANSPORT=streamable-http "
                "(stdio has no HTTP authorization)"
            )
        if self.bearer_token is not None:
            raise ValueError(
                "UNRAID_MCP_BEARER_TOKEN must not be set with UNRAID_MCP_AUTH_MODE=oauth: "
                "the static token is never accepted in that mode"
            )
        if missing := [name for name, value in oauth.items() if not value]:
            raise ValueError(f"UNRAID_MCP_AUTH_MODE=oauth also needs {', '.join(missing)}")
        return self

    @field_validator("history_path", "recovery_db", mode="before")
    @classmethod
    def _state_file(cls, value: object) -> Path | None:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        if not isinstance(value, (str, Path)):
            raise ValueError("expected an absolute database path")
        path = Path(value)
        if not path.is_absolute() or not path.name or ".." in path.parts:
            raise ValueError("expected an absolute database file path without '..'")
        return path

    @field_validator("recovery_containers", mode="before")
    @classmethod
    def _container_names(cls, value: object) -> object:
        if isinstance(value, str):
            value = tuple(name.strip() for name in value.split(",")) if value.strip() else ()
        if not isinstance(value, (tuple, list)) or any(
            not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name)
            for name in value
        ):
            raise ValueError("expected comma-separated exact Docker names, without wildcards")
        return tuple(dict.fromkeys(value))

    @model_validator(mode="after")
    def _separate_state(self) -> Settings:
        history, recovery = self.history_path, self.recovery_db
        if history is None or recovery is None:
            return self
        try:
            # Resolve parent aliases even before SQLite has created either file.
            same = history.resolve() == recovery.resolve() or history.samefile(recovery)
        except FileNotFoundError:
            same = False
        except (OSError, RuntimeError):
            raise ValueError("Could not verify separate history and recovery paths") from None
        if same:
            raise ValueError("UNRAID_MCP_HISTORY_PATH and UNRAID_MCP_RECOVERY_DB must differ")
        return self

    @field_validator("tools")
    @classmethod
    def _validate_tools(cls, value: str) -> str:
        # Blank is "no filter", but "," must not silently mean all or no tools.
        if value.strip() and not _tool_names(value):
            raise ValueError(
                "UNRAID_MCP_TOOLS has no tool names: list at least one, or leave it blank"
            )
        return value

    @property
    def allowed_tools(self) -> frozenset[str] | None:
        """The ``UNRAID_MCP_TOOLS`` names, or None when no filter is set."""
        return _tool_names(self.tools) if self.tools.strip() else None

    @property
    def health_ignored_sensors(self) -> tuple[str, ...]:
        """Normalised (stripped, lower-cased, non-empty) ignore-list entries."""
        return tuple(
            p for part in self.health_ignore_sensors.split(",") if (p := part.strip().lower())
        )

    @property
    def host_for_messages(self) -> str:
        """The bare host:port, safe to show in user-facing error messages."""
        return host_label(self.api_url)

    def tls_verify(self) -> bool | str:
        """Value for ``httpx`` ``verify``: a CA-bundle path if set, else the bool."""
        return self.ca_bundle if self.ca_bundle else self.verify_ssl

    def ws_url(self) -> str:
        """The ``ws(s)://`` endpoint derived from ``api_url``.

        Subscriptions use the same host/path as the HTTP GraphQL endpoint but a
        websocket scheme: ``wss`` from ``https``, ``ws`` from ``http``.
        """
        parsed = urlparse(self.api_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        return urlunparse((scheme, parsed.netloc, parsed.path or "/graphql", "", "", ""))

    def ssl_context(self) -> ssl.SSLContext | None:
        """``ssl.SSLContext`` for the websocket path, mirroring :meth:`tls_verify`.

        ``httpx`` accepts ``verify: bool | cafile``; ``websockets`` needs an
        ``SSLContext``, so this reproduces the same three cases in lock-step with
        the HTTP client:

          * ``ca_bundle`` set   → a verifying context trusting that bundle
            (takes precedence over ``verify_ssl``, exactly like ``tls_verify``);
          * ``verify_ssl`` False → verification disabled;
          * otherwise           → the default verifying context.

        Returns ``None`` for a plaintext ``ws://`` endpoint (no TLS).
        """
        if urlparse(self.ws_url()).scheme != "wss":
            return None
        if self.ca_bundle:
            return ssl.create_default_context(cafile=self.ca_bundle)
        ctx = ssl.create_default_context()
        if not self.verify_ssl:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    @property
    def binds_localhost(self) -> bool:
        return self.host in _LOOPBACK_HOSTS

    def http_allowed_hosts(self) -> list[str]:
        """Host header allow-list for DNS-rebinding protection (HTTP transport)."""
        hosts: list[str] = []
        if self.allowed_hosts:
            hosts += [h.strip() for h in self.allowed_hosts.split(",") if h.strip()]
        for host in (self.host, "127.0.0.1", "localhost"):
            if ":" in host:  # bare IPv6 literal — Host headers carry it bracketed
                host = f"[{host}]"
            hosts.append(f"{host}:{self.port}")
        return sorted(set(hosts))

    def http_allowed_origins(self) -> list[str]:
        """Origin allow-list (HTTP transport), enforced on every bind.

        Entries are normalised the way browsers send them: lowercase, no trailing
        slash. A blank or separators-only value falls back to the localhost
        defaults (http and https, IPv4/IPv6 loopback) for the configured port.
        """
        if self.allowed_origins:
            parsed = [o.strip().rstrip("/").lower() for o in self.allowed_origins.split(",")]
            parsed = [o for o in parsed if o]
            if parsed:
                return parsed
        return [
            f"{scheme}://{host}:{self.port}"
            for scheme in ("http", "https")
            for host in ("127.0.0.1", "localhost", "[::1]")
        ]


def load_settings(**overrides: object) -> Settings:
    """Build :class:`Settings`, converting validation errors into a clear,
    secret-free :class:`UnraidConfigError`."""
    try:
        return Settings(**overrides)  # type: ignore[arg-type]
    except ValidationError as exc:
        problems: list[str] = []
        for err in exc.errors():
            loc = err.get("loc", ())
            field = str(loc[0]) if loc else "config"
            if err.get("type") == "missing":
                problems.append(f"{field} is required but was not set")
            else:
                # Use the message only — never the offending input value.
                problems.append(f"{field}: {err.get('msg', 'invalid value')}")
        raise UnraidConfigError("Invalid configuration:\n  - " + "\n  - ".join(problems)) from None
