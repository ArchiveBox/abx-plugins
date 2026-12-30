#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
/**
 * Capture redirect chain using CDP during page navigation.
 *
 * This hook sets up CDP listeners BEFORE chrome_navigate to capture the
 * redirect chain from the initial request. It stays alive through navigation
 * and emits JSONL on SIGTERM.
 *
 * Usage: on_Snapshot__25_redirects.daemon.bg.js --url=<url>
 * Output: Writes redirects.jsonl
 */


const installShutdownHandler = require("../base/daemon_lifecycle.js").captureShutdownSignals();

const fs = require("fs");
const path = require("path");

// Import generic helpers from base/utils.js
const {
  ensureNodeModuleResolution,
  getEnvBool,
  getEnvInt,
  loadConfig,
  normalizeUrl,
  parseArgs,
  emitArchiveResultRecord,
  writeFileAtomic,
  emitProcessReady,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);

// Import chrome-specific utilities from chrome_utils.js
const {
  connectToPage,
  resolvePuppeteerModule,
  waitForNavigationComplete,
} = require("../chrome/chrome_utils.js");
const puppeteer = resolvePuppeteerModule();

const PLUGIN_NAME = "redirects";
const PLUGIN_DIR = path.basename(__dirname);
const hookConfig = loadConfig();
const SNAP_DIR = path.resolve((hookConfig.SNAP_DIR || ".").trim());
const OUTPUT_DIR = path.join(SNAP_DIR, PLUGIN_DIR);
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);
const OUTPUT_FILE = "redirects.jsonl";
const OUTPUT_PATH_STR = `${PLUGIN_DIR}/${OUTPUT_FILE}`;
const CHROME_SESSION_DIR = "../chrome";
const JS_REDIRECT_SETTLE_MS = 10000;

// Global state
let redirectChain = [];
let originalUrl = "";
let finalUrl = "";
let page = null;
let initialRecorded = false;
let writeFailure = null;
let metaRefresh = null;
let lastObservedUrl = "";
const seenTransitions = new Set();
let lastProgressLine = "";

function appendRedirectEntry(outputPath, entry) {
  const key = JSON.stringify([
    entry.from_url || null,
    entry.to_url || null,
    entry.status || null,
  ]);
  if (seenTransitions.has(key)) {
    return false;
  }
  try {
    const line = JSON.stringify(entry) + "\n";
    if (redirectChain.length) fs.appendFileSync(outputPath, line);
    else writeFileAtomic(outputPath, line);
  } catch (error) {
    writeFailure ||= error;
    return false;
  }
  seenTransitions.add(key);
  redirectChain.push(entry);
  if (entry.to_url && entry.to_url.startsWith("http")) {
    finalUrl = entry.to_url;
    lastObservedUrl = entry.to_url;
  }
  const redirectCount = countRedirects();
  const progressLine =
    redirectCount === 0
      ? "0 redirects"
      : `${redirectCount} redirect${redirectCount === 1 ? "" : "s"} -> ${
          entry.to_url || finalUrl || originalUrl
        }`;
  if (progressLine !== lastProgressLine) {
    console.error(progressLine);
    lastProgressLine = progressLine;
  }
  return true;
}

// The "initial" entry records the first request, not a redirect.
function countRedirects() {
  return redirectChain.filter((redirect) => redirect.type !== "initial").length;
}

async function setupRedirectListener() {
  const outputPath = path.join(OUTPUT_DIR, OUTPUT_FILE);
  const timeout = getEnvInt("REDIRECTS_TIMEOUT", 30) * 1000;


  // Connect to Chrome page using shared utility
  const connection = await connectToPage({
    captureResponseBodies: false,
    chromeSessionDir: CHROME_SESSION_DIR,
    timeoutMs: timeout,
    puppeteer,
  });
  page = connection.page;

  // Track main-frame navigation requests using Puppeteer's canonical request model.
  page.on("request", (request) => {
    try {
      if (
        !request.isNavigationRequest() ||
        request.frame() !== page.mainFrame()
      ) {
        return;
      }
      const requestUrl = request.url();
      if (!requestUrl.startsWith("http")) {
        return;
      }

      const redirectChain = request.redirectChain();

      if (!initialRecorded) {
        appendRedirectEntry(outputPath, {
          timestamp: new Date().toISOString(),
          from_url: null,
          to_url: requestUrl,
          status: null,
          type: "initial",
        });
        initialRecorded = true;
      }

      const previousRequest = redirectChain.at(-1);
      const previousResponse = previousRequest?.response?.();
      if (previousRequest && previousResponse) {
        appendRedirectEntry(outputPath, {
          timestamp: new Date().toISOString(),
          from_url: previousRequest.url(),
          to_url: requestUrl,
          status: previousResponse.status(),
          type: "http",
        });
      }

    } catch (e) {
      return;
    }
  });

  // A redirect must actually navigate. A script URL or a refresh directive
  // may never run, and a new request may be cancelled before it commits.
  page.on("domcontentloaded", async () => {
    const source = page.url();
    const refresh = await page.evaluate(() => {
      const content = document.querySelector('meta[http-equiv="refresh" i]')?.content;
      const target = content?.match(/url=['"]?([^'";\s]+)['"]?/i)?.[1];
      return target ? { content, url: new URL(target, document.baseURI).href } : null;
    }).catch(() => null);
    if (source === page.url()) metaRefresh = refresh;
  });

  page.on("framenavigated", (frame) => {
    try {
      if (frame !== page.mainFrame()) return;
      const newUrl = frame.url();
      if (!newUrl || !newUrl.startsWith("http")) return;
      if (!lastObservedUrl) {
        lastObservedUrl = newUrl;
        return;
      }
      if (newUrl === lastObservedUrl) return;
      appendRedirectEntry(outputPath, {
        timestamp: new Date().toISOString(),
        from_url: lastObservedUrl,
        to_url: newUrl,
        status: null,
        type: metaRefresh?.url === newUrl ? "meta_refresh" : "javascript",
        ...(metaRefresh?.url === newUrl ? { content: metaRefresh.content } : {}),
      });
      metaRefresh = null;
    } catch (e) {
      // Ignore frame navigation errors
    }
  });

  return { browser: connection.browser, page };
}

async function settleForLateRedirects(page, durationMs, intervalMs = 500) {
  const deadline = Date.now() + durationMs;
  while (Date.now() < deadline) {
    try {
      const currentUrl = page.url();
      if (
        currentUrl &&
        currentUrl.startsWith("http") &&
        lastObservedUrl &&
        currentUrl !== lastObservedUrl
      ) {
        appendRedirectEntry(path.join(OUTPUT_DIR, OUTPUT_FILE), {
          timestamp: new Date().toISOString(),
          from_url: lastObservedUrl,
          to_url: currentUrl,
          status: null,
          type: "javascript",
        });
      }
    } catch (e) {
      // Ignore transient page access errors while settling.
    }
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
}

function emitResult(result) {
  emitArchiveResultRecord(result.status, result.output_str, {
    plugin: result.plugin,
    original_url: result.original_url,
    final_url: result.final_url,
    redirect_count: result.redirect_count,
    is_redirect: result.is_redirect,
  });
  return Promise.resolve();
}

async function handleShutdown(signal) {
  console.error(`\nReceived ${signal}, emitting final results...`);

  // Emit final JSONL result to stdout
  const result = {
    type: "ArchiveResult",
    status: writeFailure ? "failed" : initialRecorded ? "succeeded" : "noresults",
    output_str: writeFailure?.message || (initialRecorded ? OUTPUT_PATH_STR : "No navigation recorded"),
    plugin: PLUGIN_NAME,
    original_url: originalUrl,
    final_url: finalUrl || originalUrl,
    redirect_count: countRedirects(),
    // finalUrl is Chrome's serialized URI; originalUrl is the snapshot URL as
    // typed (/über, no trailing "/"). Compare them in the same form.
    is_redirect:
      countRedirects() > 0 ||
      Boolean(finalUrl && normalizeUrl(finalUrl) !== normalizeUrl(originalUrl)),
  };

  await emitResult(result);
  process.exit(writeFailure ? 1 : 0);
}

installShutdownHandler(handleShutdown);

async function main() {
  const args = parseArgs();
  const url = args.url;

  if (!url) {
    console.error("Usage: on_Snapshot__25_redirects.daemon.bg.js --url=<url>");
    process.exit(1);
  }

  originalUrl = url;

  if (!getEnvBool("REDIRECTS_ENABLED", true)) {
    console.error("Skipping (REDIRECTS_ENABLED=False)");
    emitArchiveResultRecord("skipped", "REDIRECTS_ENABLED=False");
    process.exit(0);
  }

  const timeout = getEnvInt("REDIRECTS_TIMEOUT", 30) * 1000;

  try {
    // Set up redirect listener BEFORE navigation
    await setupRedirectListener();
    emitProcessReady("redirects listener attached");
    console.error("0 redirects");
    lastProgressLine = "0 redirects";

    // Wait for navigation to settle, then leave extra time for late JS redirects.
    try {
      await waitForNavigationComplete(CHROME_SESSION_DIR, timeout * 4, 1000);
    } catch (e) {
      console.error(`WARN: ${e.message}`);
    }
    await settleForLateRedirects(page, JS_REDIRECT_SETTLE_MS);
    await handleShutdown("DONE");
  } catch (e) {
    const error = `${e.name}: ${e.message}`;
    console.error(`ERROR: ${error}`);

    await emitResult({
      type: "ArchiveResult",
      status: "failed",
      output_str: error,
    });
    process.exit(1);
  }
}

main().catch(async (e) => {
  console.error(`Fatal error: ${e.message}`);
  await emitResult({
    type: "ArchiveResult",
    status: "failed",
    output_str: `${e.name}: ${e.message}`,
  });
  process.exit(1);
});
