# Run your own TLSNotary verifier

This directory is a complete Docker Compose deployment. Copy it to your server;
it needs no ArchiveBox checkout, Node installation, Rust toolchain, or files from
its parent directory. The gateway serves the public verification UI and signs
compact receipts after the pinned official TLSNotary verifier completes MPC.

Install Docker with Compose v2.26 or newer and curl. The published gateway and official
verifier images are amd64, so an ARM host needs Docker's amd64 emulation. Allow up to 3 GiB
for the verifier, 256 MiB for the gateway, and another 128 MiB for cloudflared
when using the `public` profile, plus memory for the host OS. One session runs at a
time by default; another receives HTTP 503 until it finishes or closes. This
prevents overlapping proof allocations in the shipped 3 GiB verifier budget.
`TLSNOTARY_MAX_SESSIONS` accepts a positive integer for deployments with separately
measured capacity; host headroom alone cannot establish the verifier's capacity.
Serialization does not guarantee that every individual proof fits its memory cap.
The gateway also requires 1 GiB of available host RAM
plus free disk-backed swap per admitted session; increase this reserve with
`TLSNOTARY_MIN_AVAILABLE_MEMORY_MB` for larger proofs. The verifier runs in a
separate container, so its budget cannot be inferred from the gateway's cgroup.
While proofs run, the gateway closes their connections if host headroom drops
below 512 MiB. Zram is not additional disk-backed capacity. These checks reduce
host OOM risk; they do not replace container limits or reserve memory against
unrelated processes. This is experimental public-service software.

## Start locally

From this directory, run Docker Compose. The gateway listens on loopback port
5781 and reads `/data/signing.pem` from the mounted `./data/tlsnotary/` directory.
ArchiveBox Hub supplies its shared `HUB_DATA_DIR`, keeping the same relative
`tlsnotary/` directory under the hub's `data/`. On first startup, `signing-key`
creates an Ed25519 key with mode 600. The gateway runs as UID/GID 911 with all
Linux capabilities dropped. Existing keys retain their bytes and public identity;
the initializer updates their ownership to 911 and their permissions to 600.
For an existing deployment, move `state/signing.pem` to
`data/tlsnotary/signing.pem` before starting. Back up that file securely;
replacing it changes which receipts your server can sign. Optional image and
capacity settings are listed in `.env.example`.

Run `docker compose pull && docker compose up -d --no-build`, then check
`curl -fsS http://127.0.0.1:5781/health` and
`curl -fsS http://127.0.0.1:5781/key` once the gateway is ready.
Open <http://127.0.0.1:5781/> for the verification UI. Select `receipt.json` and
`response.http` together; signature and response validation run in the browser,
without uploading those files. Compose intentionally disables persistent Docker
logging, so `docker compose logs` cannot retrieve historical lifecycle errors.
For temporary observation of future gateway lifecycle messages, use
`docker attach --no-stdin --sig-proxy=false <gateway-container>`; find the container
name with `docker compose ps`. Disconnecting this observer does not stop the
gateway. Do not attach to the verifier, whose output may contain transcript data.
Gateway lifecycle lines include a random per-session log ID, a short hash of the
client's random receipt ID matching the hook's correlation line, the control,
verifier, or proxy channel, socket close direction/code, and byte counts. They
contain no request or response bytes. Match lines by log ID to distinguish a
gateway limit, upstream close, and browser close after a failed proof; a close
code of 1005 alone does not identify the initiator.

`docker compose config --quiet` checks the configuration before startup.
`docker compose down` stops the service without deleting `data/tlsnotary/`.
For upgrades, replace the Compose configuration from the release and run
`docker compose pull && docker compose up -d --no-build`. The normal abx-plugins
release publishes `ghcr.io/archivebox/tlsnotary-gateway` after full CI passes, from
that exact commit and its npm lock. Tags are `latest`, the package version, and
`sha-<full-commit>`. Set `TLSNOTARY_GATEWAY_IMAGE` to a published tag or digest
to pin a deployment. No server-side source build is needed. The signing state
remains mounted read-only.

The Dockerfile remains available for development and the real integration tests;
those tests build the current source with an isolated Compose override before
publication. Signing state is excluded from its build context.

## Publish through Cloudflare Tunnel

The optional `public` profile includes cloudflared. Create a tunnel in your own
Cloudflare account. Copy `cloudflared.yaml.example` to `cloudflared.yaml`, replace
`YOUR_TUNNEL_UUID` and `tlsnotary.example.com`, and place the tunnel's credentials
JSON at `cloudflared/credentials.json`. The cloudflared container runs as UID/GID
65532; ensure that identity can read the credentials file (for example, owner
65532:65532 with mode 600). Keep the containing directory traversable.

Route the public hostname's DNS to that tunnel before advertising it. Start with
`docker compose --profile public pull && docker compose --profile public up -d --no-build`. Check
`https://YOUR_HOSTNAME/health`, `/key`, and `/` from outside the server.
Alternatively, use any HTTPS reverse proxy in front of `127.0.0.1:5781` that
supports WebSockets and connections lasting at least 180 seconds.

Our public hostname is `tlsnotary.archivebox.io`, a proxied CNAME to
`tlsnotary.zervice.io`. The existing Cloudflare Tunnel accepts both hostnames and
routes them to the same gateway container. The shipped `cloudflared.yaml` records
both ingress entries; use the example for a new deployment. Credentials, `.env`,
and signing state are ignored by Git.

## Point the plugin at your instance

The plugin's `config.json` defines `TLSNOTARY_VERIFIER_URL`; its default is
`https://tlsnotary.archivebox.io`. Set it to your HTTPS endpoint and set
`TLSNOTARY_TRUSTED_KEY` to the `publicKey` from your server's `/key` response,
obtained over an independently trusted connection. Enable `TLSNOTARY_ENABLED=true`.
These can be normal ArchiveBox config values or environment variables for abx-dl.
No change to ArchiveBox or abx-dl code is needed.

The bundled public key belongs to our service. A self-hosted signing key must have
its own explicitly configured trusted public key. Distribute that public key to
people verifying your receipts; a key found only inside an untrusted archive is
not an authentication anchor. The UI served by your gateway automatically pins
your server's public key. The plugin uses the same verifier code from `web/`.

## Privacy and scope

The plugin reveals the destination hostname, traffic sizes/timing, and fixed HTTP
protocol markers. URL paths/queries, cookies, response headers, and page content
remain private during the MPC protocol. The signed receipt contains a blinded
SHA-256 commitment; response bytes live once in the local `response.http` file.
The viewer trusts your server and its clock. It does not prove that the server
operator cannot collude, or authenticate unrelated WACZ/DOM outputs automatically.

The public gateway accepts no authentication. It limits active sessions, allocation
sizes, bandwidth buffering and session lifetime, and connects only to public IPv4
addresses on port 443. The verifier and webhook listener stay on a private Docker
network; do not expose them separately. Receipts are held in memory for up to one
hour for collection by clients, not stored as a public archive. There is no durable
capture database in the server. Keep the gateway's signing key and tunnel
credentials private and monitor resource use for your deployment.

## Educational diagram

The verification page includes a self-hosted, scrub-able network exchange below
the file verifier. Its HTML, SVG and JavaScript need no dependencies or build step. The diagram never reads selected capture files and is not a live
proof. See [visualization/README.md](visualization/README.md) to rebuild it.
