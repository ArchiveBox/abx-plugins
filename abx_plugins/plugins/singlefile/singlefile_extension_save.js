#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,./config.json:required_binaries node
// /// script
// ///
/**
 * Save the exact Chrome snapshot tab with the SingleFile extension.
 *
 * Chrome publishes the snapshot CDP target in target_id.txt. This helper maps
 * that exact target to one chrome.tabs id inside SingleFile's service worker,
 * dispatches the extension action to that tab, and moves its correlated
 * download from the browser-owned download directory into this snapshot.
 */

const fs = require("fs");
const path = require("path");
const TIMELINE_ENABLED = process.platform === "linux" && path.isAbsolute(process.env.SCREENSHOT_FAILURE_DIR || "");
const { createHash } = require("crypto");
const {
  ensureNodeModuleResolution,
  loadConfig,
  parseArgs,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);

const chromeUtils = require("../chrome/chrome_utils.js");

const EXTENSION = {
  webstore_id: "mpiodijhokgodhhofbcjdecpffjipkle",
  name: "singlefile",
};
const SNAPSHOT_OUTPUT_DIR = process.cwd();
const CHROME_SESSION_DIR = path.resolve(SNAPSHOT_OUTPUT_DIR, "..", "chrome");
const hookConfig = loadConfig();
const CHROME_DOWNLOADS_DIR =
  chromeUtils.resolveChromeLaunchOptions(hookConfig).CHROME_DOWNLOADS_DIR;
const DOWNLOAD_WAIT_RESERVE_MS = 10000;
// A passive document on the extension origin can observe messages and
// downloads without opening settings or registering a duplicate offscreen
// processor. Every installed extension supplies its own manifest.
const SERVICE_WORKER_WAKE_PATH = "/manifest.json";

function getSinglefileDownloadWaitTimeoutMs(
  config = hookConfig,
  elapsedMs = process.uptime() * 1000
) {
  const configuredTimeoutSeconds = Number(
    config.SINGLEFILE_TIMEOUT || config.TIMEOUT || 60
  );
  const totalTimeoutMs =
    Number.isFinite(configuredTimeoutSeconds) && configuredTimeoutSeconds > 0
      ? configuredTimeoutSeconds * 1000
      : 60000;
  // Zero is an unbounded Puppeteer timeout. Reject exhausted budgets
  // and never grant a minimum wait past the remaining hook deadline.
  const remaining = totalTimeoutMs - elapsedMs;
  if (remaining <= 0) throw new Error("SingleFile capture timed out");
  return Math.min(remaining, Math.max(3000, remaining - DOWNLOAD_WAIT_RESERVE_MS));
}

async function getExactChromeTab(extension, page) {
  const targetId = chromeUtils.getTargetIdFromPage(page);
  if (!targetId) {
    throw new Error("Chrome target_id.txt did not resolve to a page");
  }
  const worker = await extension.target.worker();
  if (!worker) {
    throw new Error("SingleFile service worker target is unavailable");
  }
  const expectedUrl = await page.url();
  await page.evaluate((marker) => {
    Object.defineProperty(globalThis, "__ABX_SINGLEFILE_TARGET_ID__", {
      value: marker,
      configurable: true,
    });
  }, targetId);
  let tab;
  try {
    tab = await worker.evaluate(
      async ({ expectedTargetId, expectedUrl }) => {
        const tabs = (await chrome.tabs.query({})).filter(
          (candidate) => candidate.url === expectedUrl
        );
        const failures = [];
        const matches = (
          await Promise.all(
            tabs.map(async (candidate) => {
              try {
                const results = await chrome.scripting.executeScript({
                  target: { tabId: candidate.id },
                  world: "MAIN",
                  func: (marker) =>
                    globalThis.__ABX_SINGLEFILE_TARGET_ID__ === marker,
                  args: [expectedTargetId],
                });
                return results[0]?.result === true ? candidate : null;
              } catch (error) {
                // A live tab can reject extension injection (for example on a
                // browser-protected page). Keep that cause if no probe matches;
                // otherwise it misleadingly looks like the capture tab vanished.
                // Another same-URL tab failing must not discard a valid match.
                failures.push(`tab ${candidate.id}: ${error.message || error}`);
                return null;
              }
            })
          )
        ).filter(Boolean);
        if (matches.length !== 1) {
          throw new Error(
            `expected one Chrome tab for target ${expectedTargetId}, found ${matches.length}` +
            (failures.length ? `; scripting failed: ${failures.join("; ")}` : "")
          );
        }
        return matches[0];
      },
      { expectedTargetId: targetId, expectedUrl }
    );
  } finally {
    await page.evaluate(() => {
      delete globalThis.__ABX_SINGLEFILE_TARGET_ID__;
    });
  }
  if (!Number.isInteger(tab?.id)) {
    throw new Error(`No chrome.tabs id maps to target ${targetId}`);
  }
  return { targetId, tab };
}

// SingleFile inlines adopted sheets in each shadow root. A single shared
// sheet can then exceed V8's maximum string length during serialization.
// Grouping needs JavaScript on replay, so keep ordinary captures independent
// of it. Count CSS code units once per reused sheet, without copying its text.
function needsStylesheetGrouping(page) {
  return page.evaluate(maxLength => {
    const roots = [document];
    const lengths = new Map();
    let expandedLength = 0;
    while (roots.length) {
      const root = roots.pop();
      for (const sheet of root.adoptedStyleSheets) {
        if (sheet.disabled) continue;
        if (!lengths.has(sheet)) {
          lengths.set(sheet, null);
          continue;
        }
        let length = lengths.get(sheet);
        if (length === null) {
          length = 0;
          for (const rule of sheet.cssRules) length += rule.cssText.length;
          lengths.set(sheet, length);
          expandedLength += length; // Include the first use now that we know it repeats.
        }
        expandedLength += length;
        if (expandedLength > maxLength) return true;
      }
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT);
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        if (node.shadowRoot) roots.push(node.shadowRoot);
      }
    }
    return false;
  }, require("node:buffer").constants.MAX_STRING_LENGTH);
}

function needsFontPruning(page) {
  return page.evaluate(() => {
    // SingleFile otherwise embeds a data URL for every @font-face before
    // deduplication. When redundant faces alone outnumber DOM elements,
    // checking used fonts per element is cheaper than expanding them all.
    // Keep distinct faces for responsive layouts on ordinary pages.
    if (!document.fonts.size) return false;
    const elements = document.getElementsByTagName("*").length;
    if (document.fonts.size <= elements) return false;
    let duplicates = 0;
    for (const sheet of document.styleSheets) {
      if (sheet.disabled) continue;
      let rules;
      try {
        rules = sheet.cssRules;
      } catch (error) {
        if (error.name === "SecurityError") continue; // Cross-origin stylesheet.
        throw error;
      }
      const seen = new Set();
      for (const rule of rules) {
        if (!(rule instanceof CSSFontFaceRule)) continue;
        const text = rule.cssText;
        if (seen.has(text) && ++duplicates > elements) return true;
        seen.add(text);
      }
    }
    return false;
  });
}

async function saveSinglefileWithExtension(page, extension, options = {}) {
  if (!extension?.version) {
    throw new Error("SingleFile extension not found or not loaded");
  }

  // Tab lookup and profile messages are local worker calls. A suspended
  // worker must not tie up the shared profile for the download timeout.
  const handshakeMs = Math.min(options.timeoutMs || 10000, 10000);
  const { targetId, tab } = await chromeUtils.withTimeout(
    () => getExactChromeTab(extension, page), handshakeMs, "SingleFile tab lookup timed out"
  );
  const currentUrl = await page.url();
  if (tab.url !== currentUrl) {
    throw new Error(
      `Chrome target URL mismatch for ${targetId}: page=${currentUrl}, tab=${tab.url}`
    );
  }
  const ignoredSchemes = new Set([
    "about",
    "chrome",
    "chrome-extension",
    "data",
    "javascript",
    "blob",
  ]);
  if (ignoredSchemes.has(new URL(currentUrl).protocol.replace(":", ""))) {
    return null;
  }

  const outputPath =
    options.outputPath || path.join(SNAPSHOT_OUTPUT_DIR, "singlefile.html");
  await fs.promises.mkdir(CHROME_DOWNLOADS_DIR, { recursive: true });

  const timeoutMs = options.timeoutMs || getSinglefileDownloadWaitTimeoutMs();
  const saveStartedAt = Date.now();
  const deadline = saveStartedAt + timeoutMs;
  console.error(
    `[singlefile] saving exact target=${targetId} tab=${tab.id} url=${tab.url}`
  );
  let helperPage;
  let releaseSinglefileLock;
  let downloadedPath;
  let originalProfileOptions;
  let profileRelease;
  const updateProfile = options => chromeUtils.withTimeout(
    () => helperPage.evaluate(options => chrome.runtime.sendMessage({
      method: "config.updateProfile", ...options,
    }), options),
    handshakeMs,
    "SingleFile profile update timed out"
  );
  const releaseProfile = () => {
    if (!profileRelease) profileRelease = (async () => {
      if (originalProfileOptions) {
        await updateProfile(originalProfileOptions);
      }
      releaseSinglefileLock?.();
      releaseSinglefileLock = null;
      console.error(`[singlefile] phase=profile-released elapsed_ms=${Date.now() - saveStartedAt}`);
    })();
    return profileRelease;
  };
  // The download observer is a separate extension page. Losing the source
  // renderer leaves its evaluation alive, but no HTML can arrive from that tab.
  let rejectCapture;
  let sourceSession;
  // A reload destroys SingleFile's content script even when the URL, tab
  // and renderer all survive. CDP separates document commits from history
  // changes. Neither a hash change nor a subframe replaces our source.
  const onNavigation = ({ frame }) => {
    if (captureStarted && !frame.parentId)
      rejectCapture(new Error("SingleFile source document replaced"));
  };
  const onCrash = error => rejectCapture(error);
  const onClose = () => rejectCapture(new Error("SingleFile source tab closed"));
  const stopWatching = () => {
    sourceSession?.off("Page.frameNavigated", onNavigation);
    page.off("error", onCrash);
    page.off("close", onClose);
  };
  let captureStarted = false;
  let captureError = null;
  const expiredBeforeWait = "SingleFile download deadline exceeded";
  let downloadTimeoutMessage;
  try {
    // Only SingleFile's temporary shared profile and toolbar action need
    // serialization. Chrome's persistent owner keeps GUID download routing;
    // holding a browser-wide lock here stalled unrelated WACZ exports.
    const [groupStylesheets, pruneFonts] = await Promise.all([
      needsStylesheetGrouping(page),
      needsFontPruning(page),
    ]);
    const lockStartedAt = Date.now();
    console.error("[singlefile] phase=singlefile-lock waiting");
    releaseSinglefileLock = await chromeUtils.acquireSessionLock(
      path.join(CHROME_DOWNLOADS_DIR, ".singlefile.lock"), timeoutMs
    );
    console.error(`[singlefile] phase=singlefile-lock elapsed_ms=${Date.now() - lockStartedAt}`);
    console.error(`[singlefile] phase=helper-navigation started elapsed_ms=${Date.now() - saveStartedAt}`);
    helperPage = await chromeUtils.openExtensionPage(
      page.browser(),
      `chrome-extension://${extension.id}${SERVICE_WORKER_WAKE_PATH}`,
      Math.max(1, deadline - Date.now())
    );
    // A snapshot is replayed at other viewport sizes. SingleFile's default
    // optimizations discard currently hidden images and alternate media rules.
    // Font pruning also drops fonts used only by other media rules and walks
    // every element's computed/pseudo-element styles. Prefer keeping those
    // fonts unless a repeated font table would be even more expensive.
    // Use its normal configuration API, restoring the persona's preferences
    // after this capture while still holding the SingleFile profile lock.
    console.error(`[singlefile] phase=helper-profile started elapsed_ms=${Date.now() - saveStartedAt}`);
    const { profileName, profile, captureProfile } = await chromeUtils.withTimeout(
      () => helperPage.evaluate(async (tabId, groupStylesheets, pruneFonts) => {
        const [result] = await chrome.scripting.executeScript({
          target: { tabId },
          func: async () => chrome.runtime.sendMessage({ method: "bootstrap.init" }),
        });
        const { options } = result.result;
        const profile = {};
        const captureProfile = {};
        if (groupStylesheets) {
          profile.groupDuplicateStylesheets = options.groupDuplicateStylesheets;
          captureProfile.groupDuplicateStylesheets = true;
        }
        for (const key of ["removeHiddenElements", "removeUnusedStyles", "removeAlternativeMedias", "removeAlternativeImages", "removeUnusedFonts"]) {
          profile[key] = options[key];
          captureProfile[key] = key === "removeUnusedFonts" && pruneFonts;
        }
        return { profileName: options.profileName, profile, captureProfile };
      }, tab.id, groupStylesheets, pruneFonts),
      handshakeMs,
      "SingleFile profile lookup timed out"
    );
    // Save the original values before sending the mutation. A lost reply
    // does not mean the worker failed to apply the temporary preferences.
    originalProfileOptions = { profileName, profile };
    await updateProfile({ profileName, profile: captureProfile });
    // Use Chrome's actual toolbar action. Importing SingleFile's source modules
    // bypasses its bundled entrypoint and breaks bare imports in current releases.
    // Register download listeners first; a small page can finish immediately.
    console.error(`[singlefile] phase=helper-bindings started elapsed_ms=${Date.now() - saveStartedAt}`);
    await helperPage.exposeFunction("archiveboxReleaseProfile", releaseProfile);
    // Once Chrome owns the download a source tab can close normally.
    await helperPage.exposeFunction("archiveboxContentReady", stopWatching);
    await helperPage.exposeFunction("archiveboxDownloadMatchesContent", async (filename, digest) => {
      const hash = createHash("sha256");
      for await (const chunk of fs.createReadStream(filename)) hash.update(chunk);
      const matches = hash.digest("hex") === digest;
      if (matches) console.error("[singlefile] matched exact-tab HTML bytes to completed download");
      return matches;
    });
    await helperPage.exposeFunction("archiveboxStartCapture", async () => {
      // Another snapshot can have focus in this shared browser. Chrome
      // actions must be dispatched on the exact saved tab.
      await page.bringToFront();
      if (TIMELINE_ENABLED) {
        console.error(`[timeline] event=singlefile_capture_begin monotonic_ns=${process.hrtime.bigint()}`);
      }
      console.error(`[singlefile] phase=capture started elapsed_ms=${Date.now() - saveStartedAt}`);
      captureStarted = true;
      // Puppeteer's extension objects cover unpacked builds only. Chrome's
      // toolbar command also accepts the profile's original Web Store ID.
      // It requires the enclosing tab target, not its page or chrome.tabs ID.
      await chromeUtils.sendBrowserCommand(page.browser(), "Extensions.triggerAction", {
        id: extension.id, targetId: page._tabId,
      });
    });
    sourceSession = await page.createCDPSession();
    await sourceSession.send("Page.enable");
    const downloadTimeoutMs = deadline - Date.now();
    if (downloadTimeoutMs <= 0) throw new Error(expiredBeforeWait);
    downloadTimeoutMessage = `SingleFile download for tab ${tab.id} did not complete within ${downloadTimeoutMs}ms`;
    // The capture budget belongs to this process: renderer timers can stop
    // advancing while Chrome is busy, but cancellation must precede our caller.
    const sourceLost = new Promise((_, reject) => {
      rejectCapture = reject;
      sourceSession.on("Page.frameNavigated", onNavigation);
      page.once("error", onCrash);
      page.once("close", onClose);
      if (page.isClosed()) onClose();
    });
    const waitForDownload = () => helperPage.evaluate(async ({ exactTab, extensionId }) => {
        return await new Promise((resolve, reject) => {
          let downloadUrl = null;
          let contentDigest = null;
          let contentSize = null;
          let contentParts = [];
          let settled = false;
          const startedAfter = new Date().toISOString();
          const cleanup = () => {
            chrome.downloads.onChanged.removeListener(onChanged);
            chrome.runtime.onMessage.removeListener(onMessage);
          };
          const fail = (error) => {
            if (settled) return;
            settled = true;
            cleanup();
            reject(error);
          };
          const acceptCompleted = async (item) => {
            if (settled || item?.state !== "complete" || item.byExtensionId !== extensionId ||
                new Date(item.startTime) < new Date(startedAfter)) {
              return false;
            }
            if (!downloadUrl || item.url !== downloadUrl) {
              // SingleFile resends the exact tab's HTML in chunks when the
              // background worker cannot fetch its blob URL. Its replacement
              // blob has a different URL: correlate the actual downloaded bytes,
              // never the newest download or a possibly shared page filename.
              if (!contentDigest || item.fileSize !== contentSize ||
                  !(await window.archiveboxDownloadMatchesContent(item.filename, contentDigest))) {
                return false;
              }
            }
            if (settled) return true;
            settled = true;
            cleanup();
            if (!item.filename) {
              reject(new Error(`SingleFile download ${item.id} has no filename`));
            } else {
              resolve(item.filename);
            }
            return true;
          };
          const onChanged = (change) => {
            (async () => {
              if (!change.state) return;
              const [item] = await chrome.downloads.search({ id: change.id });
              if (change.state.current === "interrupted" && downloadUrl && item?.url === downloadUrl) {
                fail(new Error(`SingleFile download ${change.id} was interrupted`));
              } else if (change.state.current === "complete") {
                await acceptCompleted(item);
              }
            })().catch(fail);
          };
          const findCompleted = async () => {
            for (const item of await chrome.downloads.search({ startedAfter })) {
              if (await acceptCompleted(item)) break;
            }
          };
          const onMessage = (message, sender) => {
            if (sender.tab?.id !== exactTab.id) return;
            // SingleFile can leave a failed task marked "processing" after
            // serialization throws. Its error message is terminal: no download
            // will follow. Do not include details, which contain the page URL.
            if (message.method === "ui.processError") {
              fail(new Error(`SingleFile capture failed: ${message.error || "unknown error"}`));
              return;
            }
            if (!message.method?.endsWith(".download")) return;
            // Do not return a Promise from this listener: SingleFile's own
            // background listener must provide the download response.
            (async () => {
              if (message.blobURL) {
                downloadUrl = message.blobURL;
                await window.archiveboxContentReady();
              } else if (typeof message.content === "string" && !message.compressContent) {
                contentParts.push(message.content);
                if (message.truncated && !message.finished) return;
                await window.archiveboxContentReady();
                const content = new TextEncoder().encode(contentParts.join(""));
                contentParts = [];
                contentSize = content.byteLength;
                const digest = await crypto.subtle.digest("SHA-256", content);
                contentDigest = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
              } else {
                return;
              }
              await findCompleted();
            })().catch(fail);
          };
          chrome.downloads.onChanged.addListener(onChanged);
          chrome.runtime.onMessage.addListener(onMessage);
          window.archiveboxStartCapture().then(async () => {
            // Native saveTabs copies the profile into its task before adding
            // it to downloads.getInfo. Once registered, this capture no longer
            // reads shared preferences. Restore them and admit the next tab
            // while this task renders/downloads using its own options.
            while (!settled) {
              // SingleFile 1.42 wraps the former task array with queue state.
              const response = await chrome.runtime.sendMessage({ method: "downloads.getInfo" });
              const tasks = Array.isArray(response) ? response : response.tasks;
              if (tasks.some(task => task.tabId === exactTab.id)) {
                await window.archiveboxReleaseProfile();
                return;
              }
              await new Promise(resolve => setTimeout(resolve, 50));
            }
          }).catch(fail);
        });
      },
      { exactTab: tab, extensionId: extension.id });
    downloadedPath = await chromeUtils.withTimeout(
      () => Promise.race([sourceLost, waitForDownload()]),
      downloadTimeoutMs,
      downloadTimeoutMessage
    );
    console.error(`[singlefile] phase=download completed elapsed_ms=${Date.now() - saveStartedAt}`);
    // The source renderer still holds SingleFile's detached DOM and serialized
    // styles. Reclaim them before screenshot and PDF allocate their own buffers
    // in the same renderer. The completed download survives a closed tab.
    if (!page.isClosed()) {
      await sourceSession.send("HeapProfiler.collectGarbage").catch(error => {
        if (!sourceSession.detached) console.error(`[singlefile] cleanup: ${error.message}`);
      });
    }
  } catch (error) {
    stopWatching();
    if (TIMELINE_ENABLED &&
        (error?.message === expiredBeforeWait || (downloadTimeoutMessage && error?.message === downloadTimeoutMessage))) {
      console.error(`[timeline] event=singlefile_download_timeout monotonic_ns=${process.hrtime.bigint()}`);
    }
    captureError = error;
    if (captureStarted) {
      // Either the capture deadline or a CDP failure can end our wait.
      // Use the extension's pending-task API: the captured renderer may be
      // stalled and unable to execute a cancellation message itself.
      await chromeUtils.withTimeout(
        () => helperPage.evaluate(async (tabId) => {
          const response = await chrome.runtime.sendMessage({ method: "downloads.getInfo" });
          const tasks = Array.isArray(response) ? response : response.tasks;
          for (const task of tasks.filter(task => task.tabId === tabId)) {
            // SingleFile accepts string IDs; numeric 0 selects its tab fallback.
            await chrome.runtime.sendMessage({ method: "downloads.cancel", taskId: String(task.id) });
          }
        }, tab.id),
        DOWNLOAD_WAIT_RESERVE_MS,
        "SingleFile cancellation deadline exceeded"
      ).catch(cancelError => console.error("SingleFile cancellation failed:", cancelError));
    }
    throw error;
  } finally {
    try {
      stopWatching();
      await releaseProfile();
    } catch (error) {
      // Browser interruption can detach the helper during capture and cleanup.
      // Retain the initiating error, but still fail a successful capture if its
      // normal profile restoration fails.
      // oxlint-disable-next-line no-unsafe-finally -- Only propagate cleanup failures after a successful capture.
      if (!captureError) throw error;
      console.error(`SingleFile profile restoration failed: ${error.stack || error.message}`);
    } finally {
      releaseSinglefileLock?.();
      await sourceSession?.detach().catch(() => {});
      if (helperPage) await chromeUtils.closeExtensionPage(helperPage).catch(() => {});
    }
  }
  // The exact GUID download is complete and exclusively ours. Restore browser
  // state before publishing to an archive filesystem: a slow mount must not
  // hold the SingleFile profile lock and stall other SingleFile captures.
  console.error(`[singlefile] phase=browser-released elapsed_ms=${Date.now() - saveStartedAt}`);
  const stat = await fs.promises.stat(downloadedPath);
  console.error(`[singlefile] phase=file-stat completed elapsed_ms=${Date.now() - saveStartedAt}`);
  if (stat.size <= 0) {
    throw new Error(`SingleFile download is empty: ${downloadedPath}`);
  }
  if (path.resolve(downloadedPath) !== path.resolve(outputPath)) {
    // cwd already pins the output directory on remote mounts.
    const dest = path.relative(process.cwd(), path.resolve(outputPath));
    await chromeUtils.moveBrowserDownload(downloadedPath, dest, phase => {
      console.error(`[singlefile] phase=file-${phase} started elapsed_ms=${Date.now() - saveStartedAt}`);
    });
  }
  console.error(`[singlefile] phase=file-saved elapsed_ms=${Date.now() - saveStartedAt}`);
  return outputPath;
}

async function main() {
  const startedAt = Date.now();
  const args = parseArgs();
  const url = args.url;
  const outputPath =
    args.output_path || path.join(SNAPSHOT_OUTPUT_DIR, "singlefile.html");
  if (!url) {
    console.error("Usage: singlefile_extension_save.js --url=<url>");
    process.exit(1);
  }

  let browser = null;
  try {
    const connection = await chromeUtils.connectToPage({
      networkEnabled: false,
      chromeSessionDir: CHROME_SESSION_DIR,
      timeoutMs: getSinglefileDownloadWaitTimeoutMs(hookConfig, 0),
      requireTargetId: true,
      requireBrowserReady: true,
      waitForNavigationComplete: true,
    });
    browser = connection.browser;
    console.error(`[singlefile] phase=connect elapsed_ms=${Date.now() - startedAt}`);

    const sessionEntry = chromeUtils.findExtensionMetadataByName(
      connection.extensions || [],
      EXTENSION.name
    );
    if (!sessionEntry?.id) {
      throw new Error("SingleFile extension metadata is missing from browser.json");
    }
    const extension = { ...sessionEntry };
    const manifest =
      chromeUtils.loadExtensionManifest(extension.unpacked_path) || {};
    const preferredTargetUrl = sessionEntry.target_url ||
      (manifest.background?.service_worker
        ? `chrome-extension://${extension.id}/${manifest.background.service_worker}`
        : null);
    const extensionTarget = await chromeUtils.waitForExtensionTargetHandle(
      browser,
      extension.id,
      Math.min(10000, getSinglefileDownloadWaitTimeoutMs()),
      preferredTargetUrl,
      { wakePath: SERVICE_WORKER_WAKE_PATH }
    );
    await chromeUtils.loadExtensionFromTarget([extension], extensionTarget);
    console.error(`[singlefile] phase=extension elapsed_ms=${Date.now() - startedAt}`);

    const savedPath = await saveSinglefileWithExtension(
      connection.page,
      extension,
      { outputPath, timeoutMs: getSinglefileDownloadWaitTimeoutMs() }
    );
    if (!savedPath) {
      console.error(`[singlefile] unsupported URL scheme: ${url}`);
      process.exitCode = 3;
      return;
    }
    console.log(savedPath);
  } catch (error) {
    // Context-loss messages alone cannot distinguish helper setup from capture.
    console.error(`[❌] ${error.stack || error.message || error}`);
    process.exitCode = 4;
  } finally {
    if (browser) await browser.disconnect().catch(() => {});
  }
}

if (require.main === module) main();

module.exports = {
  EXTENSION,
  getSinglefileDownloadWaitTimeoutMs,
  needsStylesheetGrouping,
  needsFontPruning,
  saveSinglefileWithExtension,
};
