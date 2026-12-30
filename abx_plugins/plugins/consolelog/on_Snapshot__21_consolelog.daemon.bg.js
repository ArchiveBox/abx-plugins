#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
/**
 * Capture console output from a page.
 *
 * This hook sets up CDP listeners BEFORE chrome_navigate loads the page,
 * then waits for navigation to complete. The listeners stay active through
 * navigation and capture all console output.
 *
 * Usage: on_Snapshot__21_consolelog.daemon.bg.js --url=<url>
 * Output: Writes console.jsonl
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
  emitProcessReady,
  writeFileAtomic,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);

// Import chrome-specific utilities from chrome_utils.js
const {
  connectToPage,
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
const OUTPUT_FILE = "console.jsonl";
const CHROME_SESSION_DIR = "../chrome";

let browser = null;
let page = null;
let errorCount = 0;
let warningCount = 0;
let outputStarted = false;
let writeFailure = null;
let shuttingDown = false;
const pendingConsoleWrites = new Set();
let lastProgressLine = "";
let lastProgressAt = 0;
let pendingProgressTimer = null;
const PROGRESS_DEBOUNCE_MS = 3000;

function emitProgress(force = false) {
  const line = `${errorCount} console error${
    errorCount === 1 ? "" : "s"
  } | ${warningCount} warning${warningCount === 1 ? "" : "s"}`;
  if (line === lastProgressLine && (!force || !pendingProgressTimer)) {
    return;
  }
  const now = Date.now();
  const emitLine = () => {
    pendingProgressTimer = null;
    lastProgressAt = Date.now();
    lastProgressLine = line;
    console.error(line);
  };
  if (
    force ||
    lastProgressAt === 0 ||
    now - lastProgressAt >= PROGRESS_DEBOUNCE_MS
  ) {
    if (pendingProgressTimer) {
      clearTimeout(pendingProgressTimer);
      pendingProgressTimer = null;
    }
    emitLine();
    return;
  }
  if (!pendingProgressTimer) {
    pendingProgressTimer = setTimeout(
      emitLine,
      PROGRESS_DEBOUNCE_MS - (now - lastProgressAt)
    );
  }
}

async function serializeArgs(args) {
  const serialized = [];
  for (const arg of args) {
    try {
      const json = await arg.jsonValue();
      serialized.push(json);
    } catch (e) {
      try {
        serialized.push(String(arg));
      } catch (e2) {
        serialized.push("[Unserializable]");
      }
    }
  }
  return serialized;
}

async function setupListeners() {
  const outputPath = path.join(OUTPUT_DIR, OUTPUT_FILE);
  const timeout = getEnvInt("CONSOLELOG_TIMEOUT", 30) * 1000;

  function saveEntry(entry) {
    // Preserve the previous capture until this session produces a record.
    const line = JSON.stringify(entry) + "\n";
    if (outputStarted) fs.appendFileSync(outputPath, line);
    else writeFileAtomic(outputPath, line);
    outputStarted = true;
  }

  // Connect to Chrome page using shared utility
  const { browser, page } = await connectToPage({
    captureResponseBodies: false,
    chromeSessionDir: CHROME_SESSION_DIR,
    timeoutMs: timeout,
    puppeteer,
  });

  // Set up listeners that write directly to file
  page.on("console", (msg) => {
    const write = (async () => {
      try {
        const msgType = msg.type();
        const logEntry = {
          timestamp: new Date().toISOString(),
          type: msgType,
          text: msg.text(),
          args: await serializeArgs(msg.args()),
          location: msg.location(),
        };
        saveEntry(logEntry);
        if (msgType === "warning" || msgType === "warn") {
          warningCount += 1;
          emitProgress();
        } else if (msgType === "error" || msgType === "assert") {
          errorCount += 1;
          emitProgress();
        }
      } catch (e) {
        writeFailure ||= e;
      }
    })();
    pendingConsoleWrites.add(write);
    void write.finally(() => pendingConsoleWrites.delete(write));
  });

  page.on("pageerror", (error) => {
    try {
      const logEntry = {
        timestamp: new Date().toISOString(),
        type: "error",
        text: error.message,
        stack: error.stack || "",
      };
      saveEntry(logEntry);
      errorCount += 1;
      emitProgress();
    } catch (e) {
      writeFailure ||= e;
    }
  });

  page.on("requestfailed", (request) => {
    try {
      const failure = request.failure();
      const logEntry = {
        timestamp: new Date().toISOString(),
        type: "request_failed",
        text: `Request failed: ${request.url()}`,
        error: failure ? failure.errorText : "Unknown error",
        url: request.url(),
      };
      saveEntry(logEntry);
      errorCount += 1;
      emitProgress();
    } catch (e) {
      writeFailure ||= e;
    }
  });

  // Create the output file only after listeners are attached so callers can
  // treat its existence as a real readiness signal before navigation.
  fs.closeSync(fs.openSync(outputPath, "a"));

  return { browser, page };
}

function emitResult(
  status = "succeeded",
  outputStr = `${errorCount} errors | ${warningCount} warnings`
) {
  if (shuttingDown) return Promise.resolve();
  shuttingDown = true;
  emitProgress(true);
  emitArchiveResultRecord(status, outputStr);
  return Promise.resolve();
}

async function handleShutdown(signal) {
  console.error(`\nReceived ${signal}, emitting final results...`);
  if (page) {
    try {
      // A navigation hook can finish before this CDP client receives its last
      // console event. A round trip on the same page session drains those
      // events before we close the connection and collect pending writes.
      await page.evaluate(() => undefined);
    } catch (e) {
      // The tab may already be closed during crawl shutdown.
    }
  }
  await Promise.allSettled(pendingConsoleWrites);
  if (browser) {
    try {
      browser.disconnect();
    } catch (e) {}
  }
  if (writeFailure) await emitResult("failed", writeFailure.message);
  else {
    if (!outputStarted) writeFileAtomic(path.join(OUTPUT_DIR, OUTPUT_FILE), "");
    await emitResult("succeeded");
  }
  process.exit(writeFailure ? 1 : 0);
}

async function main() {
  const args = parseArgs();
  const url = args.url;

  if (!url) {
    console.error("Usage: on_Snapshot__21_consolelog.daemon.bg.js --url=<url>");
    process.exit(1);
  }

  if (!getEnvBool("CONSOLELOG_ENABLED", true)) {
    console.error("Skipping (CONSOLELOG_ENABLED=False)");
    emitArchiveResultRecord("skipped", "CONSOLELOG_ENABLED=False");
    process.exit(0);
  }

  try {
    // Set up listeners BEFORE navigation
    const connection = await setupListeners();
    browser = connection.browser;
    page = connection.page;
    emitProcessReady("consolelog listener attached");
    emitProgress();

    // Register signal handlers for graceful shutdown
    installShutdownHandler(handleShutdown);

    // Wait for chrome_navigate to complete (non-fatal)
    try {
      const timeout = getEnvInt("CONSOLELOG_TIMEOUT", 30) * 1000;
      await waitForNavigationComplete(CHROME_SESSION_DIR, timeout * 4, 500);
    } catch (e) {
      console.error(`WARN: ${e.message}`);
    }

    // console.error('Consolelog active, waiting for cleanup signal...');
    await new Promise(() => {}); // Keep alive until SIGTERM
    return;
  } catch (e) {
    const error = `${e.name}: ${e.message}`;
    console.error(`ERROR: ${error}`);

    await emitResult("failed", error);
    process.exit(1);
  }
}

main().catch(async (e) => {
  console.error(`Fatal error: ${e.message}`);
  await emitResult("failed", `${e.name}: ${e.message}`);
  process.exit(1);
});
