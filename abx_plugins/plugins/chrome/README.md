# chrome

Launches or adopts a Chromium/CDP browser session and publishes a stable session contract for all browser-backed extractors.

The important rule is:

- browser readiness is defined by the published `chrome/` session markers
- browser liveness is verified through CDP
- `chrome.pid` is only ownership/cleanup metadata for local processes

This plugin now supports two execution modes:

- `CHROME_ISOLATION=crawl`
  - one browser session per crawl
  - each snapshot gets its own tab in that browser
- `CHROME_ISOLATION=snapshot`
  - one browser session per snapshot
  - the snapshot owns the browser directly

It also supports two session sources:

- launch a local Chromium process
- adopt an existing browser via `CHROME_CDP_URL`

## Why This Exists

Most browser extractors only need:

- a connectable CDP endpoint
- a concrete page target
- sometimes loaded extensions
- sometimes a configured downloads directory

They should not need to know:

- whether the browser is local or remote
- whether the browser was launched by the Chrome plugin or provided externally
- whether the browser is crawl-scoped or snapshot-scoped

The Chrome plugin publishes those details behind a shared `chrome/` session directory and `chrome_utils.js`.

## Config

Defined in [config.json](./config.json).

The browser dependency pins an official stable Chrome for Testing release in
`config.json`. abxpkg installs and caches it through Puppeteer, including Linux
system dependencies. Both version bounds match the pin so an existing newer
development build cannot satisfy the dependency. Update the pin only after
checking the official Chrome for Testing stable-channel manifest; the runtime
test verifies the actual executable version and a real browser session.
CI and users do not need a browser-provider setting. An explicit `CHROME_BINARY`
path selects an existing browser, and `CHROME_CDP_URL` adopts a running browser.
The Playwright install arguments remain available for explicitly selected
provider configurations; it is not an automatic fallback to a development build.

### Core session options

| Variable           | Default    | Meaning                                                                                                                                         |
| ------------------ | ---------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `CHROME_ENABLED`   | `true`     | Enable browser-backed archiving.                                                                                                                |
| `CHROME_BINARY`    | `chromium` | Managed stable Chrome for Testing, or an explicitly configured local browser path.                                                              |
| `CHROME_CDP_URL`   | `""`       | Adopt an already-running browser instead of launching a local one. Accepts WS or HTTP CDP endpoints.                                            |
| `CHROME_IS_LOCAL`  | `true`     | Whether the owned browser process is local and should publish `chrome.pid`. If `CHROME_CDP_URL` is set, runtime behavior is external/non-local. |
| `CHROME_KEEPALIVE` | `false`    | Leave the browser running after cleanup. The owning launch daemon stays alive to reap owned export tabs.                                      |
| `CHROME_ISOLATION` | `crawl`    | `crawl` for one browser per crawl, `snapshot` for one browser per snapshot.                                                                     |

### Runtime browser options

Provider export pages use separate background targets in the capture page's existing browser context; anonymous exports that would overwrite local document storage can use a disposable isolated context. They never replace the snapshot's `target_id.txt` or navigate its main page. The snapshot tab daemon closes registered export targets when their provider exits, their hook deadline expires (at most 60 minutes), or the snapshot finishes. The existing browser launch daemon provides the same cleanup if the snapshot tab daemon is killed, including with `CHROME_KEEPALIVE=True`; normal launch-daemon cleanup drains owned export tabs before leaving that browser alive. Providers also close their export pages immediately after use. Cleanup matches exact browser and target ownership, including a unique creation intent if a provider crashes before recording its new target ID.

| Variable                    | Default     | Meaning                                      |
| --------------------------- | ----------- | -------------------------------------------- |
| `CHROME_TIMEOUT`            | `60`        | General Chrome operation timeout in seconds. |
| `CHROME_PAGELOAD_TIMEOUT`   | `60`        | Navigation/page-load timeout in seconds.     |
| `CHROME_WAIT_FOR`           | `load`      | Puppeteer navigation completion condition.   |
| `CHROME_DELAY_AFTER_LOAD`   | `0`         | Extra delay after page load completes.       |
| `CHROME_HEADLESS`           | `true`      | Run headless.                                |
| `CHROME_SANDBOX`            | `true`      | Enable Chromium sandbox.                     |
| `CHROME_RESOLUTION`         | `1440,2000` | Viewport/window size.                        |
| `CHROME_USER_AGENT`         | `""`        | Optional browser user agent override.        |
| `CHROME_CHECK_SSL_VALIDITY` | `true`      | Whether to reject invalid TLS certs.         |

### Profile / extension / download options

| Variable                | Default                                      | Meaning                                                             |
| ----------------------- | -------------------------------------------- | ------------------------------------------------------------------- |
| `CHROME_USER_DATA_DIR`  | `PERSONAS_DIR/ACTIVE_PERSONA/chrome_profile` | User data dir for persistent local profile state.                   |
| `CHROMEWEBSTORE_EXTENSIONS_DIR` | abxpkg-managed                              | Chrome Web Store extension artifact directory.                      |
| `CHROME_DOWNLOADS_DIR`  | persona-derived                              | Download output directory configured via CDP after launch/adoption. |
| `CHROME_ARGS`           | see config                                   | Static Chromium flags, including `--enable-features=ThrottleMainFrameTo60Hz` for compositor frame pacing. |
| `CHROME_ARGS_EXTRA`     | `[]`                                         | Final extra flags appended at launch.                               |

The default flags disable Blink's `FileSystemAccessLocal` so applications such
as Excalidraw use their supported browser-download fallback. Native save pickers
cannot complete unattended headless saving and do not emit browser download
events for CDP capture. Origin-private filesystem storage remains available.

Hooks publishing a completed browser file use `chrome_utils.moveBrowserDownload(src, dest)`
when they own the download or `chrome_utils.copyBrowserDownload(src, dest)` when
the source must remain available. Moves use a native rename on the same filesystem.
Copies stream the bytes with a fresh destination mtime, avoiding a second object
version on rclone/S3 mounts. Provider exports that produce a `downloads.json`
manifest use `saveDownloads` in `base/downloads.js`, which already streams each file.

The default flags disable automatic activation of HTTPS-First balanced mode.
Its native confirmation dialog prevents unattended captures of HTTP-only sites
when an HTTPS upgrade fails. Normal HTTPS upgrades and explicit profile security
settings remain enabled; this does not disable TLS certificate validation.

Cached extensions belonging to bundled plugins follow `PLUGINS` selection
(including required plugin dependencies) and their `<PLUGIN>_ENABLED` setting.
With no explicit selection, the enabled settings apply. Other user-managed
extensions remain available regardless of plugin selection; an installed cache
entry does not select a bundled plugin for a crawl.

## JavaScript random seed

Local launches use Chrome's native randomness by default. Forcing one V8 seed
across documents repeats `Math.random()` sequences: a page and its export popup
can generate the same server-side client ID and invalidate each other's session.
For controlled replay, explicitly pass `--js-flags=--random-seed=<seed>` through
`CHROME_ARGS` or `CHROME_ARGS_EXTRA`. Existing V8 flags are merged and the last
explicit seed wins. Zero requests native randomness; no crawl seed file is created.

Each snapshot saves `chrome/random_seed.json` (`{"random_seed": 12345}`) before
capture, and `browser.json` also exposes `random_seed`. The standalone seed
artifact survives browser cleanup. The hashes plugin includes retained Chrome
files, so the seed contributes to the per-file SHA-256 manifest and Merkle root.
Profiles (`.persona`, `chrome_profile`, `archivebox-extensions`) are not capture
output. Disposable session markers (`cdp_url.txt`, `chrome.pid`, `target_id.txt`,
`url.txt`, `browser.json`, `navigation.json`) are excluded individually because
crawl cleanup can delete them after snapshot hashing.
Native randomness without an explicit seed, external CDP browsers, and reused
legacy sessions record `null`: no fixed launch seed is known. An explicit zero is
recorded as `0`, while still requesting native randomness.

This controls V8's pseudorandom sequence, including `Math.random()`, not Web
Crypto randomness, clocks, network responses, or all sources of page variation.

## Session Modes

### Cookie imports

`COOKIES_FILE` imports a Netscape cookie file before navigation. A missing
Netscape file emits a warning and skips the import, matching the other download
plugins. Existing files that cannot be read still fail. `AUTH_STORAGE_FILE`
selects a JSON cookie export and takes precedence; missing or invalid JSON
exports still fail browser setup.

ArchiveBox automatically uses a persona's `auth.json` only when it is nonempty.
An empty placeholder created with `touch` does not override `cookies.txt`.
An explicitly configured `AUTH_STORAGE_FILE` must contain a valid JSON export.

ArchiveBox resolves these paths, including downloader-specific
`*_COOKIES_FILE` overrides, relative to the collection directory before
launching hooks. Empty values disable the import. Standalone hooks resolve
relative paths from their working directory.

### `CHROME_ISOLATION=crawl`

Ownership:

- [on_CrawlSetup\_\_90_chrome_launch.daemon.bg.js](./hooks/on_CrawlSetup__90_chrome_launch.daemon.bg.js) owns the browser session
- [on_CrawlSetup\_\_91_chrome_wait.js](./hooks/on_CrawlSetup__91_chrome_wait.js) verifies the crawl-scoped session is connectable
- [on_Snapshot\_\_01_chrome_tab.daemon.bg.js](./hooks/on_Snapshot__01_chrome_tab.daemon.bg.js) creates one page/tab per snapshot

Contract:

- `CRAWL_DIR/chrome/` publishes the browser session
- `SNAP_DIR/chrome/` publishes the tab/session for one snapshot inside that browser

### `CHROME_ISOLATION=snapshot`

Ownership:

- [on_Snapshot\_\_00_chrome_launch.daemon.bg.js](./hooks/on_Snapshot__00_chrome_launch.daemon.bg.js) owns the browser session for that snapshot
- [on_Snapshot\_\_01_chrome_tab.daemon.bg.js](./hooks/on_Snapshot__01_chrome_tab.daemon.bg.js) adopts or verifies the already-published snapshot session

Contract:

- `SNAP_DIR/chrome/` is the only browser/session surface needed by downstream snapshot hooks
- there may be no crawl-scoped shared browser at all

## Local vs External Browsers

### Local launch

When `CHROME_CDP_URL` is unset, `ensureChromeSession(...)` launches local Chromium, waits until:

- the browser endpoint is connectable
- an `about:blank` page exists
- CDP can attach to that page and read its title

It then publishes `cdp_url.txt`. Later setup publishes separate readiness
metadata such as `browser.json`.

### External adoption

When `CHROME_CDP_URL` is set, `ensureChromeSession(...)` adopts that browser instead of launching one.

Important behavior:

- `CHROME_CDP_URL` may be a WS or HTTP CDP endpoint
- `chrome.pid` is not required for external sessions
- readiness and liveness are based on CDP, not PID
- repeated launch/adoption against the same `chrome/` dir and same live `CHROME_CDP_URL` reuses the session in place instead of closing it

## Keepalive and Cleanup

### `CHROME_KEEPALIVE=false`

The owning launch hook stays alive and closes the browser on `SIGTERM`:

- first tries `Browser.close()` over CDP
- if the process is local and still alive after timeout, escalates to `SIGTERM`/`SIGKILL`

Cleanup scope depends on isolation:

- `crawl` isolation: crawl launch hook owns browser shutdown
- `snapshot` isolation: snapshot launch hook owns browser shutdown

### `CHROME_KEEPALIVE=true`

The owning launch hook exits immediately and leaves the browser running.

This is useful when:

- an upstream provider manages lifecycle
- tests want to reattach repeatedly
- a caller wants to close the browser explicitly later

## Hook Order

### Crawl hooks

| Hook                                           | Priority | Purpose                                                                                                   |
| ---------------------------------------------- | -------: | --------------------------------------------------------------------------------------------------------- |
| `on_CrawlSetup__90_chrome_launch.daemon.bg.js` |       90 | Launch/adopt crawl-scoped browser when `CHROME_ISOLATION=crawl`. No-op when `snapshot`.                   |
| `on_CrawlSetup__91_chrome_wait.js`             |       91 | Wait for a connectable crawl session when `crawl`. Reports `"snapshot isolation active"` when `snapshot`. |

Chromium and extension dependencies are resolved before crawl setup from
`config.json > binaries` during orchestrator preflight.

### Snapshot hooks

| Hook                                         | Priority | Purpose                                                                                                    |
| -------------------------------------------- | -------: | ---------------------------------------------------------------------------------------------------------- |
| `on_Snapshot__00_chrome_launch.daemon.bg.js` |        0 | Launch/adopt snapshot-scoped browser when `CHROME_ISOLATION=snapshot`. Skip immediately when `crawl`.     |
| `on_Snapshot__01_chrome_tab.daemon.bg.js`    |        1 | Create, verify, and publish the snapshot page target.                                                       |
| `on_Snapshot__30_chrome_navigate.js`         |       30 | Navigate the snapshot page and publish navigation markers.                                                 |

Chrome target setup runs before background extractors so live screencast frames
are available as soon as snapshot work begins.

## Directory Layout

### Crawl-scoped session

`CRAWL_DIR/chrome/`

Used when:

- `CHROME_ISOLATION=crawl`
- or crawl-scoped extension config hooks need a browser-wide session

### Snapshot-scoped session

`SNAP_DIR/chrome/`

Always the main contract for snapshot extractors.

Downstream snapshot hooks should consume:

- `SNAP_DIR/chrome/cdp_url.txt`
- `SNAP_DIR/chrome/target_id.txt`
- optional `SNAP_DIR/chrome/browser.json`
- navigation markers written later by `chrome_navigate`

They should not reach back into `CRAWL_DIR/chrome/` directly unless they are intentionally crawl-scoped browser hooks.

## Artifact Contract

### Common session markers

| File           | Meaning                                                            |
| -------------- | ------------------------------------------------------------------ |
| `cdp_url.txt`  | Authoritative browser readiness marker.                            |
| `chrome.pid`   | Local-process ownership metadata. Optional for external sessions.  |
| `browser.json` | Browser setup metadata, including `ready` and loaded `extensions`. |

### Snapshot-only markers

| File              | Meaning                                            |
| ----------------- | -------------------------------------------------- |
| `target_id.txt`   | Authoritative page-target marker for the snapshot. |
| `url.txt`         | Requested URL used for snapshot reuse checks.      |
| `navigation.json` | Structured navigation result, including errors and the browser's `document.contentType` as `content_type` on success. |
| `frame_loads.json` | Tab daemon's target-scoped frame loading states from Chrome lifecycle events, including cross-origin renderers. Screenshots use these to distinguish pending blank frames from completed navigations that retain `about:blank`. |

### Readiness rules

- `cdp_url.txt` means the browser is safe to connect to
- `target_id.txt` means a specific page target exists for this snapshot
- `navigation.json` means `chrome_navigate` completed, and success vs failure is encoded inside the JSON
- `chrome.pid` does not imply readiness

## `chrome_utils.js` Helpers

The shared helpers live in [chrome_utils.js](./chrome_utils.js).

### Main helpers

#### `ensureChromeSession(options)`

Launches or adopts a browser session and publishes the session markers.

Used by:

- crawl launch hook
- snapshot launch hook

Responsibilities:

- reuse healthy existing sessions when appropriate
- avoid destroying an explicit live `CHROME_CDP_URL` session when re-invoked against the same directory
- configure downloads over CDP
- import cookies if configured
- publish `cdp_url.txt` as soon as the browser endpoint is connectable
- publish `browser.json` only after unpacked extensions have loaded and runtime IDs are known
- publish `chrome.pid` only for local sessions

#### `closeBrowserInChromeSession(options)`

Closes the owned browser session.

Behavior:

- send `Browser.close()` over CDP first
- for local processes, escalate to `SIGTERM`/`SIGKILL` if needed
- clean up stale session markers afterward

#### `waitForChromeSessionState(chromeSessionDir, options)`

Wait for a published session directory to be ready.

Returns:

- `null` on timeout
- otherwise a normalized state object:
  - `sessionDir`
  - `cdpUrl`
  - `targetId`
  - `pid`
  - `extensions`

Important behavior:

- does not require `chrome.pid` by default
- can require `target_id.txt` with `requireTargetId: true`
- can require parseable `browser.json` with `requireBrowserReady: true`
- is purely marker-based readiness, not browser-connection liveness

#### `connectToBrowserEndpoint(puppeteer, cdpUrl, connectOptions)`

Connects Puppeteer to a browser endpoint.

Handles both:

- `ws://.../devtools/browser/...` via `browserWSEndpoint`
- `http://host:port` via `browserURL`

Use this for browser-scoped hooks that need a browser but not a specific page target.

#### `connectToPage(options)`

High-level helper for snapshot page consumers.

Options include:

- `chromeSessionDir`
- `timeoutMs`
- `requireTargetId`
- `requireBrowserReady`
- `waitForNavigationComplete`
- `pageLoadTimeoutMs`
- `postLoadDelayMs`
- `puppeteer`

Returns:

- the session state from `waitForChromeSessionState(...)`
- plus:
  - `browser`
  - `page`
  - `cdpSession`
  - `targetId`

Important behavior:

- fails fast if there is no Chrome session at all
- if `waitForNavigationComplete: true`, waits for successful `navigation.json` before attaching
- creates a page CDP session for the returned page
- sends initial `Target.setAutoAttach({ autoAttach: true, waitForDebuggerOnStart: false, flatten: true })`

This is the preferred helper for almost all snapshot extractors.

#### `waitForNavigationComplete(chromeSessionDir, timeoutMs, postLoadDelayMs)`

Waits for `navigation.json` from `chrome_navigate`, parses it, and throws if navigation failed.

This is marker-based, not a live CDP page-state poll.

#### `inspectChromeSessionArtifacts(chromeSessionDir, options)`

Low-level session inspection used mainly by core Chrome hooks for reuse/stale cleanup decisions.

Most downstream plugins should not need this directly.

#### `getBrowserCdpUrl(chromeSessionDir)`

Returns the live browser-level CDP endpoint from a published session directory.

#### `openTabInChromeSession(...)` / `closeTabInChromeSession(...)`

Core tab lifecycle helpers used by the Chrome hooks.

## Readiness Lifecycle

### Crawl isolation

1. Extension installer hooks populate the extension cache.
2. Crawl launch hook calls `ensureChromeSession(...)`.
3. `cdp_url.txt` is published in `CRAWL_DIR/chrome/` as soon as the browser is connectable.
4. Browser-wide setup completes, including CDP `Extensions.loadUnpacked` loading for installed extensions.
5. `browser.json` is published once extension runtime IDs are known.
6. Crawl wait verifies a real CDP connection.
7. Snapshot tab hook creates a target and publishes `SNAP_DIR/chrome/target_id.txt`.
8. Snapshot wait verifies the target is live.
9. Navigate hook writes `navigation.json`.
10. Later extractors call `connectToPage(...)`.

### Snapshot isolation

1. Snapshot launch hook calls `ensureChromeSession(...)` in `SNAP_DIR/chrome/`.
2. `cdp_url.txt` is published in `SNAP_DIR/chrome/`.
3. Snapshot tab hook adopts or creates the snapshot page target.
4. Snapshot wait verifies the target is live.
5. Navigate hook writes the navigation markers.
6. Later extractors call `connectToPage(...)`.

## Practical Rules For Other Plugins

If you are writing a Chrome-dependent plugin:

- use `connectToPage(...)` for snapshot/page extractors
- use `connectToBrowserEndpoint(...)` only for crawl-scoped browser hooks that do not need a page target
- use `waitForChromeSessionState(..., { requireBrowserReady: true })` only when you truly need extension metadata before page attachment
- treat `cdp_url.txt` as the browser readiness gate
- treat `target_id.txt` as the page readiness gate
- treat `navigation.json` as the post-navigation readiness gate

Anti-patterns:

- do not require local Chrome unless absolutely necessary
- do not use `chrome.pid` as a readiness check
- do not read raw session files directly when `connectToPage(...)` or `waitForChromeSessionState(...)` already provide the contract
- do not hardcode provider-specific behavior in downstream plugins
- do not configure downloads by mutating Chromium profile preferences; use CDP/browser setup

## Extensions and Downloads

Chrome itself does not know about specific extension plugins.

Extension flow:

- installer hooks populate extension cache metadata
- before loading, Chrome forks each extension into its runtime profile, excluding generated `_metadata`; concurrent browsers never write into the shared cache or each other's copies
- copies are reused by the same browser (including on-demand loads), retained for keepalive sessions, and removed after the browser stops
- eager setup in `ensureChromeSession(...)` and on-demand consumers both use `loadUnpackedExtensionsIntoBrowser(...)` in `chrome_utils.js` for copying and CDP loading; failures are fatal because downstream hooks need runtime extension IDs
- `browser.json` publishes the browser setup metadata
- downstream extension-aware hooks consume the published `extensions` metadata

Download flow:

- browser/session setup configures downloads through CDP
- downstream hooks should consume the resulting files from the published downloads directory

## Current Model Summary

What downstream plugins can rely on:

- there is a published `chrome/` session directory
- `waitForChromeSessionState(...)` returns normalized session metadata
- `connectToPage(...)` gives them a live page plus connected page CDP session
- the browser may be local or external
- the browser may be crawl-scoped or snapshot-scoped

What they should not care about:

- how the browser was launched
- who owns process lifecycle
- whether `chrome.pid` exists

## Persona hydration and live observation

`ensureChromeSession` is the single launch/adoption path for capture hooks and
ArchiveBox's persona browser. It applies language, timezone, viewport/scale,
user agent/platform, color scheme, and optional geolocation/permissions before
scripts execute in new CDP tabs. A retained owner connection keeps those CDP
settings active for Browser Harness, Stagehand, and other attached clients.

`BROWSER_USER_AGENT_METADATA` carries the extension’s captured UA client hints
with its user agent. Detect Settings and Sync now refresh older exported personas.
Without exported hints, hydration preserves the capture browser’s native hints;
it cannot recover source OS/CPU details that were never exported. Browser version
hints follow the installed Chromium alongside the existing UA version update.

Portable `auth.json` origins carry localStorage and Dexie IndexedDB exports with
native store/index schemas; tab entries carry sessionStorage. Hydration imports
persistent storage once per browser/artifact revision, and sessionStorage once
per matching tab, so a repeated attachment or page reload cannot overwrite newer
live state. Cookie expiry and session flags are preserved. Native profile clones
also preserve Chrome's session files. An exported storage snapshot cannot retain
arbitrary JavaScript heap state; attaching to the running browser does.

In ArchiveBox, that same owner publishes `tabs.json` and serves optional viewer
demand through the shared `chrome_screencast/screencast.js` subscription. These
artifacts are optional: missing/malformed metadata disables the viewer, not
capture or other components. Standalone abx-dl does not load the observer.
