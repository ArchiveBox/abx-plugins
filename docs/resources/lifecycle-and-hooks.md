# Lifecycle and hooks

ArchiveBox and `abx-dl` use the same [hook catalog](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/plugins/hooks.py). Each hook is an executable. Its filename tells the runner when to start it.

For example, [`on_Snapshot__54_title.js`](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/title/on_Snapshot__54_title.js) runs for each selected snapshot. The number `54` sets its start order within the Snapshot event. [Chrome navigation](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/chrome/on_Snapshot__30_chrome_navigate.js) starts earlier, at `30`.

## From crawl setup to saved files

1. **Crawl setup.** `on_CrawlSetup__*` hooks prepare shared resources before capture. A setup hook can start a browser or write files under `CRAWL_DIR/<plugin>/`.
2. **Snapshot capture.** `on_Snapshot__*` hooks work under `SNAP_DIR/<plugin>/`. Title reads the Chrome session from `../chrome/`, checks the page’s sharing metadata and rendered title, then saves the result in `title/title.txt` under the snapshot directory.
3. **Cleanup.** Hooks that need completed files can declare `wait_for_background_cleanup: true`. [Hashes](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/hashes/config.json) uses this setting so its manifest includes files written as background monitors finish.

## Background hooks

The runner waits for a foreground hook to exit. For a [`.bg.` hook](https://github.com/ArchiveBox/abx-dl/blob/main/abx_dl/models.py), the first line on standard output signals readiness. Later hooks can then start while it continues working. The labels `.finite.` and `.daemon.` describe the expected lifetime. Only `.bg.` changes how the runner starts the hook.

## Results

Crawl setup communicates through files, sockets and running processes. Snapshot hooks can emit `Snapshot` and `Tag` records before a final `ArchiveResult`. Write each record as one line of JSON on standard output and send diagnostics to standard error.

The result status distinguishes `succeeded`, `noresults` and `skipped` even though all three exit with code zero. A failed hook reports `failed` and exits with a nonzero code.

See [Runtime configuration](runtime-configuration.md) and the [hook JSONL interface](https://github.com/ArchiveBox/abx-plugins#hook-jsonl-interface).
