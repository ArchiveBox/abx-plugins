# Shared Sonic index example

This Compose example runs Sonic for future shared search experiments. On first
start it generates a random password in `data/search_backend_sonic/password`
with mode 600 and keeps it across restarts. Set `SONIC_CHANNEL__AUTH_PASSWORD` to replace that password
explicitly; passwords must be one token without whitespace. Its
Sonic protocol listener binds to `127.0.0.1:5786`; use an authenticated tunnel
for remote access. Sonic uses its native password authentication and persists
the index in `data/search_backend_sonic/`.

ArchiveBox does not yet support shared results across servers. Before using
this index for multiple ArchiveBox servers, every indexed record needs a stable
server ID or server permalink alongside the snapshot UUID. Ingestion, updates,
and deletion must preserve that ownership so snapshots from different servers
cannot overwrite or remove each other.

Search must restrict records to the intended servers and their authorization
scope. The UI, CLI, and API must show which server owns each result and use that
server's snapshot URL and UUID when listing or opening it. A remote UUID must
never be resolved as a local snapshot. Sonic's object identifiers can carry an
existing server permalink or identifier; the application still needs to resolve
that identifier to the owning server and enforce visibility. This example does
not implement those ArchiveBox changes.
