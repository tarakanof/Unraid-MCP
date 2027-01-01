# Connecting an MCP client

| Client location | Connection |
| --- | --- |
| Same machine, can launch a process | [stdio](../README.md#local-subprocess-stdio) |
| Same machine, HTTP client | [Docker Compose](../README.md#docker-compose) |
| Another machine on a private network | [LAN](#lan-http) or [WireGuard](#wireguard) |
| Remote client | [SSH tunnel](#ssh-tunnel) or [Tailscale](#tailscale) |
| Private HTTPS hostname | [SWAG](#swag), [Nginx Proxy Manager](#nginx-proxy-manager) or [Caddy and Traefik](#caddy-and-traefik) |

Only HTTP clients need a bearer token. Send `Authorization: Bearer <token>`
to `/mcp` even over a VPN. Use a private network. Anyone with network access
and the shared token can use every enabled tool and read logs and hardware
identifiers. To give each user their own sign-in and permissions over HTTPS, use
[OAuth mode](configuration.md#oauth-mode). [Limits](configuration.md#limits) are
shared by all clients either way.

## Host and Origin checks

Set `UNRAID_MCP_ALLOWED_HOSTS` to the comma-separated Host headers the server
will receive. Loopback binds enable Host validation automatically. Other binds,
including Docker's `0.0.0.0`, disable it and log a warning if the list is unset.
The supplied Compose file sets it for you.

| Client URL | Host entry |
| --- | --- |
| `http://tower.local:6750/mcp` | `tower.local:6750` |
| `http://192.168.1.10:6750/mcp` | `192.168.1.10:6750` |
| `https://mcp.example.com/mcp` | `mcp.example.com` |
| `https://mcp.example.com:8443/mcp` | `mcp.example.com:8443` |

When checking Host, the server includes the bind address, `127.0.0.1` and
`localhost` with the configured port. A wildcard like `tower.local:*` requires
an explicit port. For **421 Invalid Host header**, check the exact value sent
by the client or forwarded by the proxy.

Origin checks run independently on every bind. Requests without an Origin
pass this check. For **403** with a browser client, add the page's origin to
`UNRAID_MCP_ALLOWED_ORIGINS`, for example `https://ui.example.com`. The default
allows HTTP and HTTPS on `localhost`, `127.0.0.1` and `[::1]` at the configured
port. A custom list replaces those defaults. A cross-origin browser client
also needs a proxy that supplies CORS headers.

## LAN HTTP

Plain HTTP exposes the token and tool results to anyone who can observe the
traffic. Use TLS or a tunnel on shared networks.

Start with the [Compose configuration](../README.md#docker-compose). To bind
to a specific LAN interface, add these lines to `.env`, substituting the
Docker host's address and DNS name.

```dotenv
UNRAID_MCP_PUBLISHED_ADDR=192.168.1.10
UNRAID_MCP_ALLOWED_HOSTS=tower.local:6750,192.168.1.10:6750
```

Run `docker compose up -d` and connect to `http://tower.local:6750/mcp`.
For direct HTTPS, mount a certificate and key and set
[`UNRAID_MCP_TLS_CERT` and `UNRAID_MCP_TLS_KEY`](configuration.md#server-settings).

## WireGuard

Connect through **Settings → VPN Manager** on Unraid. Route the Docker host's
LAN address through the tunnel and use the [LAN configuration](#lan-http).
Publishing on the LAN address still permits direct LAN connections unless
you restrict them separately.

## SSH tunnel

Keep the default Compose loopback binding. On the client machine, run the
following with your SSH login and Docker host.

```sh
ssh -N -L 6750:127.0.0.1:6750 user@tower.local
```

Leave SSH running and connect to `http://127.0.0.1:6750/mcp`.

## Tailscale

With Tailscale on the Docker host and Compose listening on loopback, run
`tailscale serve --bg http://127.0.0.1:6750` on the host. Use the HTTPS name
reported by Serve. For example, set
`UNRAID_MCP_ALLOWED_HOSTS=tower.example.ts.net`, recreate the container and
connect to `https://tower.example.ts.net/mcp` from the tailnet.

For per-container Tailscale on Unraid, enable **Use Tailscale** in the
container settings, authenticate the device and remove the LAN port mapping.
Configure **Serve** to forward HTTPS at `/` to `http://127.0.0.1:6750` in the
container's network namespace. Use the container's tailnet hostname in
**Allowed Hosts** and the client URL. Keep Funnel disabled to restrict access
to the tailnet.

## Reverse proxies

Terminate TLS at the proxy and restrict access to the upstream port. The
container logs a plaintext warning when the proxy handles HTTPS. Check that
clients cannot bypass the proxy. Preserve the Host and Authorization headers,
disable response buffering for SSE and allow long-running requests. For
[OAuth mode](configuration.md#oauth-mode), forward `/.well-known/oauth-protected-resource`
and its subpaths to the server too, and don't put a login page in front of either.

Streamable HTTP is stateless. Replicas need no session affinity. Legacy
clients can still send `initialize` and may hold an idle `GET /mcp` stream.
Use `/mcp` for all protocol versions. There are no separate `/sse` or
`/messages` endpoints.

### SWAG

1. Point `unraid-mcp.example.com` at SWAG in private DNS.
2. Put SWAG and `unraid-mcp` on a shared user-defined Docker network so the
   [proxy configuration](../deploy/swag/unraid-mcp.subdomain.conf) can resolve
   the container name. Otherwise set `$upstream_app` to a reachable host address.
3. Set `UNRAID_MCP_ALLOWED_HOSTS=unraid-mcp.example.com` on the MCP service
   and recreate it.
4. Install the configuration from the repository root and restart SWAG.

   ```sh
   cp deploy/swag/unraid-mcp.subdomain.conf /mnt/user/appdata/swag/nginx/proxy-confs/
   docker restart swag
   ```

5. Connect to `https://unraid-mcp.example.com/mcp`.

### Nginx Proxy Manager

This example has not been tested end to end. Add a **Proxy Host** for
`mcp.example.com` forwarding to the reachable MCP container over HTTP on port
6750. Request a certificate under **SSL** and enable **Force SSL**. For
streaming responses, use these **Advanced** settings.

```nginx
proxy_buffering off;
proxy_http_version 1.1;
proxy_read_timeout 3600s;
```

Set `UNRAID_MCP_ALLOWED_HOSTS=mcp.example.com` and connect to
`https://mcp.example.com/mcp`.

### Caddy and Traefik

For Caddy on the same host as the default Compose deployment, use this
Caddyfile entry.

```caddy
mcp.example.com {
    reverse_proxy 127.0.0.1:6750
}
```

For Traefik, preserve the original Host and leave buffering middleware off
this route. In both cases set `UNRAID_MCP_ALLOWED_HOSTS=mcp.example.com` and
connect to `https://mcp.example.com/mcp`.

## Monitoring and health checks

`GET /health` returns `200 {"status":"ok"}` without credentials or Host and
Origin checks. It checks process liveness only. Docker and Compose run
`python -m unraid_mcp.healthcheck` automatically. For uptime monitoring through
a proxy, request `https://mcp.example.com/health`.

For actual Unraid status, read `unraid://health` or call `get_health_summary`
through the authenticated MCP connection.
