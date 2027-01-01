# AGENTS.md — conventions for coding agents

MCP server exposing the Unraid GraphQL API as typed tools. Python 3.11+,
`mcp` SDK v2 (`MCPServer`), httpx, pydantic-settings. Source in
`src/unraid_mcp/`, tests in `tests/`.

## Commands

```sh
uv sync --extra dev                                 # install
uv run pytest -q                                    # test
uv run ruff check . && uv run ruff format --check . # lint + format
```

All three must pass before opening a PR.

`t3.json` defines the T3 Code project actions: a new T3 worktree links `.env` from
the main checkout if present and runs `uv sync --extra dev` before the agent starts; "Check"
runs the three commands above. T3 applies the file only on import (the thread
header's action menu → "From t3.json"); import again after it changes.

Schema-drift check (network, run manually or via the weekly `schema-drift`
workflow) — validates every operation in `queries.py` against the upstream
`unraid/api` SDL:

```sh
uv run python scripts/check_schema_drift.py         # PASS/FAIL per op, non-zero on drift
```

## Architecture

- **Tool registration** lives in `src/unraid_mcp/tools/__init__.py`. Add new
  modules to `_MODULES`. Use `register` for reads, `register_mutations` for
  writes and `register_dangerous` for writes requiring both flags. Raw queries
  have a separate registrar. Keep `_TIERS` as the source for registration and
  the catalog. `UNRAID_MCP_TOOLS` filters all tiers before schema processing
  and sorting. Registrars run against a `ToolCollector`; `build_tools` returns
  the finished list and `build_server` passes it to `MCPServer(tools=...)`. Resources and prompts are registered separately.
- **Logic is decoupled from MCP**: plain `fetch_*` / `do_*` async functions
  take an `UnraidClient` first argument so they are unit-testable without a
  running server. Keep `@mcp.tool` wrappers thin. Use `_base.guarded` for
  error translation and the existing confirmation and progress helpers as needed.
- **SDK tool internals** (`Tool`, `FuncMetadata`) are touched only in
  `tools/_sdk.py`, which documents what it assumes; `tests/test_sdk_adapter.py`
  checks it. Never use the server's `_tool_manager`. Argument policy lives in
  `_schema.py`, result compaction in `_base.py`, both as hooks it installs.
- **GraphQL strings** live only in `queries.py`. Validate every field name
  against the upstream schema: https://github.com/unraid/api →
  `api/generated-schema.graphql`.
- **Bare ids**: `UnraidClient` drops the `<serverId>:` prefix from every
  `PrefixedID` (`id`/`containerId`) in typed query results, so internal code
  must not depend on prefixed ids. `run_graphql_query` opts out
  (`strip_prefixes=False`) and returns raw data; subscriptions don't go through
  `_execute` and still see prefixed ids.
- **Response shaping** is pure functions in `formatting.py` (no I/O).
  Size conventions: `ArrayDisk`/`Share` sizes arrive in **KiB**, physical
  `Disk.size` arrives in **bytes**; normalize individual sizes to
  `{"bytes": int|None, "human": str|None}`. Keep Docker stats pairs as strings.
- **Errors**: raise `ToolError` (from `mcp.server.mcpserver.exceptions`) with an
  actionable, secret-free message. Client/domain errors are translated at the
  tool boundary by `_base.guarded`. **Resources** raise `MCPError` instead: the
  SDK replaces the text of any other exception escaping a resource read with a
  generic message, and only `MCPError` reaches the client verbatim.
- **Transport wiring**: `build_server()` returns a transport-agnostic
  `MCPServer` without HTTP bind or DNS-rebinding settings.
  `server.http_app()` applies them for streamable-HTTP; `cli` wraps that app in
  health, Origin and bearer middleware (in that order). For stdio it calls
  `mcp.run(transport="stdio")`.
- **OAuth mode** (`oauth.py`, `UNRAID_MCP_AUTH_MODE=oauth`) replaces the bearer
  middleware with the SDK's token check, which `build_server` configures. Scopes come
  from `_Tier.scopes`, so a new tier must name its own. `ScopeMiddleware` is the
  enforcement, for every MCP message; `ScopeChallengeMiddleware` only turns a refused
  tool call into HTTP 403. Anything new that describes tools to the client must go
  through the caller's scopes, and stay `private` for caching.
- **Limits** (`limits.py`): `RateLimitMiddleware` charges every `tools/call` to the
  lifespan's `CallLimiter` before the tool or its resolvers run. The concurrency cap
  is `UnraidClient.request_slot()`, held around one upstream request: `execute` takes
  it itself, anything that opens its own connection must take it too, and nothing may
  call `execute` while holding one (deadlock).
- **Static resources get no `Context`** in SDK v2 (only URI templates do), so
  `build_server` hands `register_resources` an accessor for the lifespan
  `AppContext`.

## Safety invariants (do not weaken)

- Mutating tools get a `MUTATING` or `DESTRUCTIVE` annotation (or its idempotent variant) and must call
  `_base.require_confirm(confirm, "<exact consequence>")` **before any
  network I/O**. Destructive tools, including the dangerous tier, also resolve
  human confirmation through `_base.require_confirmation(ctx, confirm, consequence)`
  using the same exact consequence. Clients with form elicitation must accept;
  decline, cancel, or unchecked approval raises `ToolError("cancelled by user")`
  with no HTTP request. Elicitation is delivered only where it can reach the
  client: MCP >= 2026-07-28 (any transport) or legacy clients on stdio. Legacy
  clients over (stateless) HTTP, and clients without form elicitation, retain
  `confirm=true` only. Non-destructive `MUTATING` tools stay on `require_confirm` only.
- Annotations are static, so a tool that is destructive only for some arguments is
  annotated for its worst case, and its resolver skips the form for the harmless
  ones (`start_parity_check`: form for `correct=true`, `confirm=true` only otherwise).
- The API key and configured bearer token must never appear in logs, error messages, or
  tool output (`SecretStr` + redaction filters in `logging.py`).
- Bearer mode requires a configured token on every HTTP bind. Never generate or print it.
- OAuth mode fails closed and never falls back to a static token. Access tokens are
  never logged, stored or sent to Unraid; log a refusal by exception type only.
- Logs go to **stderr only** — stdout carries the stdio JSON-RPC stream.

## Tests

Use respx to mock GraphQL requests. See `tests/test_tools_read.py` and
`tests/test_tools_mutations.py`. Cover success, empty or nullable fields and
error mapping. For mutations, assert that missing confirmation makes **no
HTTP request**. For destructive tools, cover declined, cancelled and unchecked
approval too. Drive protocol tests with `from mcp.client import Client` and
`async with Client(mcp) as session`.

### Live smoke suite (opt-in)

`tests/live/test_smoke_live.py` exercises read operations on a real server.
It checks response shapes, IDs and filters without depending on specific
disk names or counts. The default test run excludes it. The separate
`live-smoke` workflow runs manually.

Set `UNRAID_API_URL` and `UNRAID_API_KEY` in the environment for the intended
server. To use a trusted file, add `--env-file /absolute/path/to/.env` after
`uv run`. The server ignores ambient `.env` files.

```sh
UNRAID_LIVE_TEST=1 uv run pytest -m live -q
```

## When adding configuration

Update `.env.example`, `docker-compose.yml`, `docs/configuration.md`, and
`README.md` together. Check the Unraid XML template and deployment guide for
operator-facing settings. Keep tool names, arguments and defaults in
`docs/llm-usage.md` in sync with the published schemas.

## Git / PR

- Conventional Commits (`fix(auth): ...`); no `Co-Authored-By` trailers.
- One issue per PR; squash merge; fill the PR template, including the live
  verification section, and tick the linked issue's acceptance criteria.
