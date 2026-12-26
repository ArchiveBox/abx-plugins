#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,./config.json:required_binaries node
// /// script
// ///
/**
 * Capture original request + response headers for the main navigation.
 *
 * This hook sets up CDP listeners BEFORE chrome_navigate loads the page,
 * then waits for navigation to complete. It records the last top-level
 * request and response headers together, after redirects and challenges.
 *
 * Usage: on_Snapshot__27_headers.daemon.bg.js --url=<url>
 * Output: Writes headers.json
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
  parseArgs,
  emitArchiveResultRecord,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);

// Import chrome-specific utilities from chrome_utils.js
const {
  connectToPage,
  findExtensionMetadataByName,
  resolvePuppeteerModule,
  waitForNavigationComplete,
} = require("../chrome/chrome_utils.js");
const puppeteer = resolvePuppeteerModule();

const PLUGIN_DIR = path.basename(__dirname);
const hookConfig = loadConfig();
const SNAP_DIR = path.resolve((hookConfig.SNAP_DIR || ".").trim());
const OUTPUT_DIR = path.join(SNAP_DIR, PLUGIN_DIR);
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);
const OUTPUT_FILE = "headers.json";
const OUTPUT_PATH_STR = `${PLUGIN_DIR}/${OUTPUT_FILE}`;
const CHROME_SESSION_DIR = "../chrome";

let browser = null;
let page = null;
let shuttingDown = false;
let headersWritten = false;

let mainFrameId = null;
let mainDocumentRequestId = null;
let requestUrl = null;
let pendingRequestHeaders = null;
let requestHeaders = null;
let responseHeaders = null;
let responseStatus = null;
let responseStatusText = null;
let responseUrl = null;
let originalUrl = null;
let latestNavigationState = null;
let headersReadyResolve = null;
let headersReadyReject = null;
let lastProgressLine = "";
let lastMainRequestFailure = "";
let mainRequestFailureTimer = null;
const MAIN_REQUEST_FAILURE_GRACE_MS = 5000;
const headersReady = new Promise((resolve) => {
  headersReadyResolve = resolve;
}).catch((error) => {
  throw error;
});
const headersReadyFailure = new Promise((_, reject) => {
  headersReadyReject = reject;
});

function emitProgress(line) {
  if (!line || line === lastProgressLine) return;
  console.error(line);
  lastProgressLine = line;
}

function getFinalUrl(navigationState = null) {
  return navigationState?.finalUrl || page?.url() || null;
}

function isMainDocumentNetworkEvent(params) {
  try {
    if (!params) return false;
    if (mainFrameId && params.frameId && params.frameId !== mainFrameId)
      return false;

    const eventType = (params.type || "").toLowerCase();
    if (eventType && eventType !== "document") return false;

    const url = params.request?.url || params.response?.url || "";
    return Boolean(url && url.startsWith("http"));
  } catch (error) {
    return false;
  }
}

function rememberMainRequest(requestId) {
  if (!requestId) return;
  mainDocumentRequestId = requestId;
  if (mainRequestFailureTimer) {
    clearTimeout(mainRequestFailureTimer);
    mainRequestFailureTimer = null;
  }
}

function writeHeadersFile(navigationState = null, forceRewrite = false) {
  if (!responseHeaders) return;
  if (headersWritten && !forceRewrite) return;
  if (mainRequestFailureTimer) {
    clearTimeout(mainRequestFailureTimer);
    mainRequestFailureTimer = null;
  }

  const outputPath = path.join(OUTPUT_DIR, OUTPUT_FILE);
  const responseHeadersWithStatus = {
    ...responseHeaders,
  };

  if (
    responseStatus !== null &&
    responseStatus !== undefined &&
    responseHeadersWithStatus[":status"] === undefined
  ) {
    responseHeadersWithStatus[":status"] = String(responseStatus);
  }

  const record = {
    url: requestUrl || originalUrl,
    final_url: getFinalUrl(navigationState),
    status: responseStatus !== undefined ? responseStatus : null,
    request_headers: requestHeaders || {},
    response_headers: responseHeadersWithStatus,
    headers: responseHeadersWithStatus, // backwards compatibility
  };

  if (responseStatusText) {
    record.statusText = responseStatusText;
  }
  if (responseUrl) {
    record.response_url = responseUrl;
  }

  // A remote mount can forget an empty prefix between readiness and capture.
  // Recreate only the plugin directory, never a deleted snapshot.
  if (!fs.existsSync(OUTPUT_DIR)) fs.mkdirSync(OUTPUT_DIR);
  fs.writeFileSync(outputPath, JSON.stringify(record, null, 2));
  const wasWritten = headersWritten;
  headersWritten = true;
  const headerCount = Object.keys(responseHeadersWithStatus).length;
  emitProgress(`${headerCount} response headers saved`);
  if (!wasWritten && headersReadyResolve) {
    headersReadyResolve();
  }
}

async function setupListener() {
  const outputPath = path.join(OUTPUT_DIR, OUTPUT_FILE);
  const timeout = getEnvInt("HEADERS_TIMEOUT", getEnvInt("TIMEOUT", 30)) * 1000;
  try {
    fs.unlinkSync(outputPath);
  } catch (error) {}
  const connection = await connectToPage({
    networkEnabled: false,
    chromeSessionDir: CHROME_SESSION_DIR,
    timeoutMs: timeout,
    puppeteer,
  });
  const { cdpSession } = connection;

  // This session consumes metadata only. Opt out of Chrome's per-session
  // response body cache while responses records the bytes independently.
  await cdpSession.send("Network.enable", { maxTotalBufferSize: 0, maxResourceBufferSize: 0 });

  cdpSession.on("Network.requestWillBeSent", (params) => {
    try {
      if (!isMainDocumentNetworkEvent(params)) return;
      if (!mainFrameId && params.frameId) {
        mainFrameId = params.frameId;
      }
      rememberMainRequest(params.requestId);
      requestUrl = requestUrl || params.request?.url;
      pendingRequestHeaders = params.request?.headers || {};
    } catch (e) {
      // Ignore errors
    }
  });

  cdpSession.on("Network.responseReceived", (params) => {
    try {
      if (!isMainDocumentNetworkEvent(params)) return;
      if (mainDocumentRequestId && params.requestId !== mainDocumentRequestId)
        return;

      const response = params.response || {};
      const status = response.status;
      if (status >= 300 && status < 400) return;

      rememberMainRequest(params.requestId);
      requestUrl = requestUrl || response.url || originalUrl;
      // An aborted navigation must not pair a new request with the previous response.
      requestHeaders = pendingRequestHeaders;
      responseHeaders = response.headers || {};
      responseStatus = status || null;
      responseStatusText = response.statusText || null;
      responseUrl = response.url || null;
      writeHeadersFile(null, true);
    } catch (e) {
      // A write error must finish the hook instead of waiting for another
      // main-document response that may never arrive.
      headersReadyReject(e);
    }
  });

  cdpSession.on("Network.loadingFailed", (params) => {
    try {
      if (headersWritten) return;
      if (!mainDocumentRequestId || params.requestId !== mainDocumentRequestId)
        return;

      lastMainRequestFailure = params.errorText || "Main request failed";
      if (mainRequestFailureTimer) {
        clearTimeout(mainRequestFailureTimer);
      }
      mainRequestFailureTimer = setTimeout(() => {
        if (!headersWritten && headersReadyReject) {
          headersReadyReject(new Error(lastMainRequestFailure));
        }
      }, MAIN_REQUEST_FAILURE_GRACE_MS);
    } catch (e) {
      // Ignore errors
    }
  });

  // Create the output file only after listeners are attached so callers can
  // use its existence as a readiness signal before triggering navigation.
  // Removing the previous headers may have removed the last object here.
  if (!fs.existsSync(OUTPUT_DIR)) fs.mkdirSync(OUTPUT_DIR);
  fs.closeSync(fs.openSync(outputPath, "a"));

  return connection;
}

function emitResult(status = "succeeded", outputStr = OUTPUT_PATH_STR) {
  if (shuttingDown) return Promise.resolve();
  shuttingDown = true;
  // Keep cookies and request headers in the artifact. Search only needs
  // the final document status, even when Chrome displays its own error page.
  const extra = status === "succeeded" && Number.isInteger(responseStatus)
    ? { output_json: { status: responseStatus } }
    : {};
  emitArchiveResultRecord(status, outputStr, extra);
  return Promise.resolve();
}

async function handleShutdown(signal) {
  console.error(`\nReceived ${signal}, emitting final results...`);
  if (!headersWritten || latestNavigationState) {
    writeHeadersFile(latestNavigationState, true);
  }
  if (headersWritten) {
    await emitResult("succeeded", OUTPUT_PATH_STR);
  } else {
    await emitResult("failed", "No headers captured");
  }

  if (browser) {
    try {
      browser.disconnect();
    } catch (e) {}
  }
  process.exit(headersWritten ? 0 : 1);
}

async function main() {
  const args = parseArgs();
  const url = args.url;

  if (!url) {
    console.error("Usage: on_Snapshot__27_headers.daemon.bg.js --url=<url>");
    process.exit(1);
  }

  originalUrl = url;

  if (!getEnvBool("HEADERS_ENABLED", true)) {
    console.error("Skipping (HEADERS_ENABLED=False)");
    emitArchiveResultRecord("skipped", "HEADERS_ENABLED=False");
    process.exit(0);
  }

  try {
    // Set up listeners BEFORE navigation
    const connection = await setupListener();
    browser = connection.browser;
    page = connection.page;
    console.log("headers listener attached");
    emitProgress("waiting for initial response...");

    const timeout =
      getEnvInt("HEADERS_TIMEOUT", getEnvInt("TIMEOUT", 30)) * 1000;
    await Promise.race([
      headersReady,
      headersReadyFailure,
      new Promise((_, reject) =>
        setTimeout(() => {
          const suffix = lastMainRequestFailure
            ? ` (${lastMainRequestFailure})`
            : "";
          reject(new Error(`Timed out waiting for headers${suffix}`));
        }, timeout * 4)
      ),
    ]);

    // A challenge can replace the document long after the initial response.
    // Let chrome_navigate signal when redirects and challenges have settled.
    let navigationState = null;
    try {
      // A solver can keep Chrome navigating past its ordinary deadline.
      // The completion marker still releases us immediately on every page.
      const timeoutSeconds = getEnvInt("CHROME_TIMEOUT") || getEnvInt("TIMEOUT", 60);
      const solver = findExtensionMetadataByName(connection.extensions || [], "twocaptcha");
      navigationState = await waitForNavigationComplete(CHROME_SESSION_DIR, (timeoutSeconds + (solver ? 90 : 0)) * 1000);
      latestNavigationState = navigationState;
    } catch (error) {
      // Preserve the last HTTP exchange even if navigation failed.
      console.error(error.message);
    }

    writeHeadersFile(navigationState, true);
    if (!headersWritten) {
      throw new Error("No headers captured");
    }

    await emitResult("succeeded", OUTPUT_PATH_STR);
    if (browser) {
      try {
        browser.disconnect();
      } catch (e) {}
    }
    process.exit(0);
  } catch (e) {
    const errorMessage =
      e && e.message
        ? `${e.name || "Error"}: ${e.message}`
        : String(e || "Unknown error");
    console.error(`ERROR: ${errorMessage}`);

    await emitResult("failed", errorMessage);
    process.exit(1);
  }
}

installShutdownHandler(handleShutdown);

main().catch(async (e) => {
  console.error(`Fatal error: ${e.message}`);
  await emitResult("failed", `${e.name}: ${e.message}`);
  process.exit(1);
});
