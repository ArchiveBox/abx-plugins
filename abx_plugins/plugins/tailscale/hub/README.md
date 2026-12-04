# Tailscale

This hub service joins your tailnet and advertises an exit node. Workers can
route their outbound traffic through the hub's internet connection. Tailscale
runs independently of the other hub plugins.

Use a Linux Docker host with `/dev/net/tun`. The container enables IP forwarding
and uses `NET_ADMIN` to manage the Tailscale interface and routes in its own
network namespace.

All discovered hub plugins are enabled by default. For unattended enrollment,
add these settings to the hub's `.env`:

```dotenv
TS_HOSTNAME=archivebox-hub
TS_AUTHKEY=tskey-auth-REPLACE_WITH_YOUR_AUTH_KEY
```

Use an [auth key](https://tailscale.com/kb/1085/auth-keys) for the intended tailnet,
then run `docker compose up -d --build` in the hub checkout. If you choose a
`HUB_PLUGINS_ENABLED` list, include `tailscale` alongside any other plugins you
want, such as `gatus,tlsnotary,favicon,...`. The node identity persists in
`data/tailscale/`, mounted at `/data`; `TS_AUTH_ONCE=true` reuses it after restart.
Remove `TS_AUTHKEY` from `.env` after enrollment and recreate the hub container to
remove the key from its environment. Without an auth key, the Tailscale container
prints a browser login URL; complete login during its startup window.

In the Tailscale admin console, approve this machine's advertised exit node.
Allow exit-node access in your tailnet policy as described in the
[exit-node instructions](https://tailscale.com/kb/1103/exit-nodes). Workers can then
select `archivebox-hub` as their exit node in Tailscale. Use its full MagicDNS
name or Tailscale IP if the short hostname is unavailable.

Inspect the enrolled node from the hub checkout:

```bash
docker compose -p archivebox-hub-plugins -f data/compose.json exec tailscale tailscale status
```

Protect the Tailscale state when backing up the hub. Verify internet access from
an enrolled worker after approving the exit node. To share a local service with
tailnet users, configure [Tailscale Serve](https://tailscale.com/kb/1242/tailscale-serve)
explicitly. The [proxy deployment instructions](../../proxy/hub/README.md)
describe forwarding the optional HTTP proxy while preserving HTTP CONNECT.
