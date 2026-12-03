# Storage

Inspect your collection at `/admin/storage/`, or choose **Storage** on the admin
home page. Uses [dfdu](https://dfdu.app/?face=gui)'s scanner with browser views
inspired by its desktop GUI: Files, Map, and Largest, disk and apparent sizes,
name filtering, hidden files, folder breadcrumbs, and file details. Double-click
a folder to open it, or select it and choose **Open folder**. **Rescan** refreshes
the cached inventory. Files are inspected without deletion or content downloads.

The plugin owns every route, template, asset, scan, and cache. ArchiveBox supplies
its existing authentication, admin context, and collection configuration through
`base.host.Host`. All routes require an active superuser. Scans are rooted at
`DATA_DIR`; URL paths select cached entries and cannot select another scan root.
Scans include local and network mounts inside the collection; symlinks are not
followed. Cleanup rules and shared-extent probing are disabled to keep scans
focused on filesystem metadata rather than file contents.
Unreadable entries and incomplete scans are reported using dfdu's native counts.

`STORAGE_ENABLED` defaults to true. `STORAGE_TIMEOUT` defaults to 300 seconds,
and `STORAGE_THREADS` to 2. `DFDU_BINARY` can select an existing dfdu 0.6.0.
The plugin bundles upstream 0.6.0 executables for Linux (musl) and macOS,
each on arm64 and amd64. EnvProvider receives the matching `vendor/<os>/<arch>/`
directory through its existing `PATH` argument and checks the binary version.
No installer, Rust toolchain, or binary download is needed. Executable hashes
are recorded in `vendor/SHA256SUMS`; the original release archive hashes are in
`vendor/ARCHIVE_SHA256SUMS`. The upstream MIT license is in `vendor/LICENSE`.

The first page visit starts a background scan. A collection-scoped OS lock
prevents concurrent scans across web workers. Native NDJSON records are streamed
into a disposable SQLite index under `TMP_DIR/storage/` (the system temporary
directory when unset). Only completed output replaces the previous inventory;
a failed refresh preserves it. Directory pages return at most 256 entries and
Largest searches files below the selected folder. Disk sizes retain dfdu's
allocation and hard-link accounting. The capacity meter describes the
filesystem containing the collection. **Rescan** uses a CSRF-protected POST.

For rclone/S3 mounts, `--use-server-modtime` avoids per-object metadata requests
by using the backend upload time as the file modification time. A recursive
`vfs/refresh` through rclone's existing RC endpoint primes its directory cache
with a bulk listing. Configure those mount options according to your timestamp
requirements; the plugin does not change rclone settings. Completed inventories
are local, so browsing and sorting do not contact B2.
Refresh subfolders separately on large collections to bound rclone's memory use.

`config.json` registers the plugin in the utility catalog alongside Network
Graph and Bandwidth. `screenshot.json` supplies the existing gallery collector
with the admin route and ready selector for desktop, tablet, and mobile images.

Upstream source and release artifacts:
[dfdu v0.6.0](https://github.com/jordond/dfdu/releases/tag/v0.6.0).
