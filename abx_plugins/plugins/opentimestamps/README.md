# OpenTimestamps

Opt-in Bitcoin timestamping of the completed `hashes/hashes.json` manifest. Uses
only CLI arguments, environment configuration, sibling files, shared base helpers,
and the upstream `ots` CLI. No ArchiveBox database or abx-dl imports are required.

The stamped bytes include the Merkle root **and** the file paths, hashes, sizes,
and metadata. The client sends only a blinded commitment to the configured calendars.
See [the archive trust chain](https://tlsnotary.archivebox.io/) for how the evidence
fits together, and the [upstream client](https://github.com/opentimestamps/opentimestamps-client)
for OpenTimestamps commands.

## Run with abx-dl

From an environment with abx-dl installed:

```console
abx-dl install opentimestamps
OPENTIMESTAMPS_ENABLED=true abx-dl dl \
  --plugins=wget,hashes,opentimestamps --dir=/path/to/snapshot 'https://example.com/'
```

To include a new TLSNotary capture, install `tlsnotary` too and select it:

```console
TLSNOTARY_ENABLED=true OPENTIMESTAMPS_ENABLED=true abx-dl dl \
  --plugins=title,tlsnotary,hashes,opentimestamps \
  --dir=/path/to/snapshot 'https://news.ycombinator.com/'
```

TLSNotary remains optional; OpenTimestamps does not require Chrome or TLSNotary.
Its `required_plugins` declares only `hashes`.

## Run the hooks directly

Install this plugin package and `uv tool install opentimestamps-client==0.7.2`.
After your capture hooks finish, run these from any working directory, with
`PLUGIN_ROOT` pointing to the installed `abx_plugins/plugins` directory:

```console
export SNAP_DIR=/path/to/snapshot
export HASHES_ENABLED=true OPENTIMESTAMPS_ENABLED=true
"$PLUGIN_ROOT/hashes/hooks/on_Snapshot__93_hashes.py" --url='https://example.com/'
"$PLUGIN_ROOT/opentimestamps/hooks/on_Snapshot__99_opentimestamps.py" --url='https://example.com/'
```

Hooks accept the usual `--snapshot-id` / `--depth` arguments without requiring
those values. `--url` identifies the hook invocation; it is not sent to calendars.

## Ordering and filesystem contract

`on_Snapshot__92_tlsnotary.js` → `on_Snapshot__93_hashes.py` →
`on_Snapshot__99_opentimestamps.py`. All three are foreground hooks: the next one
starts after the previous process exits.
It declares `wait_for_background_cleanup` so supported runners flush and stop
snapshot monitors after TLSNotary finishes and before the manifest is generated.

TLSNotary writes `tlsnotary/receipt.json`, `response.http`, and `metadata.json`
directly. Hashes includes those files after capture finishes. Runner command,
PID, and stdout/stderr artifacts are execution bookkeeping and are excluded.

Hashes removes `hashes.sha256` when it starts (including disabled/failed runs),
then atomically replaces `hashes.json` and finally publishes its SHA-256 in
`hashes.sha256`. OpenTimestamps requires that checksum to match before submission
and checks the pair again afterward. Missing, partial, or changed manifests fail
explicitly; the plugin neither runs hashes itself nor waits for arbitrary stale
files. Direct callers must finish producers, run hashes successfully, and then
run OpenTimestamps. Concurrent writers/runs in the same snapshot are unsupported.

The manifest is created after the foreground captures, declared downloads, and
snapshot monitor cleanup finish. Shared browser/session state (`chrome/`,
`.persona/`, `.abx-dl/`) and the root runner `index.jsonl` are excluded because
they can change after this snapshot finishes. Archived responses, certificates,
TLSNotary evidence, and retained screencast frames remain included.
`hashes/` and `opentimestamps/` are excluded from hashing to avoid circular
commitments and recursive inclusion of prior timestamp proofs.

## Configuration

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `OPENTIMESTAMPS_ENABLED` | `false` | Opt in to remote calendar submission. |
| `OPENTIMESTAMPS_BINARY` | `ots` | Upstream Python client executable. |
| `OPENTIMESTAMPS_TIMEOUT` | `60` | Hook budget in seconds, including submission. |
| `OPENTIMESTAMPS_CALENDARS` | Upstream client's four HTTPS pool URLs | JSON array of calendar URLs. |
| `OPENTIMESTAMPS_REQUIRED_CALENDARS` | `2` | Required successful calendar replies. |

The default pool matches the pinned OpenTimestamps client: `a.pool.opentimestamps.org`,
`b.pool.opentimestamps.org`, `a.pool.eternitywall.com`, and `ots.btc.catallaxy.com`.
Requiring two replies from four calendars preserves the proof quorum while allowing
an individual calendar to be unavailable; requiring both of only two removed that
upstream redundancy. Submissions run concurrently, without retries.

For one self-hosted calendar, configure both its URL and a required count of one.
No API key or Bitcoin wallet is needed for submission. `HASHES_ENABLED` must be
true; it is inherited from the hashes config, not duplicated here. Disabled
OpenTimestamps emits `skipped`; missing prerequisites and network errors emit
`failed` with a nonzero exit status. The hook does not retry failed submissions.

## Outputs and verification

`opentimestamps/` contains:

- `hashes.json`: relative symlink to `../hashes/hashes.json`; no copied manifest.
- `hashes.json.ots`: detached proof for the exact manifest file bytes.
- `submission.json`: local submission times, configured calendars, required replies,
  manifest digest, random nonce, submitted digest, pending attestation URIs, proof size.
- `proof-info.txt`: the upstream client's saved proof operation tree.

The result points to `opentimestamps/hashes.json.ots`. Outputs use fixed paths and
successful reruns overwrite them silently. Temporary stamping happens outside the
snapshot; failed submissions preserve previous outputs. Normal capture ordering
finalizes producer outputs before hashing and stamping. Changing the hashes
manifest afterward invalidates its timestamp proof; the symlink tracks that same file.

The full template shows the actual manifest fields, hash inputs, recipients and
local submission metadata. It verifies the local digest calculation, not Bitcoin
confirmation. `submission.json` is a local record, not a signed calendar receipt.

To inspect, upgrade and verify with the upstream client from `opentimestamps/`:

```console
ots info hashes.json.ots
ots upgrade hashes.json.ots
ots verify hashes.json.ots
```

Custom calendars may require `ots -l https://your-calendar.example upgrade ...`.
Verification with the upstream client normally uses your Bitcoin node. Keep the
manifest alongside its proof. The complete explanation of TLS certificates,
TLSNotary, archive hashes, and timestamps lives at
[tlsnotary.archivebox.io](https://tlsnotary.archivebox.io/).

## Tests

From the abx-plugins repository, using its development environment:

```console
uv run pytest abx_plugins/plugins/opentimestamps/tests -q
```

Tests use real hook subprocesses, the real signed TLSNotary fixture, a real
OpenTimestamps client installation, and public calendar submissions. Network or
calendar failures fail the live test; no calendar responses are mocked.
