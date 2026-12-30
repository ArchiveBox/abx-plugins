#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,./config.json:required_binaries node
// /// script
// ///
/**
 * Stop the exact ArchiveWeb.page recording started for this snapshot and save
 * its WACZ. The start hook persists the extension, CDP target, chrome.tabs id,
 * and collection id in recording.json; this hook never rediscovers any of
 * those identities from active browser state.
 */

const fs = require("fs");
const path = require("path");

const {
  ensureNodeModuleResolution,
  parseArgs,
  getEnvBool,
  getEnvInt,
  emitArchiveResultRecord,
  loadConfig,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);

const chromeUtils = require("../chrome/chrome_utils.js");
const puppeteer = chromeUtils.resolvePuppeteerModule();
const {
  openAwpHelperTab,
  resolveChromeDirs,
  pickChromeSessionDir,
  observePublishedFile,
} = require("./awp_internal.js");

const hookConfig = loadConfig();
const PLUGIN_DIR = path.basename(__dirname);
const OUTPUT_FILENAME = "archivewebpage.wacz";
const RECORDING_STATE_FILENAME = "recording.json";
const { outputDir, candidates: chromeDirCandidates } = resolveChromeDirs(
  process.cwd(),
  hookConfig.CRAWL_DIR
);
process.chdir(outputDir);
const SNAP_DIR = path.resolve(outputDir, "..");

let activePhase = null;
let activePhaseStartedAt = null;

function beginPhase(name) {
  activePhase = name;
  activePhaseStartedAt = Date.now();
  console.error(`[archivewebpage] phase=${name} started`);
}

function endPhase(name) {
  console.error(
    `[archivewebpage] phase=${name} elapsed_ms=${
      Date.now() - activePhaseStartedAt
    }`
  );
  activePhase = null;
  activePhaseStartedAt = null;
}

function readChromeNavigationState() {
  const navigationPath = path.join(SNAP_DIR, "chrome", "navigation.json");
  try {
    return JSON.parse(fs.readFileSync(navigationPath, "utf8"));
  } catch (error) {
    if (error?.code === "ENOENT") return null;
    throw error;
  }
}

function readRecordingState() {
  const statePath = path.join(outputDir, RECORDING_STATE_FILENAME);
  const state = JSON.parse(fs.readFileSync(statePath, "utf8"));
  if (
    state?.version !== 1 ||
    !state.extensionId ||
    !state.snapshotTargetId ||
    !Number.isInteger(state.chromeTabId) ||
    !state.collId
  ) {
    throw new Error(`Invalid ArchiveWeb.page recording state in ${statePath}`);
  }
  return state;
}

async function stopExactRecording(helperPage, state, timeoutMs) {
  return await helperPage.evaluate(
    async ({ tabId, expectedCollId, timeoutMs }) => {
      // The UI's own port follows the foreground tab asynchronously. A separate
      // port keeps status and stopRecording bound to this exact snapshot.
      const port = chrome.runtime.connect({ name: "popup-port" });
      const queuedMessages = [];
      const queueMessage = (message) => queuedMessages.push(message);
      port.onMessage.addListener(queueMessage);

      function waitFor(predicate, label) {
        return new Promise((resolve, reject) => {
          const queuedIndex = queuedMessages.findIndex(predicate);
          if (queuedIndex !== -1) {
            resolve(queuedMessages.splice(queuedIndex, 1)[0]);
            return;
          }
          const cleanup = () => {
            clearTimeout(timer);
            port.onMessage.removeListener(onMessage);
            port.onDisconnect.removeListener(onDisconnect);
          };
          const onMessage = (message) => {
            if (!predicate(message)) return;
            cleanup();
            resolve(message);
          };
          // A restarted MV3 worker cannot reply on its predecessor's port.
          // Release the crawl export lock without treating an interrupted
          // recording as committed or deleting its collection.
          const onDisconnect = () => {
            cleanup();
            const reason = chrome.runtime.lastError?.message;
            reject(new Error(`ArchiveWeb.page disconnected while waiting for ${label}${reason ? `: ${reason}` : ""}`));
          };
          const timer = setTimeout(() => {
            cleanup();
            reject(new Error(`timed out waiting for ${label}`));
          }, timeoutMs);
          port.onMessage.addListener(onMessage);
          port.onDisconnect.addListener(onDisconnect);
        });
      }

      try {
        // A lost in-memory recorder cannot send a stop acknowledgment. Only
        // the exact stop request requires it; ordinary popups still list collections.
        const recorderMissing = (message) =>
          message?.type === "status" &&
          message.recording === false &&
          !message.collId &&
          typeof message.failureMsg === "string";
        port.postMessage({ type: "startUpdates", tabId, requireRecorder: true });
        // We already have the collection ID from start. The popup's list
        // walks unrelated collections in IndexedDB and can stall behind
        // concurrent writes even after this recorder has reported its state.
        const initialStatus = await waitFor(
          (message) => message?.type === "status" && (message.collId || recorderMissing(message)),
          "active recorder status"
        );
        if (recorderMissing(initialStatus)) {
          port.disconnect();
          throw new Error(initialStatus.failureMsg);
        }
        if (initialStatus.collId !== expectedCollId) {
          throw new Error(
            `recording collection changed: expected ${expectedCollId}, got ${initialStatus.collId}`
          );
        }
        if (initialStatus.recording !== true) {
          // AWP stops its recorder by itself when Chrome detaches its
          // chrome.debugger session, e.g. once a PDF URL renders in Chrome's
          // built-in PDF viewer (a frame owned by another extension, which
          // chrome.debugger may not inspect). Everything captured before the
          // detach, including the PDF response, is already committed to this
          // exact collection, so export it instead of failing the snapshot.
          return { ...initialStatus, alreadyStopped: true };
        }

        port.postMessage({ type: "stopRecording" });
        const finalStatus = await waitFor(
          (message) =>
            message?.type === "status" && message.recording === false,
          "recording stop"
        );
        return finalStatus;
      } finally {
        port.onMessage.removeListener(queueMessage);
      }
    },
    {
      tabId: state.chromeTabId,
      expectedCollId: state.collId,
      timeoutMs,
    }
  );
}

async function downloadExactWacz(
  helperPage,
  extensionId,
  collId,
  destPath,
  timeoutMs
) {
  const chromeLaunchOptions = chromeUtils.resolveChromeLaunchOptions(
    hookConfig
  );
  const downloadDir = chromeLaunchOptions.CHROME_DOWNLOADS_DIR
    ? path.resolve(chromeLaunchOptions.CHROME_DOWNLOADS_DIR)
    : path.dirname(destPath);
  fs.mkdirSync(downloadDir, { recursive: true });

  const requestedFilename = `archivewebpage-${process.pid}-${Date.now()}.wacz`;
  const dlUrl = `chrome-extension://${extensionId}/w/api/c/${encodeURIComponent(
    collId
  )}/dl?format=wacz&pages=all&filename=${encodeURIComponent(
    requestedFilename.replace(/\.wacz$/i, "")
  )}`;
  let downloadedPath;
  let publishedFile = null;
  let downloadSession = null;
  const abortDownload = new AbortController();
  const exportStartedAt = Date.now();
  const reportExport = (step) => console.error(
    `[archivewebpage] export_step=${step} elapsed_ms=${Date.now() - exportStartedAt}`
  );

  try {
    // The extension helper already owns a live popup port. Navigate it to
    // the attachment response: Chrome downloads the WACZ without replacing
    // the popup document. A new about:blank tab can inherit another active
    // AWP recorder and reload underneath this export.
    downloadSession = await helperPage.target().createCDPSession();
    // Page events observe this target without taking ownership of browser-wide
    // download policy. Disconnecting a Browser.setDownloadBehavior client can
    // reset another capture's routing in our pinned Chrome.
    await downloadSession.send("Page.enable");
    const downloadRemaining = timeoutMs - (Date.now() - exportStartedAt);
    if (downloadRemaining <= 0) throw new Error("WACZ export download deadline exceeded");
    const completed = chromeUtils.waitForBrowserDownload(
      downloadSession, requestedFilename, downloadRemaining,
      abortDownload.signal, "Page"
    ).then(async (event) => {
      reportExport("browser-completed");
      downloadedPath = path.join(downloadDir, event.guid);
      const remaining = timeoutMs - (Date.now() - exportStartedAt);
      if (remaining <= 0) throw new Error("WACZ export publication deadline exceeded");
      publishedFile = observePublishedFile(downloadedPath, remaining);
      await publishedFile.promise;
      reportExport("file-published");
    });
    // A navigation failure must cancel these observers without leaving an
    // unhandled rejection or a timer keeping the hook alive until timeout.
    completed.catch(() => {});
    reportExport("navigation-started");
    const navigation = await downloadSession.send("Page.navigate", {
      url: dlUrl,
    });
    reportExport("navigation-returned");
    if (navigation.errorText && !navigation.isDownload) {
      throw new Error(`WACZ export navigation failed: ${navigation.errorText}`);
    }
    // Chrome's CDP contract explicitly does not guarantee that the final path
    // exists when downloadProgress reports "completed". Require both
    // browser completion and the exact filesystem publication event before we
    // take ownership of the WACZ.
    await completed;
    // Chrome can complete a download of an error page or a truncated ZIP.
    // Check AWP's manifest and ZIP trailer before replacing the last archive
    // and releasing the only copy of the temporary recorder collection.
    const file = await fs.promises.open(downloadedPath, "r");
    try {
      const { size } = await file.stat();
      const length = Math.min(size, 65536);
      const { buffer, bytesRead } = await file.read(Buffer.alloc(length), 0, length, size - length);
      const end = buffer.lastIndexOf(Buffer.from([0x50, 0x4b, 5, 6]));
      if (end < 0 || end + 22 > bytesRead || end + 22 + buffer.readUInt16LE(end + 20) !== bytesRead ||
          !buffer.subarray(0, end).includes("datapackage.json")) {
        throw new Error("ArchiveWeb.page returned an incomplete WACZ");
      }
    } finally {
      await file.close();
    }
    reportExport("move-started");
    // cwd already pins this hook's output directory. Absolute publication/stat
    // walks expired directory entries and can list thousands of sibling snapshots
    // before rename even returns EXDEV. Keep both move and validation relative;
    // Chrome's download directory and our external output-path contract stay absolute.
    const localDestPath = path.relative(process.cwd(), path.resolve(destPath));
    if (path.resolve(downloadedPath) !== path.resolve(destPath)) {
      await chromeUtils.moveBrowserDownload(downloadedPath, localDestPath);
    }
    const size = (await fs.promises.stat(localDestPath)).size;
    reportExport("move-completed");
    return size;
  } finally {
    abortDownload.abort();
    publishedFile?.close();
    await downloadSession?.detach().catch(() => {});
  }
}

async function main() {
  const startedAt = Date.now();
  const args = parseArgs();
  if (!args.url) {
    console.error("Usage: on_Snapshot__65_archivewebpage_stop.js --url=<url>");
    process.exit(1);
  }
  if (!getEnvBool("ARCHIVEWEBPAGE_ENABLED", true)) {
    emitArchiveResultRecord("skipped", "ARCHIVEWEBPAGE_ENABLED=False");
    process.exit(0);
  }

  const budgetMs = getEnvInt("ARCHIVEWEBPAGE_HOOK_BUDGET_MS", 2000);
  const timeoutMs = Math.max(
    budgetMs * 3,
    getEnvInt("ARCHIVEWEBPAGE_TIMEOUT", getEnvInt("TIMEOUT", 60)) * 1000
  );
  // A dead recorder must not hold the shared export lock for the whole
  // WACZ download timeout. Match start's local popup and CDP budgets.
  const handshakeMs = budgetMs * 3;
  console.error("stopping archiveweb.page recording...");

  let browser = null;
  let releaseExportLock = null;
  try {
    const state = readRecordingState();
    const chromeSessionDir = pickChromeSessionDir(chromeDirCandidates);
    if (!chromeSessionDir) {
      throw new Error("Chrome target_id.txt is missing for this snapshot");
    }
    beginPhase("connect");
    const connection = await chromeUtils.connectToPage({
      chromeSessionDir,
      timeoutMs,
      requireTargetId: true,
      puppeteer,
    });
    browser = connection.browser;
    const connectedTargetId = chromeUtils.getTargetIdFromPage(connection.page);
    if (connectedTargetId !== state.snapshotTargetId) {
      throw new Error(
        `Chrome target identity changed: expected ${state.snapshotTargetId}, got ${connectedTargetId}`
      );
    }
    endPhase("connect");

    // All snapshots in a crawl use the same AWP extension worker and virtual
    // /w/api/c/<collId>/dl route. Recordings can run concurrently, and each
    // hook still reads its own recording.json/collId and saves its own
    // snapshot-local archivewebpage.wacz. Only stop+export needs this shared
    // lock: overlapping exports produced a Page.navigate result of
    // net::ERR_FILE_NOT_FOUND with no browser download events for one WACZ.
    // The lock is crawl-scoped so separate hook subprocesses use one gate.
    const lockRoot = hookConfig.CRAWL_DIR
      ? path.resolve(hookConfig.CRAWL_DIR)
      : SNAP_DIR;
    beginPhase("lock");
    releaseExportLock = await chromeUtils.acquireSessionLock(
      path.join(lockRoot, "archivewebpage", ".stop_export.lock"),
      timeoutMs
    );
    endPhase("lock");

    beginPhase("helper");
    const helperPage = await openAwpHelperTab(
      browser,
      state.extensionId,
      handshakeMs,
      // stopExactRecording opens its own port for the recorded tab.
      { requirePopupPort: false }
    );
    endPhase("helper");
    let outputSize;
    let finalStatus;
    try {
      beginPhase("stop");
      finalStatus = await chromeUtils.withTimeout(
        () => stopExactRecording(helperPage, state, budgetMs * 2),
        handshakeMs,
        "ArchiveWeb.page stop handshake timed out"
      );
      endPhase("stop");
      if (finalStatus?.alreadyStopped) {
        console.error(
          `[archivewebpage] WARN: recorder for tab ${state.chromeTabId} had already stopped${
            finalStatus.failureMsg ? ` (${finalStatus.failureMsg})` : ""
          }; exporting what it captured`
        );
      }
      if (!Number.isSafeInteger(finalStatus?.numUrls) || finalStatus.numUrls < 0) {
        throw new Error(`ArchiveWeb.page stop status has invalid numUrls: ${String(finalStatus?.numUrls)}`);
      }
      // Keep AWP's popup port connected while its service worker serves the
      // virtual WACZ download URL. Closing it first can leave Page.navigate
      // with net::ERR_FILE_NOT_FOUND before a download begins.
      const destPath = path.join(outputDir, OUTPUT_FILENAME);
      beginPhase("export");
      outputSize = await downloadExactWacz(
        helperPage,
        state.extensionId,
        state.collId,
        destPath,
        timeoutMs
      );
      endPhase("export");
      // The WACZ now owns these bytes. Keeping the temporary recorder database
      // duplicated every snapshot in the persona (tens of GB on long crawls).
      // Use AWP's exact-collection API: it closes the exporter DB before deleting
      // it, without touching sibling recordings, cookies, or other origin data.
      // This must follow successful file publication, never run in finally:
      // a failed export still needs its recording, while cleanup failure must
      // not discard a valid WACZ or turn the saved capture into a failure.
      // Cleanup gets the small existing hook budget, not another full export
      // deadline that could prevent an already-saved capture reporting success.
      beginPhase("cleanup");
      try {
        await chromeUtils.withTimeout(() => helperPage.evaluate(
          async ({ collId, timeoutMs }) => {
            const response = await fetch(`/w/api/c/${encodeURIComponent(collId)}`, {
              method: "DELETE",
              signal: AbortSignal.timeout(timeoutMs),
            });
            if (!response.ok) {
              throw new Error(`Recording cleanup returned HTTP ${response.status}`);
            }
          },
          { collId: state.collId, timeoutMs: budgetMs }
        ), budgetMs, "Recording cleanup timed out");
      } catch (error) {
        console.error(
          `[archivewebpage] WARN: exported recording cleanup failed: ${error.message || error}`
        );
      }
      endPhase("cleanup");
    } finally {
      await chromeUtils.closeExtensionPage(helperPage).catch(() => {});
    }
    const destPath = path.join(outputDir, OUTPUT_FILENAME);
    const numUrls = finalStatus?.numUrls;
    const numPages = finalStatus?.numPages;
    const sizeTotal = finalStatus?.sizeTotal;
    console.error(
      `[archivewebpage] collection urls=${numUrls} pages=${
        numPages ?? "unknown"
      } size_total=${sizeTotal ?? "unknown"}`
    );
    const elapsed = Date.now() - startedAt;
    if (elapsed > budgetMs) {
      console.error(
        `[archivewebpage] stop hook took ${elapsed}ms (budget=${budgetMs}ms, wacz size=${outputSize} bytes)`
      );
    }
    console.error(
      `archiveweb.page recording saved to ${path.relative(
        SNAP_DIR,
        destPath
      )} (${outputSize} bytes)`
    );
    // AWP's status.numUrls counts recorded URLs. Do not use numPages: DNS
    // failures can create Chrome error-page bookkeeping entries, while a
    // response-only attachment can have no replayable page. Keep the exported
    // WACZ for diagnosis even when it contains no recorded URLs.
    const resultMetadata = {
      output_size: outputSize,
      num_urls: numUrls,
      num_pages: Number.isSafeInteger(numPages) ? numPages : null,
      size_total: Number.isSafeInteger(sizeTotal) ? sizeTotal : null,
    };
    if (numUrls === 0) {
      const navigation = readChromeNavigationState();
      if (navigation?.error) {
        emitArchiveResultRecord(
          "failed",
          `0 URLs recorded; Chrome navigation failed: ${navigation.error} (WACZ saved to ${PLUGIN_DIR}/${OUTPUT_FILENAME})`,
          resultMetadata
        );
        process.exitCode = 1;
      } else {
        emitArchiveResultRecord(
          "noresults",
          `0 URLs recorded (WACZ saved to ${PLUGIN_DIR}/${OUTPUT_FILENAME})`,
          resultMetadata
        );
        process.exitCode = 0;
      }
    } else {
      // Stopping recording alone does not produce a usable archive. Report
      // success only after the exact recording has URLs and its WACZ was saved.
      emitArchiveResultRecord(
        "succeeded",
        `${PLUGIN_DIR}/${OUTPUT_FILENAME}`,
        resultMetadata
      );
      process.exitCode = 0;
    }
  } catch (error) {
    if (activePhase && activePhaseStartedAt !== null) {
      console.error(
        `[archivewebpage] phase=${activePhase} failed elapsed_ms=${
          Date.now() - activePhaseStartedAt
        }`
      );
      activePhase = null;
      activePhaseStartedAt = null;
    }
    const detail = `${error.name || "Error"}: ${error.message || error}`;
    console.error(`ERROR: ${detail}`);
    emitArchiveResultRecord("failed", detail);
    process.exitCode = 1;
  } finally {
    releaseExportLock?.();
    if (browser) await browser.disconnect().catch(() => {});
  }
}

main().catch((error) => {
  console.error(`Fatal error: ${error.message || error}`);
  process.exit(1);
});
