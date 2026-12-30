#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries node
// /// script
// ///
/**
 * Launch a shared Chromium browser session for the entire crawl.
 *
 * This runs once per crawl and keeps Chromium alive for all snapshots to share.
 * Each snapshot creates its own tab via on_Snapshot__01_chrome_tab.daemon.bg.js.
 *
 * Extension caches are loaded after startup through CDP so Chrome assigns and
 * publishes the real runtime extension IDs in browser.json.
 *
 * Usage: on_CrawlSetup__90_chrome_launch.daemon.bg.js
 * Output: Writes to current directory (executor creates chrome/ dir):
 *   - cdp_url.txt: WebSocket/HTTP URL for CDP connection
 *   - browser.json: Browser setup metadata and loaded extensions
 *
 * Environment variables:
 *     NODE_MODULES_DIR: Path to node_modules directory for module resolution
 *     CHROME_BINARY: Chromium binary path resolved by abxpkg
 *     CHROME_RESOLUTION: Page resolution (default: 1440,2000)
 *     CHROME_HEADLESS: Run in headless mode (default: true)
 *     CHROME_CHECK_SSL_VALIDITY: Whether to check SSL certificates (default: true)
 *     CHROMEWEBSTORE_EXTENSIONS_DIR: Directory containing Chrome Web Store extension artifacts
 */


const installShutdownHandler = require("../base/daemon_lifecycle.js").captureShutdownSignals();

const { startupErrorDiagnostic } = require("./startup_diagnostic.js");
const fs = require("fs");
const path = require("path");
const { ensureNodeModuleResolution, loadConfig, emitProcessReady } = require("../base/utils.js");
ensureNodeModuleResolution(module);
const {
  acquireSessionLock,
  chromeRuntimeDir,
  getChromeSessionPaths,
  ensureChromeSession,
  closeBrowserInChromeSession,
  getChromeSessionOptionsFromConfig,
  getChromeLaunchPrerequisites,
  startBrowserExportSweep,
} = require("./chrome_utils.js");

// Extractor metadata
const PLUGIN_DIR = path.basename(__dirname);
// A new browser must not inherit a previous session's saved persona identity.
const hookConfig = loadConfig(null, { hydrateUserAgent: false });
const CRAWL_DIR = path.resolve((hookConfig.CRAWL_DIR || ".").trim());
const chromeSessionOptions = getChromeSessionOptionsFromConfig(hookConfig);
const CHROME_USER_DATA_DIR = chromeSessionOptions.CHROME_USER_DATA_DIR;
const CHROME_CDP_URL = chromeSessionOptions.CHROME_CDP_URL;
const CHROME_IS_LOCAL = chromeSessionOptions.CHROME_IS_LOCAL;
const CHROME_KEEPALIVE = hookConfig.CHROME_KEEPALIVE === true;
const CHROME_ISOLATION =
  String(hookConfig.CHROME_ISOLATION || "crawl").toLowerCase() === "snapshot"
    ? "snapshot"
    : "crawl";
const OUTPUT_DIR = path.join(CRAWL_DIR, PLUGIN_DIR);
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);
const CHROME_BINARY = String(hookConfig.CHROME_BINARY || "chromium")
  .split("/")
  .at(-1);
const PERSONA_DIR =
  CHROME_USER_DATA_DIR ||
  path.join(
    hookConfig.PERSONAS_DIR || "~/.config/abx/personas",
    hookConfig.ACTIVE_PERSONA || "Default"
  );

// Global state for cleanup
let chromePid = null;
let chromeCdpUrl = null;
let chromeProcessIsLocal = CHROME_IS_LOCAL;
let shouldCloseOnCleanup = false;
let puppeteer = null;
let cleanupPromise = null;
let launchInProgress = true;
let cleanupRequestedDuringLaunch = false;
let launchPublished = false;
let stopExportSweep = null;
let browserExited = false;

function recordLaunch(pid) {
  chromePid = pid;
}

function recordCdpSession(session, shouldClose) {
  chromePid = session.pid;
  chromeCdpUrl = session.cdpUrl;
  shouldCloseOnCleanup = shouldClose;
}

function publishReadiness(session, shouldClose) {
  recordCdpSession(session, shouldClose);
  if (!launchPublished) {
    launchPublished = true;
    emitProcessReady(`[+] ${CHROME_BINARY} session started`);
  }
}

// Cleanup handler for SIGTERM
async function cleanup() {
  if (cleanupPromise) {
    return cleanupPromise;
  }
  if (launchInProgress && !chromeCdpUrl) {
    cleanupRequestedDuringLaunch = true;
    if (!chromeProcessIsLocal) {
      console.error(
        "[*] Deferring external Chrome cleanup until launch publishes its CDP session"
      );
      return;
    }
    const { chromePidFile, cdpFile } = getChromeSessionPaths(OUTPUT_DIR);
    const launchStatePublished = fs.existsSync(chromePidFile) || fs.existsSync(cdpFile);
    if (launchStatePublished) {
      console.error(
        "[*] Cleaning up in-progress local Chrome from persisted state"
      );
    } else {
      console.error(
        "[*] Deferring chrome cleanup until launch publishes local session state"
      );
      return;
    }
  }
  const cleanupDuringLocalLaunch =
    cleanupRequestedDuringLaunch && chromeProcessIsLocal;
  cleanupPromise = (async () => {
    if (stopExportSweep) {
      try {
        await stopExportSweep();
      } catch (error) {
        console.error(`[*] Could not close browser export targets: ${error.message}`);
      }
    }
    if (shouldCloseOnCleanup || cleanupDuringLocalLaunch || browserExited) {
      console.error(`shutting down ${CHROME_BINARY} cleanly...`);
      const closed = await closeBrowserInChromeSession({
        cdpUrl: chromeCdpUrl,
        pid: chromePid,
        outputDir: OUTPUT_DIR,
        puppeteer,
        processIsLocal: chromeProcessIsLocal,
        userDataDir: !CHROME_CDP_URL ? CHROME_USER_DATA_DIR : null,
      });
      if (!closed) {
        console.error(
          `${CHROME_BINARY} cleanup did not fully stop the browser process tree`
        );
        process.exit(1);
      }
      if (browserExited) process.exit(1);
      console.error(`${CHROME_BINARY} exited successfully`);
      console.log(JSON.stringify({ succeeded: true, skipped: false })); // we launched and we killed it (nothing was skipped)
    } else {
      if (!chromeCdpUrl) {
        console.error(
          `${CHROME_BINARY} cleanup requested before a CDP session was published`
        );
        process.exit(1);
      }
      console.error(`leaving ${CHROME_BINARY} running (CHROME_KEEPALIVE=True)`);
      console.log(
        JSON.stringify({
          succeeded: true,
          skipped: chromeCdpUrl ? true : false,
        })
      ); // we didn't launch it (we connected over CDP), and we didn't kill it, so we skipped basically the whole hook
    }
    process.exit(0);
  })();
  return cleanupPromise;
}

// Register signal handlers
installShutdownHandler(cleanup);

async function main() {
  let releaseLock = null;
  let startupPhase = "acquire-lock";

  try {
    console.error("waiting for other chrome instances to finish launching...");
    releaseLock = await acquireSessionLock(
      path.join(chromeRuntimeDir(OUTPUT_DIR), ".launch.lock")
    );
    const isolation = CHROME_ISOLATION;
    const keepAlive = CHROME_KEEPALIVE;
    const cdpUrlOverride = CHROME_CDP_URL;
    chromeProcessIsLocal = CHROME_IS_LOCAL;

    if (isolation === "snapshot") {
      console.error(
        "skipping crawl-scoped browser launch (CHROME_ISOLATION=snapshot)"
      );
      releaseLock();
      releaseLock = null;
      process.exit(0);
    }

    startupPhase = "prerequisites";
    const prerequisites = getChromeLaunchPrerequisites({
      requireLocalBinary: !cdpUrlOverride && chromeProcessIsLocal,
    });
    puppeteer = prerequisites.puppeteer;

    console.error(
      cdpUrlOverride
        ? `connecting ${CHROME_BINARY} ${cdpUrlOverride}...`
        : `launching ${CHROME_BINARY} ${PERSONA_DIR}...`
    );
    startupPhase = "ensure-session";
    launchInProgress = true;
    const session = await ensureChromeSession({
      outputDir: OUTPUT_DIR,
      puppeteer,
      binary: prerequisites.binary || null,
      ...chromeSessionOptions,
      CHROME_IS_LOCAL: chromeProcessIsLocal,
      CHROME_CDP_URL: cdpUrlOverride,
      // These callbacks expose private state for cancellation cleanup only.
      // The Process ready record is the public readiness boundary and must not
      // be emitted until ensureChromeSession finishes extension/cookie setup.
      onSpawn: (spawnedSession) => {
        startupPhase = "browser-spawned";
        recordLaunch(spawnedSession.pid);
        // The daemon owns the shared browser. Report its loss to the crawl
        // before the runner sends every remaining URL to a dead CDP endpoint.
        spawnedSession.process.once("exit", (code, signal) => {
          if (!launchPublished || cleanupPromise || cleanupRequestedDuringLaunch) return;
          browserExited = true;
          console.error(`ERROR: ${CHROME_BINARY} exited before cleanup (code=${code}, signal=${signal})`);
          cleanup().catch((error) => {
            console.error(error);
            process.exit(1);
          });
        });
      },
      onCdpReady: (readySession) => {
        startupPhase = "cdp-ready";
        recordCdpSession(readySession, !keepAlive);
      },
    });
    launchInProgress = false;

    startupPhase = "publish-readiness";
    publishReadiness(session, !keepAlive);
    startupPhase = "export-sweep";
    stopExportSweep = startBrowserExportSweep({ chromeSessionDir: OUTPUT_DIR,
      cdpUrl: chromeCdpUrl, puppeteer });

    for (const extension of session.installedExtensions) {
      console.error(
        `${extension.load_on_demand ? "extension available on demand" : "loading extension"}: ${
          extension.name || extension.id || extension.unpacked_path
        }${extension.load_on_demand ? "" : "..."}`
      );
    }
    if (session.reusedExisting) {
      console.error(`reusing live ${CHROME_BINARY} session in ${OUTPUT_DIR}`);
    }

    console.error(`[+] CDP URL: ${chromeCdpUrl}`);
    releaseLock();
    releaseLock = null;

    if (cleanupRequestedDuringLaunch) {
      console.error(
        `[*] Running deferred ${CHROME_BINARY} cleanup requested during launch`
      );
      await cleanup();
      return;
    }


    console.error(
      `${CHROME_BINARY} running pid=${
        chromePid || "remote"
      }, waiting for cleanup...`
    );
  } catch (e) {
    if (cleanupRequestedDuringLaunch && cleanupPromise) {
      await cleanupPromise;
      return;
    }
    console.error(`ERROR: chrome startup ${JSON.stringify({ phase: startupPhase, ...startupErrorDiagnostic(e) })}`);
    // onCdpReady publishes the address before setup succeeds. A failed
    // connection must never send Browser.close to someone else's browser.
    // A process spawned here still needs cleanup if startup failed.
    if (chromePid || (chromeCdpUrl && shouldCloseOnCleanup)) {
      try {
        await closeBrowserInChromeSession({
          cdpUrl: chromeCdpUrl,
          pid: chromePid,
          outputDir: OUTPUT_DIR,
          puppeteer,
          processIsLocal: chromeProcessIsLocal,
        });
      } catch (cleanupError) {}
    }
    if (releaseLock) {
      releaseLock();
    }
    launchInProgress = false;
    process.exit(1);
  }
}

main().catch((e) => {
  console.error(`Fatal error: ${e.message}`);
  process.exit(1);
});
