#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,./config.json:required_binaries node
// /// script
// ///
/**
 * Start an ArchiveWeb.page WACZ recording before the page navigates.
 *
 * Foreground hook that runs after the chrome tab is ready (priority 16) and
 * after pre-load extension setup hooks (12-15) but BEFORE chrome_navigate
 * (30). The page is still on about:blank, so the recorder gets every request
 * including the very first navigation.
 *
 * The hook drives AWP's popup-port message API from a directly-spawned popup
 * tab (Target.createTarget at chrome-extension://${AWP_ID}/popup.html, not
 * browser.newPage()) so AWP does not auto-attach a child recorder to it. It
 * then asks AWP to create a fresh collection and start recording against the
 * existing chrome plugin tab. The matching stop hook
 * (on_Snapshot__65_archivewebpage_stop.js) ends recording and saves the WACZ.
 *
 * Latency target: ARCHIVEWEBPAGE_HOOK_BUDGET_MS (default 2s). Almost all the
 * time is spent on puppeteer/CDP setup and the AWP popup-port round trip; the
 * recorder hand-off itself is small.
 */

const fs = require("fs");
const path = require("path");
const crypto = require("crypto");

const {
  ensureNodeModuleResolution,
  loadConfig,
  parseArgs,
  getEnv,
  getEnvBool,
  getEnvInt,
  emitArchiveResultRecord,
  writeFileAtomic,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);

const chromeUtils = require("../chrome/chrome_utils.js");
const puppeteer = chromeUtils.resolvePuppeteerModule();
const {
  resolveAwpExtension,
  getChromeTabIdForPage,
  openAwpHelperTab,
  resolveChromeDirs,
  pickChromeSessionDir,
  resolveCreatedCollectionId,
} = require("./awp_internal.js");

const hookConfig = loadConfig();
const {
  outputDir,
  candidates: chromeDirCandidates,
  crawlChromeDir,
} = resolveChromeDirs(process.cwd(), hookConfig.CRAWL_DIR);
const RECORDING_STATE_PATH = path.join(outputDir, "recording.json");
process.chdir(path.resolve(process.cwd()));

async function runStartHandshake(
  browser,
  extensionId,
  targetTabId,
  url,
  options
) {
  const { autorun, archiveCookies, collectionTitle, timeoutMs } = options;
  console.error("[archivewebpage] start phase=opening popup");
  // The recording handshake uses its own port. The popup UI can be
  // waiting for a different tab's recorder in a shared crawl browser.
  const helperPage = await openAwpHelperTab(browser, extensionId, timeoutMs, {
    requirePopupPort: false,
  });
  try {
    // Puppeteer cannot serialize a Node closure into evaluate(). Expose the
    // shared selector as a page binding so production and the real-browser
    // regression execute exactly the same implementation.
    console.error("[archivewebpage] start phase=binding collection selector");
    await helperPage.exposeFunction(
      "__abxResolveCreatedCollectionId",
      (message, title, existingCollectionIds) =>
        resolveCreatedCollectionId(message, title, existingCollectionIds)
    );
    console.error("[archivewebpage] start phase=popup-port handshake");
    const result = await helperPage.evaluate(
      async ({ tabId, url, autorun, archiveCookies, collectionTitle, timeoutMs }) => {
        let handshakeStage = "connect";
        const handshakeStarted = Date.now();
        const receivedMessages = [];
        let disconnectError = null;
        // A timeout alone cannot distinguish a delayed collection lookup from
        // a disconnected port. Retain bounded protocol types/timings only:
        // collection titles, URLs and other message payloads stay out of logs.
        const diagnostics = () => JSON.stringify({
          elapsed_ms: Date.now() - handshakeStarted,
          received: receivedMessages,
          disconnect_error: disconnectError,
        });
        function withTimeout(promise, ms, message) {
          return Promise.race([
            promise,
            new Promise((_, reject) =>
              setTimeout(
                () => reject(new Error(`${message} (${handshakeStage}; ${diagnostics()})`)),
                ms
              )
            ),
          ]);
        }

        return await withTimeout(
          (async () => {
            // The popup UI asynchronously subscribes to the foreground tab.
            // Sharing its port lets that subscription retarget this handshake
            // after startUpdates. Own a port bound only to our snapshot tab.
            const port = chrome.runtime.connect({ name: "popup-port" });
            const recvQueue = [];
            const waiters = [];
            port.onDisconnect.addListener(() => {
              disconnectError = chrome.runtime.lastError?.message || "port disconnected";
              // A replacement service worker cannot reply on this port. End
              // the interrupted handshake without publishing recording.json.
              for (const waiter of waiters.splice(0)) {
                clearTimeout(waiter.timeout);
                waiter.reject(new Error(
                  `ArchiveWeb.page disconnected while waiting for ${handshakeStage} (${diagnostics()})`
                ));
              }
            });
            port.onMessage.addListener((message) => {
              receivedMessages.push({
                type: typeof message?.type === "string" ? message.type.slice(0, 64) : "unknown",
                elapsed_ms: Date.now() - handshakeStarted,
              });
              if (receivedMessages.length > 8) receivedMessages.shift();
              const waiterIndex = waiters.findIndex(({ predicate }) =>
                predicate(message)
              );
              if (waiterIndex === -1) {
                // Collection replies can arrive while the title lookup awaits
                // Puppeteer. Status is different: AWP reports recording=false
                // during attach, before the inherited recorder starts. Replaying
                // that update as a stop acknowledgement restarts too early,
                // while AWP still owns the old collection and ignores the start.
                if (message?.type === "collections") recvQueue.push(message);
                return;
              }
              const [waiter] = waiters.splice(waiterIndex, 1);
              clearTimeout(waiter.timeout);
              waiter.resolve(message);
            });

            function waitFor(predicate, label, ms = 2500) {
              return new Promise((resolve, reject) => {
                const queuedIndex = recvQueue.findIndex(predicate);
                if (queuedIndex !== -1) {
                  resolve(recvQueue.splice(queuedIndex, 1)[0]);
                  return;
                }
                const waiter = { predicate, resolve, reject, timeout: null };
                waiter.timeout = setTimeout(() => {
                  const waiterIndex = waiters.indexOf(waiter);
                  if (waiterIndex !== -1) waiters.splice(waiterIndex, 1);
                  reject(new Error(`timed out waiting for ${label} (${diagnostics()})`));
                }, ms);
                waiters.push(waiter);
              });
            }

            async function startRecording(
              collId,
              requireExactCollection = false
            ) {
              port.postMessage({
                type: "startRecording",
                collId,
                url,
                autorun: !!autorun,
                archiveCookies,
              });
              return await waitFor(
                (message) =>
                  message?.type === "status" &&
                  (Boolean(message.failureMsg) ||
                    (message.recording === true &&
                      (!requireExactCollection || message.collId === collId))),
                "recording status",
                timeoutMs
              );
            }

            port.postMessage({ type: "startUpdates", tabId });
            handshakeStage = "collections";
            const collectionsBefore = await waitFor(
              (message) => message?.type === "collections",
              "collections"
            );
            const existingCollectionIds = new Set(
              (collectionsBefore.collections || []).map(
                (collection) => collection.id
              )
            );

            // Always create a fresh collection per snapshot so the resulting
            // WACZ contains only this snapshot's requests. The popup UI also
            // sends startUpdates on this port, so another collections message
            // may already be queued here. Correlate newColl by its unique title
            // and by an id absent from the pre-request collection set; collId
            // alone is global/default state and does not identify this reply.
            port.postMessage({ type: "newColl", title: collectionTitle });
            handshakeStage = "new collection";
            let collId = null;
            while (!collId) {
              const collectionsMessage = await waitFor(
                (message) => message?.type === "collections",
                "new collection"
              );
              collId = await globalThis.__abxResolveCreatedCollectionId(
                collectionsMessage,
                collectionTitle,
                [...existingCollectionIds]
              );
            }
            if (!collId) {
              throw new Error("AWP did not return a collection id");
            }

            handshakeStage = "recording status";
            let status = await startRecording(collId);

            // AWP intentionally lets child tabs inherit their opener's active
            // recorder. Starting an already-recording tab does not change its
            // collection, so detach only this tab before assigning the fresh
            // snapshot collection. Other tab recorders stay active.
            if (
              status.recording === true &&
              status.collId &&
              status.collId !== collId
            ) {
              handshakeStage = "inherited recorder stop";
              port.postMessage({ type: "stopRecording" });
              await waitFor(
                (message) =>
                  message?.type === "status" &&
                  message.collId === status.collId &&
                  message.recording === false,
                "inherited recorder stop",
                timeoutMs
              );
              handshakeStage = "recording restart";
              status = await startRecording(collId, true);
            }

            if (status.recording === true && status.collId !== collId) {
              throw new Error(
                `AWP recorder collection mismatch: expected ${collId}, got ${
                  status.collId || "none"
                }`
              );
            }

            return { collId, status };
          })(),
          timeoutMs,
          "AWP popup-port handshake"
        );
      },
      { tabId: targetTabId, url, autorun, archiveCookies, collectionTitle, timeoutMs }
    );
    return { ...result, targetTabId };
  } finally {
    try {
      console.error("[archivewebpage] start phase=closing popup");
      await chromeUtils.withTimeout(
        () => helperPage.close({ runBeforeUnload: false }),
        1000,
        "AWP popup close timed out"
      );
    } catch (error) {
      console.error("[archivewebpage] popup cleanup:", error.message);
    }
  }
}

async function main() {
  const startedAt = Date.now();
  const args = parseArgs();
  const url = args.url;

  if (!url) {
    console.error("Usage: on_Snapshot__16_archivewebpage_start.js --url=<url>");
    process.exit(1);
  }

  if (!getEnvBool("ARCHIVEWEBPAGE_ENABLED", true)) {
    emitArchiveResultRecord("skipped", "ARCHIVEWEBPAGE_ENABLED=False");
    process.exit(0);
  }

  const budgetMs = getEnvInt("ARCHIVEWEBPAGE_HOOK_BUDGET_MS", 2000);
  // Attaching a recorder is a local exchange before navigation. A long
  // page/download timeout must never turn a silent, still-connected port
  // into a ten-minute foreground wait. Allow three startup budgets for
  // collection creation, recorder handoff and confirmation.
  const overallTimeoutMs = Math.min(
    budgetMs * 3,
    getEnvInt("CHROME_TIMEOUT", getEnvInt("TIMEOUT", 60)) * 1000
  );

  console.log("starting archiveweb.page recording...");
  fs.rmSync(RECORDING_STATE_PATH, { force: true });

  const chromeSessionDir = pickChromeSessionDir(chromeDirCandidates);
  if (!chromeSessionDir) {
    const error =
      "No chrome session dir candidate found (chrome plugin must run first)";
    console.error(`ERROR: ${error}`);
    emitArchiveResultRecord("failed", error);
    process.exit(1);
  }

  const { id: extensionId } = resolveAwpExtension(
    chromeSessionDir,
    crawlChromeDir
  );
  if (!extensionId) {
    const error =
      "archiveweb.page extension is not loaded (chrome plugin must run first with chromewebstore extension installed)";
    console.error(`ERROR: ${error}`);
    emitArchiveResultRecord("failed", error);
    process.exit(1);
  }

  let browser = null;
  try {
    console.error("[archivewebpage] start phase=connecting to Chrome");
    const connection = await chromeUtils.connectToPage({
      chromeSessionDir,
      timeoutMs: overallTimeoutMs,
      requireTargetId: true,
      puppeteer,
    });
    browser = connection.browser;
    const page = connection.page;
    const snapshotTargetId = chromeUtils.getTargetIdFromPage(page);
    if (!snapshotTargetId) {
      throw new Error("Chrome target_id.txt did not resolve to a page");
    }

    console.error("[archivewebpage] start phase=resolving snapshot tab id");
    const chromeTabId = await getChromeTabIdForPage(
      browser,
      page,
      extensionId,
      overallTimeoutMs
    );
    if (!chromeTabId) {
      throw new Error("Could not resolve chrome.tabs id for snapshot tab");
    }

    const handshake = await runStartHandshake(
      browser,
      extensionId,
      chromeTabId,
      url,
      {
        autorun: getEnvBool("ARCHIVEWEBPAGE_AUTORUN_BEHAVIORS", false),
        archiveCookies: !getEnvBool("ARCHIVEWEBPAGE_STRIP_COOKIES", true),
        collectionTitle: `${getEnv(
          "ARCHIVEWEBPAGE_COLLECTION_TITLE",
          "abx-dl"
        )} - ${url} [${
          args.snapshot_id || path.basename(path.dirname(outputDir))
        }/${crypto.randomUUID()}]`,
        // connectToPage also sets Puppeteer's protocolTimeout. Leave a
        // third of it for CDP to return the popup's stage diagnostics;
        // that outer deadline still applies if the renderer is suspended.
        timeoutMs: Math.ceil((overallTimeoutMs * 2) / 3),
      }
    );
    console.error("[archivewebpage] start phase=refocusing snapshot tab");
    await page.bringToFront();
    if (handshake.status?.failureMsg) {
      throw new Error(
        `AWP recorder attach failed: ${handshake.status.failureMsg}`
      );
    }
    if (handshake.status?.recording !== true) {
      throw new Error("AWP recorder did not confirm recording=true");
    }
    if (handshake.status?.collId !== handshake.collId) {
      throw new Error(
        `AWP recorder collection mismatch: expected ${handshake.collId}, got ${
          handshake.status?.collId || "none"
        }`
      );
    }

    writeFileAtomic(
      RECORDING_STATE_PATH,
      `${JSON.stringify({
        version: 1,
        extensionId,
        snapshotTargetId,
        chromeTabId,
        collId: handshake.collId,
      })}\n`
    );

    const elapsed = Date.now() - startedAt;
    if (elapsed > budgetMs) {
      console.error(
        `[archivewebpage] WARN: start hook took ${elapsed}ms (budget=${budgetMs}ms)`
      );
    }
    console.log(
      `archiveweb.page recording started (coll=${handshake.collId}, tab=${handshake.targetTabId}, ${elapsed}ms)`
    );
    // This hook only attaches the recorder and saves its identity for the stop
    // hook. recording.json is coordination metadata, not captured content.
    // Keep the stdout above, but do not call startup a successful archive:
    // interruption before export would leave a succeeded DB row without a WACZ.
    // The separate stop hook owns success after downloading the actual archive.
    emitArchiveResultRecord(
      "noresults",
      `recording started coll=${handshake.collId} tab=${handshake.targetTabId}`
    );
    process.exit(0);
  } catch (error) {
    // Puppeteer wraps poll failures as a bare "Waiting failed" and keeps the
    // actual browser/protocol failure on error.cause.
    let detail = `${error.name || "Error"}: ${error.message || error}`;
    for (let cause = error.cause; cause; cause = cause.cause) {
      detail += ` (caused by ${cause.name || "Error"}: ${cause.message || cause})`;
    }
    console.error(`ERROR: ${detail}`);
    if (error.stack) console.error(error.stack);
    emitArchiveResultRecord("failed", detail);
    process.exit(1);
  } finally {
    if (browser) {
      try {
        await browser.disconnect();
      } catch (error) {}
    }
  }
}

main().catch((error) => {
  console.error(`Fatal error: ${error.message || error}`);
  process.exit(1);
});
