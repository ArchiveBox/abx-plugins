#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries node
// /// script
// ///
/**
 * Create a Chrome tab for this snapshot in the shared crawl Chrome session.
 *
 * Connects to the crawl-level Chrome session (from on_CrawlSetup__90_chrome_launch.daemon.bg.js)
 * and creates a new tab. This hook does NOT launch its own Chrome instance.
 *
 * Usage: on_Snapshot__01_chrome_tab.daemon.bg.js --url=<url>
 * Output: Creates chrome/ directory under snapshot output dir with:
 *   - cdp_url.txt: WebSocket URL for CDP connection
 *   - target_id.txt: Target ID of this snapshot's tab
 *   - url.txt: The URL to be navigated to
 *
 * Environment variables:
 *     CRAWL_DIR: Crawl output directory (to find crawl's Chrome session)
 * This is a background hook that stays alive until SIGTERM so the tab
 * can be closed cleanly at the end of the snapshot run.
 */


const installShutdownHandler = require("../base/daemon_lifecycle.js").captureShutdownSignals();

const fs = require("fs");
const path = require("path");
const TIMELINE_ENABLED = process.platform === "linux" && path.isAbsolute(process.env.SCREENSHOT_FAILURE_DIR || "");
const {
  ensureNodeModuleResolution,
  parseArgs,
  getEnv,
  getEnvBool,
  getEnvInt,
  loadConfig,
  emitArchiveResultRecord,
  writeFileAtomic,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);

const {
  openTabInChromeSession,
  acquireSessionLock,
  chromeRuntimeDir,
  cleanupChromeRuntime,
  getChromeSessionPaths,
  inspectChromeSessionArtifacts,
  connectToPage,
  waitForChromeSessionState,
  closeTabInChromeSession,
  resolvePuppeteerModule,
  readBrowserMetadata,
  sweepExportPages,
  getBrowserConnection,
} = require("./chrome_utils.js");
const puppeteer = resolvePuppeteerModule();

// Extractor metadata
const PLUGIN_DIR = path.basename(__dirname);
const hookConfig = loadConfig();
const SNAP_DIR = path.resolve((hookConfig.SNAP_DIR || ".").trim());
const CRAWL_DIR = path.resolve((hookConfig.CRAWL_DIR || ".").trim());
const OUTPUT_DIR = path.join(SNAP_DIR, PLUGIN_DIR);
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);
const targetLockFile = () => path.join(chromeRuntimeDir(OUTPUT_DIR), ".target.lock");

let finalStatus = "failed";
let finalOutput = "";
let finalError = "";
let cmdVersion = "";
let finalized = false;
let targetId = null;
let keepAliveTimer = null;
let currentCdpUrl = null;
let monitorBrowser = null;
let monitorPage = null;
let monitorCrashListener = null;
let shuttingDown = false;
let cleanupPromise = null;
let exportSweepPromise = null;

function startExportSweep() {
  keepAliveTimer = setInterval(() => {
    if (shuttingDown || exportSweepPromise || !targetId) return;
    exportSweepPromise = sweepExportPages({ chromeSessionDir: OUTPUT_DIR,
      cdpUrl: currentCdpUrl, ownerTargetId: targetId, puppeteer })
      .catch(error => console.error(`[*] Could not clean Chrome export targets: ${error.message}`))
      .finally(() => { exportSweepPromise = null; });
  }, 1000);
}

async function closeOwnedExportPages(ownerTargetId) {
  if (exportSweepPromise) await exportSweepPromise;
  await sweepExportPages({ chromeSessionDir: OUTPUT_DIR, cdpUrl: currentCdpUrl,
    ownerTargetId, puppeteer, closeAll: true });
}
// Removing the target marker publishes completed page invalidation to other
// processes. Remove its dependent URL first so they cannot observe a stale URL
// after observing that the target is gone.
const SNAPSHOT_PAGE_MARKER_FILES = ["url.txt", "target_id.txt"];
// The tab hook only owns page-level markers. Browser markers (`cdp_url.txt`,
// `chrome.pid`, `browser.json`) can live in the same chrome dir in crawl and
// snapshot isolation, and are still needed by the browser-owning launch hook to
// close Chrome and clean extension staging directories.
const SNAPSHOT_ARTIFACT_FILES = [
  "target_id.txt",
  "url.txt",
  "navigation.json",
  "frame_loads.json",
];

function getPortFromCdpUrl(cdpUrl) {
  const match = (cdpUrl || "").match(/:(\d+)\/devtools\//);
  return match ? match[1] : "?";
}

function emitResult(statusOverride) {
  if (finalized) return;
  finalized = true;

  const status = statusOverride || finalStatus;
  const outputStr =
    status === "succeeded" ? finalOutput : finalError || finalOutput || "";

  emitArchiveResultRecord(
    status,
    outputStr,
    cmdVersion ? { cmd_version: cmdVersion } : {}
  );
}

function writeRandomSeedEvidence() {
  // Durable capture evidence, deliberately separate from mutable session markers.
  // Native entropy and external/legacy sessions have no known fixed launch seed.
  writeFileAtomic(
    path.join(OUTPUT_DIR, "random_seed.json"),
    JSON.stringify({ random_seed: readBrowserMetadata(OUTPUT_DIR)?.random_seed ?? null }, null, 2) + "\n"
  );
}

function recordSuccess(outputStr, versionOverride = "") {
  finalStatus = "succeeded";
  finalOutput = outputStr || "";
  finalError = "";
  cmdVersion = versionOverride || cmdVersion || "";
}

function cleanupFiles(fileNames, reason) {
  let removed = 0;
  for (const fileName of fileNames) {
    const filePath = path.join(OUTPUT_DIR, fileName);
    if (!fs.existsSync(filePath)) continue;
    try {
      fs.unlinkSync(filePath);
      removed += 1;
      if (TIMELINE_ENABLED && fileName === "target_id.txt" && reason === "renderer crashed") {
        console.error(`[timeline] event=chrome_target_marker_removed monotonic_ns=${process.hrtime.bigint()}`);
      }
    } catch (error) {}
  }
  if (removed > 0 && reason) {
    console.error(`[*] Removed stale Chrome snapshot markers (${reason})`);
  }
}

function cleanupSnapshotPageMarkers(reason) {
  cleanupFiles(SNAPSHOT_PAGE_MARKER_FILES, reason);
}

function cleanupSnapshotArtifacts(reason) {
  cleanupFiles(SNAPSHOT_ARTIFACT_FILES, reason);
}

function getPublishedTargetId() {
  try {
    return fs
      .readFileSync(path.join(OUTPUT_DIR, "target_id.txt"), "utf-8")
      .trim();
  } catch (error) {
    return null;
  }
}

async function cleanupOwnedSnapshotPageMarkers(expectedTargetId, reason) {
  if (!expectedTargetId) return false;
  const releaseLock = await acquireSessionLock(targetLockFile());
  try {
    if (getPublishedTargetId() !== expectedTargetId) {
      return false;
    }
    const navigationFile = path.join(OUTPUT_DIR, "navigation.json");
    if (!shuttingDown && !fs.existsSync(navigationFile)) {
      // A target can die before chrome_navigate ever runs. Preserve that
      // terminal outcome before removing its markers, otherwise every later
      // hook mistakes the missing target for startup still in progress.
      writeFileAtomic(navigationFile, JSON.stringify({
        error: `Chrome target ${expectedTargetId}: ${reason}`,
        targetId: expectedTargetId,
        timestamp: new Date().toISOString(),
      }));
    }
    cleanupSnapshotPageMarkers(reason);
    // A tab and its browser owner may use different symlink spellings of
    // the same directory. Compare the actual runtime paths so closing the
    // tab cannot delete the live browser's PID and persona state.
    // Snapshot isolation still needs its PID until the browser shuts down.
    if (getEnv("CHROME_ISOLATION", "crawl").toLowerCase() === "crawl" &&
        chromeRuntimeDir(OUTPUT_DIR) !== chromeRuntimeDir(path.join(CRAWL_DIR, PLUGIN_DIR))) {
      cleanupChromeRuntime(OUTPUT_DIR);
    }
    return true;
  } finally {
    releaseLock();
    // The lock was the last file in a finished tab's private directory.
    try { fs.rmdirSync(chromeRuntimeDir(OUTPUT_DIR)); } catch (error) {
      if (!["ENOENT", "ENOTEMPTY", "EEXIST"].includes(error.code)) {
        console.error(`Chrome tab directory cleanup failed: ${error.message}`);
      }
    }
  }
}

async function stopTargetMonitor() {
  if (monitorPage) {
    try {
      monitorPage.removeAllListeners("close");
      monitorPage.removeAllListeners("error");
      monitorPage.removeAllListeners("frameattached");
      monitorPage.removeAllListeners("framenavigated");
    } catch (error) {}
    monitorPage = null;
  }
  if (monitorBrowser) {
    if (monitorCrashListener) {
      try {
        getBrowserConnection(monitorBrowser).off("Target.targetCrashed", monitorCrashListener);
      } catch (error) {}
      monitorCrashListener = null;
    }
    try {
      await monitorBrowser.disconnect();
    } catch (error) {}
    monitorBrowser = null;
  }
}

async function startTargetMonitor() {
  await stopTargetMonitor();
  if (shuttingDown || !currentCdpUrl || !targetId) {
    return;
  }

  const expectedTargetId = targetId;
  const connection = await connectToPage({
    chromeSessionDir: OUTPUT_DIR,
    // Frame lifecycle and crash events come from Page and Target. Avoid a
    // second copy of every request for the entire lifetime of this tab.
    networkEnabled: false,
    timeoutMs: 5000,
    missingTargetGraceMs: 0,
    requireTargetId: true,
    puppeteer,
  });
  if (shuttingDown || targetId !== expectedTargetId) {
    await connection.browser.disconnect();
    return;
  }
  monitorBrowser = connection.browser;
  monitorPage = connection.page;
  // Puppeteer's browser connection already discovers targets. Observe Chrome's
  // native termination classification without enabling raw subprocess logging,
  // changing target lifecycle, or exposing target IDs, URLs, or arguments.
  monitorCrashListener = (event) => {
    if (shuttingDown || targetId !== expectedTargetId || event.targetId !== expectedTargetId) return;
    if (!Number.isSafeInteger(event.errorCode)) return;
    const status = ["normal", "abnormal", "killed", "crashed", "oom", "launch-failed", "integrity-failure", "still-running"].includes(event.status)
      ? event.status : "unknown";
    // Linux libuv and Python expose the same host CLOCK_MONOTONIC. Other
    // platforms need not share an origin across these different runtimes.
    if (TIMELINE_ENABLED) {
      console.error(`[timeline] event=chrome_target_crash monotonic_ns=${process.hrtime.bigint()}`);
    }
    console.error(`[chrome] target_crash status=${status} error_code=${event.errorCode}`);
  };
  getBrowserConnection(monitorBrowser).on("Target.targetCrashed", monitorCrashListener);
  // Observe before navigation starts. A completed iframe navigation can retain
  // about:blank (204/205, canceled navigation); its URL alone is not readiness.
  // Keep this separate from the main-document navigation marker, which the
  // foreground navigation hook owns.
  const frames = {};
  const publishFrames = () => {
    if (shuttingDown || targetId !== expectedTargetId) return;
    writeFileAtomic(path.join(OUTPUT_DIR, "frame_loads.json"), JSON.stringify({
      targetId: expectedTargetId, frames,
    }));
  };
  publishFrames();
  const watched = new WeakSet();
  const observeFrame = (frame) => {
    // Cross-origin frames can live in another renderer/CDP session. Puppeteer
    // enables Page events there before resuming that renderer.
    const client = frame.client;
    if (watched.has(client)) return;
    watched.add(client);
    client.on("Page.frameStartedLoading", ({frameId}) => {
      frames[frameId] = "loading";
      publishFrames();
    });
    client.on("Page.frameStoppedLoading", ({frameId}) => {
      frames[frameId] = "stopped";
      publishFrames();
    });
    client.on("Page.frameDetached", ({frameId, reason}) => {
      if (reason === "swap") return;
      delete frames[frameId];
      publishFrames();
    });
  };
  monitorPage.on("frameattached", observeFrame);
  monitorPage.on("framenavigated", observeFrame);
  for (const frame of monitorPage.frames()) observeFrame(frame);
  monitorPage.once("error", async (error) => {
    if (shuttingDown || targetId !== expectedTargetId) return;
    // Startup readiness is not final success. Preserve target loss in the exit
    // status so the runner reconciles that record and retains failure stderr.
    finalStatus = "failed";
    const crashedPage = monitorPage;
    console.error(`[*] Snapshot target ${expectedTargetId} crashed: ${error.message}`);
    try {
      // A renderer crash does not destroy its target. Invalidate the owned
      // markers before CDP cleanup so later hooks cannot attach to the dead page.
      await cleanupOwnedSnapshotPageMarkers(expectedTargetId, "renderer crashed");
      // Use the monitor's existing connection: a fresh Puppeteer attachment can
      // wait for initialization of this crashed renderer. Keep targetId until
      // normal teardown in case closing the target itself fails.
      await crashedPage.close();
    } catch (cleanupError) {
      console.error(`[*] Could not clean crashed target ${expectedTargetId}: ${cleanupError.message}`);
    }
  });
  monitorPage.once("close", async () => {
    if (shuttingDown) {
      return;
    }
    if (targetId !== expectedTargetId) {
      return;
    }
    finalStatus = "failed";
    console.error("tab closed unexpectedly!");
    console.error(
      `[*] Snapshot target ${expectedTargetId} closed unexpectedly, clearing snapshot page markers`
    );
    let markersCleaned = false;
    try {
      await closeOwnedExportPages(expectedTargetId);
      markersCleaned = await cleanupOwnedSnapshotPageMarkers(
        expectedTargetId,
        `target ${expectedTargetId} closed`
      );
    } catch (error) {
      console.error(
        `[*] Could not clean markers for closed target ${expectedTargetId}: ${error.message}`
      );
    } finally {
      if (markersCleaned && targetId === expectedTargetId) {
        targetId = null;
      }
      await stopTargetMonitor();
    }
  });
}

async function startTargetMonitorBestEffort() {
  try {
    await startTargetMonitor();
  } catch (error) {
    const message = error?.message || String(error);
    console.error(`[*] Skipping target monitor setup: ${message}`);
    await stopTargetMonitor();
  }
}

// Cleanup handler for SIGTERM - close this snapshot's tab
async function cleanupOnce(signal) {
  if (signal) {
    console.error(`\nReceived ${signal}, closing chrome tab...`);
  }
  shuttingDown = true;
  const ownedTargetId = targetId;
  targetId = null;
  if (keepAliveTimer) {
    clearInterval(keepAliveTimer);
    keepAliveTimer = null;
  }
  await stopTargetMonitor();
  if (ownedTargetId) {
    try {
      await closeOwnedExportPages(ownedTargetId);
    } catch (error) {
      console.error(`[*] Could not close snapshot export targets: ${error.message}`);
    }
    try {
      await closeTabInChromeSession({
        cdpUrl: currentCdpUrl,
        targetId: ownedTargetId,
        puppeteer,
      });
    } catch (error) {
      console.error(
        `[*] Could not close snapshot target ${ownedTargetId}: ${error.message}`
      );
    }
    try {
      await cleanupOwnedSnapshotPageMarkers(
        ownedTargetId,
        "snapshot teardown"
      );
    } catch (error) {
      console.error(
        `[*] Could not clean snapshot target markers ${ownedTargetId}: ${error.message}`
      );
    }
  }
  emitResult(finalStatus);
  process.exit(finalStatus === "succeeded" ? 0 : 1);
}

function cleanup(signal) {
  if (!cleanupPromise) {
    cleanupPromise = cleanupOnce(signal);
  }
  return cleanupPromise;
}

// Register signal handlers
installShutdownHandler(cleanup);

async function main() {
  const args = parseArgs();
  const url = args.url;
  let releaseLock = null;

  if (!url) {
    console.error("Usage: on_Snapshot__01_chrome_tab.daemon.bg.js --url=<url>");
    process.exit(1);
  }

  let status = "failed";
  let output = "";
  let error = "";
  let version = "";

  try {
    releaseLock = await acquireSessionLock(targetLockFile());
    const isolation =
      getEnv("CHROME_ISOLATION", "crawl").toLowerCase() === "snapshot"
        ? "snapshot"
        : "crawl";
    const cdpUrlOverride = getEnv("CHROME_CDP_URL", "");
    const processIsLocal = cdpUrlOverride
      ? false
      : getEnvBool("CHROME_IS_LOCAL", true);
    const timeoutSeconds = getEnvInt(
      "CHROME_TAB_TIMEOUT",
      getEnvInt("CHROME_TIMEOUT", getEnvInt("TIMEOUT", 60))
    );
    const timeoutMs = timeoutSeconds * 1000;
    const probeTimeoutMs = processIsLocal
      ? 1000
      : Math.min(timeoutMs, Math.max(Math.floor(timeoutMs / 4), 1000), 10000);
    const existingSnapshotSession = await inspectChromeSessionArtifacts(
      OUTPUT_DIR,
      {
        requireTargetId: true,
        processIsLocal,
        probeTimeoutMs,
      }
    );
    const existingTargetId = existingSnapshotSession.state?.targetId;
    if (!existingTargetId) {
      cleanupSnapshotArtifacts("missing target_id.txt");
    }
    if (
      existingSnapshotSession.hasArtifacts &&
      !existingSnapshotSession.stale &&
      existingSnapshotSession.state?.targetId
    ) {
      let reusableTarget = false;
      let existingBrowser = null;
      try {
        const existingConnection = await connectToPage({
          chromeSessionDir: OUTPUT_DIR,
          networkEnabled: false,
          // This is only a fast liveness probe for the currently
          // published target. If it is already dead, this same hook
          // invocation is responsible for replacing it, so do not
          // tolerate any stale-target grace period here.
          timeoutMs: probeTimeoutMs,
          missingTargetGraceMs: 0,
          requireTargetId: true,
          puppeteer,
        });
        existingBrowser = existingConnection.browser;
        reusableTarget = true;
      } catch (error) {
        reusableTarget = false;
      } finally {
        if (existingBrowser) {
          try {
            existingBrowser.disconnect();
          } catch (error) {}
        }
      }
      if (reusableTarget) {
        const existingUrlFile = path.join(OUTPUT_DIR, "url.txt");
        const existingUrl = fs.existsSync(existingUrlFile)
          ? fs.readFileSync(existingUrlFile, "utf-8").trim()
          : "";
        if (existingUrl && existingUrl !== url) {
          throw new Error(
            `Live snapshot target already exists for different URL (${existingUrl})`
          );
        }
        if (existingSnapshotSession.state.browser) {
          writeFileAtomic(
            path.join(OUTPUT_DIR, "browser.json"),
            JSON.stringify(existingSnapshotSession.state.browser, null, 2)
          );
        }
        currentCdpUrl = existingSnapshotSession.state.cdpUrl;
        targetId = existingSnapshotSession.state.targetId;
        fs.writeFileSync(path.join(OUTPUT_DIR, "cdp_url.txt"), currentCdpUrl);
        if (existingSnapshotSession.state.pid) {
          fs.writeFileSync(
            getChromeSessionPaths(OUTPUT_DIR).chromePidFile,
            String(existingSnapshotSession.state.pid)
          );
        } else {
          try {
            fs.unlinkSync(getChromeSessionPaths(OUTPUT_DIR).chromePidFile);
          } catch (error) {}
        }
        writeRandomSeedEvidence();
        fs.writeFileSync(existingUrlFile, url);
        status = "succeeded";
        output = `target=${targetId} port=${getPortFromCdpUrl(currentCdpUrl)}`;
        releaseLock();
        releaseLock = null;
        // Ready markers must imply successful startup, even if SIGTERM arrives
        // during monitor attachment. Keep result emission after the observer.
        recordSuccess(output, version || "");
        await startTargetMonitorBestEffort();
        if (shuttingDown) return;
        status = finalStatus;
        if (status !== "succeeded") return cleanup();
        emitResult(status);
        startExportSweep();
        await new Promise(() => {});
      }
      cleanupSnapshotArtifacts(
        `discarded dead target ${existingSnapshotSession.state.targetId}`
      );
    }

    if (isolation === "snapshot") {
      const snapshotSession = await waitForChromeSessionState(OUTPUT_DIR, {
        timeoutMs,
        requireBrowserReady: true,
        requireConnectable: true,
        probeTimeoutMs,
        puppeteer,
      });
      if (!snapshotSession?.cdpUrl) {
        throw new Error("No snapshot-scoped Chrome session found");
      }
      currentCdpUrl = snapshotSession.cdpUrl;

      const opened = await openTabInChromeSession({
        cdpUrl: currentCdpUrl,
        timeoutMs: timeoutSeconds * 1000,
        puppeteer,
      });
      targetId = opened.targetId;
      if (!targetId) {
        throw new Error("Failed to resolve target ID for snapshot-scoped tab");
      }

      if (snapshotSession.browser) {
        writeFileAtomic(
          path.join(OUTPUT_DIR, "browser.json"),
          JSON.stringify(snapshotSession.browser, null, 2)
        );
      }
      fs.writeFileSync(path.join(OUTPUT_DIR, "cdp_url.txt"), currentCdpUrl);
      if (snapshotSession.pid) {
        fs.writeFileSync(
          getChromeSessionPaths(OUTPUT_DIR).chromePidFile,
          String(snapshotSession.pid)
        );
      } else {
        try {
          fs.unlinkSync(getChromeSessionPaths(OUTPUT_DIR).chromePidFile);
        } catch (error) {}
      }
      writeRandomSeedEvidence();
      fs.writeFileSync(path.join(OUTPUT_DIR, "url.txt"), url);
      fs.writeFileSync(path.join(OUTPUT_DIR, "target_id.txt"), targetId);

      status = "succeeded";
      output = `target=${targetId} port=${getPortFromCdpUrl(currentCdpUrl)}`;

      console.log(`[+] Chrome tab ready`);
      console.error(`[+] CDP URL: ${currentCdpUrl}`);
      console.error(`[+] Page target ID: ${targetId}`);
      releaseLock();
      releaseLock = null;
      // Ready markers must imply successful startup, even if SIGTERM arrives
      // during monitor attachment. Keep result emission after the observer.
      recordSuccess(output, version || "");
      await startTargetMonitorBestEffort();
      if (shuttingDown) return;
      status = finalStatus;
      if (status === "succeeded") emitResult(status);
    } else {
      const crawlChromeDir = path.join(CRAWL_DIR, "chrome");
      const crawlSession = await waitForChromeSessionState(crawlChromeDir, {
        timeoutMs,
        requireBrowserReady: true,
        requireConnectable: true,
        probeTimeoutMs,
        puppeteer,
      });
      if (!crawlSession?.cdpUrl) {
        throw new Error(
          "No Chrome session found (chrome plugin must run first)"
        );
      }
      console.error("[*] Found existing Chrome session");
      currentCdpUrl = crawlSession.cdpUrl;

      if (existingTargetId) {
        try {
          await closeTabInChromeSession({
            cdpUrl: crawlSession.cdpUrl,
            targetId: existingTargetId,
            puppeteer,
          });
          cleanupSnapshotArtifacts(
            `replaced stale target ${existingTargetId}`
          );
        } catch (error) {
          cleanupSnapshotArtifacts(
            `failed to reuse target ${existingTargetId}`
          );
        }
      }

      const opened = await openTabInChromeSession({
        cdpUrl: crawlSession.cdpUrl,
        puppeteer,
        timeoutMs: timeoutSeconds * 1000,
      });
      targetId = opened.targetId;
      if (!targetId) {
        throw new Error("Failed to resolve target ID for new tab");
      }

      fs.writeFileSync(
        path.join(OUTPUT_DIR, "cdp_url.txt"),
        crawlSession.cdpUrl
      );
      if (crawlSession.pid) {
        fs.writeFileSync(
          getChromeSessionPaths(OUTPUT_DIR).chromePidFile,
          String(crawlSession.pid)
        );
      } else {
        try {
          fs.unlinkSync(getChromeSessionPaths(OUTPUT_DIR).chromePidFile);
        } catch (error) {}
      }
      if (crawlSession.browser) {
        writeFileAtomic(
          path.join(OUTPUT_DIR, "browser.json"),
          JSON.stringify(crawlSession.browser, null, 2)
        );
      }
      // Publish readiness only after the capture evidence and session metadata.
      writeRandomSeedEvidence();
      fs.writeFileSync(path.join(OUTPUT_DIR, "url.txt"), url);
      fs.writeFileSync(path.join(OUTPUT_DIR, "target_id.txt"), targetId);

      status = "succeeded";
      output = `target=${targetId} port=${getPortFromCdpUrl(
        crawlSession.cdpUrl
      )}`;

      console.log(`[+] Chrome tab ready`);
      console.error(`[+] CDP URL: ${crawlSession.cdpUrl}`);
      console.error(`[+] Page target ID: ${targetId}`);
      releaseLock();
      releaseLock = null;
      // Ready markers must imply successful startup, even if SIGTERM arrives
      // during monitor attachment. Keep result emission after the observer.
      recordSuccess(output, version || "");
      await startTargetMonitorBestEffort();
      if (shuttingDown) return;
      status = finalStatus;
      if (status === "succeeded") emitResult(status);
    }
  } catch (e) {
    error = `${e.name}: ${e.message}`;
    status = "failed";
  }

  if (releaseLock) {
    releaseLock();
  }

  if (error) {
    console.error(`ERROR: ${error}`);
  }

  finalStatus = status;
  finalOutput = output || "";
  finalError = error || "";
  cmdVersion = version || "";

  if (status !== "succeeded") {
    emitResult(status);
    process.exit(1);
  }

  // console.log('tab is loaded, waiting for cleanup...');
  startExportSweep();
  await new Promise(() => {}); // Keep alive until SIGTERM
}

main().catch((e) => {
  console.error(`Fatal error: ${e.message}`);
  process.exit(1);
});
