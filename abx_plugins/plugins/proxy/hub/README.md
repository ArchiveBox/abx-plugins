# ArchiveBox Proxy

This plugin runs ArchiveBox Proxy's HTTP listener on loopback port 5785 and its
authenticated WireGuard listener on UDP port 5787. Each listener has its own cache.
Recording and archive replay are disabled, request cookies and authorization
headers separate cache entries, and responses with `Set-Cookie`, `private`, or
`no-store` are excluded. The configured 24-hour lifetime applies when the origin
does not specify a stricter cache policy.

## 🔀 ArchiveBox over WireGuard

- Set `network_mode: service:wireguard` to route ArchiveBox's capture tools through
  a WireGuard sidecar using their normal network sockets.
- Install the hub CA for wget, Python, Node and Chrome. The hub checks upstream
  certificates and caches eligible responses.
- One proxy instance generates one WireGuard peer. Multiple containers can share
  a sidecar; separate worker hosts need separate proxy instances/client identities.
  Reusing a peer on different hosts makes its endpoint roam between them.
- Keep the peer configuration private. It grants a trusted worker network access
  through the hub, including non-HTTP traffic; `--public-only` checks HTTP requests.

```mermaid
flowchart LR
    A["ArchiveBox<br/>network_mode: service:wireguard"] --> W["WireGuard sidecar"]
    W -->|Encrypted UDP 5787| H["Proxy plugin<br/>archivebox-proxy --wireguard"]
    H -->|HTTPS + WireGuard cache| S["Upstream websites"]
```

### 1. Start the hub

The hub enables installed plugins by default. To choose a subset, include `proxy`
in `/opt/archivebox.hub/.env`:

```dotenv
HUB_BASE_URL=https://hub.yourdomain.com
HUB_PLUGINS_ENABLED=gatus,tlsnotary,favicon,proxy
# ... include any other plugin deployments needed by this hub.
# The proxy derives its client endpoint from HUB_BASE_URL and its port 5787.
# For a different UDP hostname, set the proxy endpoint and advertised URL:
# PROXY_WIREGUARD_ENDPOINT=vpn.yourdomain.com:5787
# HUB_SERVICE_URLS={"proxy-wireguard":"wireguard://vpn.yourdomain.com:5787"}
```

- `proxy` starts both HTTP CONNECT and WireGuard listeners independently of Tailscale.
- Point the endpoint directly at the hub and allow inbound **UDP 5787**.
- UDP reaches the proxy directly. nginx/Cloudflare HTTP ingress handles web services.

Start the hub and export the generated client configuration and public CA:

```console
cd /opt/archivebox.hub
docker compose up -d --build
docker compose exec hub archivebox-hub status
umask 077
docker compose -p archivebox-hub-plugins -f data/compose.json cp \
  proxy-wireguard:/data/ca/proxelar-wg.conf ./wg0.conf
docker compose -p archivebox-hub-plugins -f data/compose.json exec -T proxy-wireguard \
  archivebox-proxy --data /data --export-ca > proxy-ca.crt
chmod 600 wg0.conf
```

- Substitute your Compose project name if changed from `archivebox-hub`.
- Securely transfer `wg0.conf` and the public `proxy-ca.crt` to the worker.
- Preserve `data/proxy/` for HTTP state and `data/proxy/wireguard/` for WireGuard
  state, including their separate CA and private keys. Both run as UID/GID **911:911**;
  the hub prepares these directories with matching ownership.
- For standalone use of this plugin's Compose file, first run
  `mkdir -p ./data/proxy/wireguard && sudo chown -R 911:911 ./data/proxy`.

### 2. Configure the worker

Use Linux with Docker and kernel WireGuard support:

```text
archivebox/
    docker-compose.yml
    Dockerfile
    proxy-ca.crt
    resolv.conf
    wireguard/wg_confs/wg0.conf
    data/
```

- Put the exported config at `wireguard/wg_confs/wg0.conf`, mode **600**.
- Keep its `DNS = 10.0.0.1` and `AllowedIPs = 0.0.0.0/0, ::/0` settings.
- Omit `PEERS` to use [LinuxServer's client mode](https://docs.linuxserver.io/images/docker-wireguard/).
- Save this `resolv.conf`: a shared network namespace shares routes, while each
  container keeps its own DNS file.

```text
nameserver 10.0.0.1
```

Exclude credentials and archives from Docker builds with `.dockerignore`:

```text
*
!Dockerfile
!proxy-ca.crt
```

Save this `Dockerfile` to trust the hub CA:

```dockerfile
FROM archivebox/archivebox:dev
USER root
RUN apt-get update && apt-get install -y --no-install-recommends libnss3-tools && rm -rf /var/lib/apt/lists/*
# WireGuard has no MAC address. Apply the published fix to older images;
# reverse-check accepts images that already contain this exact fix.
ADD https://github.com/ArchiveBox/ArchiveBox/commit/b5be932d9d8b5983a08c2e5fcdff56c530ba5a61.patch /tmp/wireguard.patch
RUN cd "$(uv run --no-project python -c 'import archivebox; from pathlib import Path; print(Path(archivebox.__file__).resolve().parent.parent)')" \
    && (git apply --reverse --check /tmp/wireguard.patch 2>/dev/null || git apply /tmp/wireguard.patch) \
    && rm /tmp/wireguard.patch
COPY proxy-ca.crt /usr/local/share/ca-certificates/archivebox-hub.crt
RUN update-ca-certificates
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    CURL_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    NODE_EXTRA_CA_CERTS=/usr/local/share/ca-certificates/archivebox-hub.crt
```

Save this `docker-compose.yml`. Its command imports the CA into Chrome's NSS
store as the runtime user. The sidecar publishes their shared web port.

```yaml
services:
  wireguard:
    image: lscr.io/linuxserver/wireguard:1.0.20260223-r0-ls131
    cap_add: [NET_ADMIN]
    sysctls: {net.ipv4.conf.all.src_valid_mark: "1"}
    volumes:
      - ./wireguard:/config
      - ./proxy-ca.crt:/proxy-ca.crt:ro
    ports: ["127.0.0.1:5797:5797"]
    healthcheck:
      test: [CMD-SHELL, "test -f /run/activeconfs && curl --fail --silent --show-error --max-time 10 --cacert /proxy-ca.crt https://news.ycombinator.com/y18.svg >/dev/null"]
      interval: 30s
      timeout: 15s
      retries: 3
      start_period: 15s
    restart: unless-stopped

  archivebox:
    build: .
    network_mode: service:wireguard
    depends_on: {wireguard: {condition: service_healthy}}
    volumes:
      - ./data:/data
      - ./resolv.conf:/etc/resolv.conf:ro
    environment:
      CHECK_SSL_VALIDITY: "true"
      CHROME_CHECK_SSL_VALIDITY: "true"
      WGET_CHECK_SSL_VALIDITY: "true"
    command:
      - /bin/sh
      - -ec
      - |
        mkdir -p "$${HOME}/.pki/nssdb"
        if [ ! -f "$${HOME}/.pki/nssdb/cert9.db" ]; then
          certutil -N -d "sql:$${HOME}/.pki/nssdb" --empty-password
        fi
        certutil -A -d "sql:$${HOME}/.pki/nssdb" -n archivebox-hub -t 'C,,' -i /usr/local/share/ca-certificates/archivebox-hub.crt
        exec archivebox server --init 0.0.0.0:5797
    shm_size: 1gb
    restart: unless-stopped
```

### 3. Archive and verify

Start the stack, finish setup at `http://127.0.0.1:5797`, and add a live URL in
the UI or CLI:

```console
docker compose up -d --build
docker compose exec wireguard wg show wg0
docker compose exec --user archivebox archivebox \
  archivebox add --plugins=title,wget,screenshot 'https://news.ycombinator.com/'
```

- Open the snapshot to verify saved HTML and screenshot output.
- Hub `data/proxy/wireguard/proxy.log` records `MISS`, `STORED`,
  and `HIT`. HN's front page is private; its public `/y18.svg` exercises cache reuse.
- Stop/recreate both worker services together: `docker compose down && docker compose up -d`.
  Startup waits for tunnel health. Keep its routes installed while captures run;
  Compose does not stop ArchiveBox if those routes are manually removed.
- After changing the hub endpoint, recopy its regenerated `wg0.conf` and restart
  the worker stack. Existing keys stay stable. After changing the CA, also copy
  the public certificate and rebuild the worker image.

![Hacker News captured through the WireGuard sidecar](assets/hn-wireguard.png)

Verified with a real Hacker News capture through WireGuard: `title`, `wget`
(HTML, assets and WARC), and `screenshot` succeeded with TLS verification enabled.

## 🌐 HTTP proxy

- The `proxy` plugin provides HTTP CONNECT on hub loopback `127.0.0.1:5785`.
- Remote workers connect through SSH or explicitly configured Tailscale Serve.
- Export the CA from `proxy`, which has separate state from `proxy-wireguard`.
- Configure `HTTP_PROXY`/`HTTPS_PROXY` and trust that CA in the client.

To expose this listener to your tailnet, run both independent plugins and
[enroll Tailscale](../../tailscale/hub/README.md). Then opt in explicitly:

```console
docker compose -p archivebox-hub-plugins -f data/compose.json exec tailscale \
  tailscale serve --bg --tcp=5785 tcp://proxy:8080
```

- Permit the intended peers to reach TCP 5785 in your tailnet access policy.
- Clients use `http://<tailscale-hostname>:5785`; selecting an exit node is separate.
- `--bg` persists Serve configuration. The proxy and Tailscale work independently
  until the operator configures this forwarding.
- Optionally advertise that client URL using the generic hub setting
  `HUB_SERVICE_URLS={"proxy":"http://archivebox-hub:5785"}`.
