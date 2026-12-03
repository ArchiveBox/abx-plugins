# Tailscale

This optional hub service joins your tailnet, advertises an exit node, and makes
ArchiveBox Proxy available at `http://archivebox-hub:5785`. Tailscale Serve forwards
raw TCP to `proxy:8080`, preserving HTTP CONNECT for HTTPS proxy clients. Tailnet
access rules control who can connect; no host port or Tailscale Funnel is enabled.

On a Linux Docker host with `/dev/net/tun`, add these settings to the hub's `.env`:

```dotenv
HUB_PLUGINS_ENABLED=gatus,tlsnotary,favicon,proxy,tailscale
# ... include any other plugin deployments needed by this hub.
TS_HOSTNAME=archivebox-hub
TS_AUTHKEY=tskey-auth-REPLACE_WITH_YOUR_AUTH_KEY
```

Use an [auth key](https://tailscale.com/kb/1085/auth-keys) for the intended tailnet,
then run `docker compose up -d --build` in the hub checkout. Keep both `proxy` and `tailscale` in
`HUB_PLUGINS_ENABLED` to provide the exit node and proxy access. The node identity persists in
`data/plugins/tailscale/hub/data/`; `TS_AUTH_ONCE=true` reuses it after restart.
Remove `TS_AUTHKEY` from `.env` after enrollment and recreate the hub container to
remove the key from its environment. Without an auth key, the Tailscale container
prints a browser login URL; complete login during its startup window.

In the Tailscale admin console, approve this machine's advertised exit node and
allow the intended users to reach this machine on TCP port 5785. Allow exit-node
access in your tailnet policy as described in the
[exit-node instructions](https://tailscale.com/kb/1103/exit-nodes). Workers can then
select `archivebox-hub` as their exit node in Tailscale. An exit node routes traffic;
workers use the cache only when they configure the HTTP proxy explicitly.

Export the proxy's public CA from the hub's generated Compose project:

```bash
docker compose -p archivebox-hub-plugins -f data/compose.json exec -T proxy \
  archivebox-proxy --data /data --export-ca > proxy-ca.pem
```

Copy `proxy-ca.pem` to each worker and trust it for that worker's HTTP client.
Use the node's full MagicDNS name or Tailscale IP if the short hostname is not
available. For example:

```bash
export HTTP_PROXY=http://archivebox-hub:5785
export HTTPS_PROXY=http://archivebox-hub:5785
curl --cacert proxy-ca.pem https://news.ycombinator.com/
```

The proxy keeps its 24-hour cache policy, all-request-header cache keys, upstream
cache restrictions, and public-destination checks. Requests with different
cookies or authorization remain separate; responses carrying `Set-Cookie` are
not reused. Protect both the Tailscale state and proxy CA private key when backing
up the hub. Verify connectivity from an enrolled worker after approving access.
