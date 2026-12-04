# Storage

Inspect your collection at `/admin/storage/`, or choose **Storage** on the admin
home page. Uses [dfdu](https://dfdu.app/?face=gui)'s scanner with browser views
inspired by its desktop GUI: Files, Map, and Largest, disk and apparent sizes,
name filtering, hidden files, folder breadcrumbs, and file details. **Group By**
groups snapshot sizes by Date, Domain, and Plugin within the current folder.
Date expands as YYYY → MM → DD. Selecting a duplicate swaps the two positions, and clearing a selection restores
filesystem browsing. Grouping only changes the display. Double-click
a folder to open it, or select it and choose **Open folder**. **Rescan** refreshes
the cached inventory. Files are inspected without deletion or content downloads.

The plugin owns every route, template, asset, scan, and cache. ArchiveBox
supplies its existing authentication, admin context, and collection
configuration through `base.host.Host`. All routes require an active superuser.
Scans are rooted at `DATA_DIR`; URL paths select cached entries and cannot
select another scan root. Scans include local and network mounts inside the
collection; symlinks are not followed. Cleanup rules and shared-extent probing
are disabled to keep scans focused on filesystem metadata rather than file
contents. Unreadable entries, changed directories, and incomplete batches stop
the scan while retaining completed directory batches.

`STORAGE_ENABLED` defaults to true. `STORAGE_TIMEOUT` defaults to 300 seconds
without completing a directory, `STORAGE_THREADS` to 2, `STORAGE_BATCH_SIZE` to 1024 entries, and
`STORAGE_MEMORY_MB` to 256 MiB of combined worker/scanner resident memory.
`DFDU_BINARY` can select an existing dfdu 0.6.0. The plugin bundles upstream
0.6.0 executables for Linux (musl) and macOS, each on arm64 and amd64.
EnvProvider receives the matching `vendor/<os>/<arch>/` directory through its
existing `PATH` argument and checks the binary version with read-only discovery. No installer, Rust
toolchain, or binary download is needed. Executable hashes are recorded in
`vendor/SHA256SUMS`; the original release archive hashes are in
`vendor/ARCHIVE_SHA256SUMS`. The upstream MIT license is in `vendor/LICENSE`.

Opening the page reuses cached sizes for 12 hours (`STORAGE_CACHE_TTL=43200`)
or resumes an incomplete scan from its last completed directory. Cached files,
including sealed snapshots and historical days, are trusted without metadata checks.
Navigating away or closing the page stops the scan and retains its progress.
Switching tabs keeps the current scan running.
**Rescan** refreshes immediately, and **Cancel** stops it. The page holds an open
connection to a separate supervisor, so disconnecting also stops blocked
filesystem work. A collection-scoped OS lock prevents concurrent scans across
web workers. A lower-priority process lists one directory at a time. Breadth-first
listing counts users, days, domains, and snapshots; interleaved depth-first probes
sample up to 1000 snapshots and their plugin outputs. Sampled plugin shares
also estimate outputs in unexplored days, domains, and snapshots. When available,
the host's cached collection total anchors the remaining bytes; samples determine
their distribution while measured sizes stay unchanged. Averages at each level
estimate unexplored branches until measured counts and sizes replace them.
The first scan displays committed folders as they arrive, with estimated
sizes in italics and measured sizes in regular text. Leaf directories within `STORAGE_BATCH_SIZE` use dfdu.
Files alongside subdirectories or in larger directories use their filesystem
sizes. Pending directories and hard-link identities stay in SQLite. The active
scan's scratch directory is excluded when `TMP_DIR` is inside the collection.
Progress reports indexed items, completed
directories, elapsed time, and the current folder. **Cancel** stops the
worker and scanner. A supervisor enforces the directory timeout and
resident-memory limits;
Linux also caps each process's address space at four times the resident-memory
setting. The index is limited to 4 GiB. Native records are streamed into a
disposable SQLite WAL index under `TMP_DIR/storage/` (the system temporary directory
when unset). Views read the growing inventory without holding up directory writes. Directory pages return at most 256 entries and Largest
searches files below the selected folder. Disk sizes retain dfdu's allocation
and hard-link accounting. The capacity meter describes the filesystem containing
the collection at scan time. **Rescan** uses a CSRF-protected POST.

For rclone/S3 mounts, `--use-server-modtime` avoids per-object metadata requests
by using the backend upload time as the file modification time. Use normal
on-demand directory listing, or a narrowly scoped nonrecursive lookup. Configure
mount options according to your timestamp requirements; the plugin does not
change rclone settings. Completed inventories are local, so browsing and sorting
do not contact B2. Scanner limits do not limit the mount daemon's own
directory-cache memory.

`config.json` registers the plugin in the utility catalog alongside Network
Graph and Bandwidth. `screenshot.json` supplies the existing gallery collector
with the admin route and ready selector for desktop, tablet, and mobile images.

Upstream source and release artifacts:
[dfdu v0.6.0](https://github.com/jordond/dfdu/releases/tag/v0.6.0).
