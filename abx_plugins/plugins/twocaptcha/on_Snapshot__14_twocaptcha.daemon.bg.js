#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
/**
 * Report CAPTCHA solve counts observed during the current snapshot.
 *
 * Runs as a background script before navigation and watches the live page for
 * solved CAPTCHA response tokens until snapshot shutdown.
 */


const installShutdownHandler = require("../base/daemon_lifecycle.js").captureShutdownSignals();

const fs = require("fs");
const path = require("path");

const {
  ensureNodeModuleResolution,
  getEnvBool,
  getEnvInt,
  loadConfig,
  parseArgs,
  emitArchiveResultRecord,
  emitProcessReady,
} = require("../base/utils.js");

const PLUGIN_DIR = path.basename(__dirname);
const hookConfig = loadConfig();
const SNAP_DIR = path.resolve((hookConfig.SNAP_DIR || ".").trim());
const OUTPUT_DIR = path.join(SNAP_DIR, PLUGIN_DIR);
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);

const CHROME_SESSION_DIR = path.join(SNAP_DIR, "chrome");

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function formatCaptchaCount(count) {
  return `${count} captcha${count === 1 ? "" : "s"} solved`;
}

let lastProgressLine = "";

function emitProgress(line) {
  if (line && line !== lastProgressLine) {
    lastProgressLine = line;
    console.error(line);
  }
}

async function getCaptchaState(page) {
  return page.evaluate(() => {
    const solved = new Set();
    let detected = false;
    const selectors = [
      'textarea[name="g-recaptcha-response"]',
      "textarea#g-recaptcha-response",
      'input[name="g-recaptcha-response"]',
      'textarea[name="h-captcha-response"]',
      'input[name="h-captcha-response"]',
      'textarea[name="cf-turnstile-response"]',
      'input[name="cf-turnstile-response"]',
    ];
    const widgetSelectors = [
      ".g-recaptcha",
      ".grecaptcha-badge",
      ".h-captcha",
      ".cf-turnstile",
      'iframe[src*="recaptcha"]',
      'iframe[src*="hcaptcha"]',
      'iframe[src*="turnstile"]',
    ];

    detected = Boolean(document.querySelector(widgetSelectors.join(",")));
    for (const el of document.querySelectorAll(selectors.join(","))) {
      detected = true;
      const value = typeof el.value === "string" ? el.value.trim() : "";
      if (value.length > 20) solved.add(value.slice(0, 128));
    }

    // The page controls this markup. Never copy free-form messages, URLs,
    // tokens or arbitrary data-state values into persistent capture logs.
    const solvers = [...document.querySelectorAll(".captcha-solver[data-state]")];
    const states = new Set();
    const errors = new Set();
    for (const solver of solvers) {
      const state = solver.dataset.state;
      states.add(["ready", "solving", "solved", "error"].includes(state) ? state : "other");
      if (state === "error") {
        const message = solver.querySelector(".captcha-solver-info")?.textContent || "";
        const code = message.match(/\b(?:ERROR_(?:ZERO_BALANCE|CAPTCHA_UNSOLVABLE|WRONG_GOOGLEKEY|SITEKEY|NO_SLOT_AVAILABLE|RECAPTCHA_TIMEOUT|TASK_TIMEOUT|CAPTCHA_TIMEOUT|BAD_DUPLICATES|KEY_DOES_NOT_EXIST|WRONG_USER_KEY)|EXPIRED|TIMEOUT|TIMED_OUT|[Ss]olv(?:e|ing) timed out|[Tt]imed out)\b/);
        errors.add(code?.[0] || "unknown error");
      }
    }

    try {
      if (
        typeof grecaptcha !== "undefined" &&
        typeof grecaptcha.getResponse === "function"
      ) {
        detected = true;
        const response = grecaptcha.getResponse();
        if (typeof response === "string" && response.trim().length > 20) {
          solved.add(response.trim().slice(0, 128));
        }
      }
    } catch (error) {}

    return {
      detected,
      solved: solved.size,
      extension: [...states].sort().join(",") || "unobserved",
      error: [...errors].join("; "),
    };
  });
}

async function main() {
  const args = parseArgs();
  if (!args.url) {
    console.error("Usage: on_Snapshot__14_twocaptcha.daemon.bg.js --url=<url>");
    process.exit(1);
  }

  if (!getEnvBool("TWOCAPTCHA_ENABLED", true)) {
    emitArchiveResultRecord("skipped", "TWOCAPTCHA_ENABLED=False");
    process.exit(0);
  }

  const apiKey = (hookConfig.TWOCAPTCHA_API_KEY || "").trim();
  if (!apiKey || apiKey === "YOUR_API_KEY_HERE") {
    emitArchiveResultRecord("skipped", "TWOCAPTCHA_API_KEY=None");
    process.exit(0);
  }

  const timeoutMs =
    getEnvInt(
      "TWOCAPTCHA_TIMEOUT",
      getEnvInt("CHROME_TIMEOUT", getEnvInt("TIMEOUT", 60))
    ) * 1000;
  const pollIntervalMs = 2000;

  let browser = null;
  let running = true;
  const started = Date.now();
  let reads = 0;
  let readErrors = 0;
  let interrupted = false;
  let detected = false;
  let extension = "unobserved";
  let solvedCaptchas = 0;

  const log = (event) => console.error(
    `[2Captcha] ${event} elapsed_ms=${Date.now() - started} detected=${detected} solved=${solvedCaptchas} extension=${extension} reads=${reads} read_errors=${readErrors}`
  );

  // Shutdown is the normal end of a background hook. The challenge may
  // already have disappeared with the previous document. Use the whole
  // observation history, and emit one result even on concurrent shutdown.
  const finish = async (reason, failure = "") => {
    if (!running) return;
    running = false;
    // The tab can show a verification page without exposing a widget in
    // its document. Read Chrome's snapshot-local verdict at shutdown, when
    // it is final. Don't wait for a missing marker or infer a challenge
    // from an HTTP error alone. A token cannot overrule a blocked page.
    if (browser) {
      const { waitForNavigationComplete } = require("../chrome/chrome_utils.js");
      const nav = await waitForNavigationComplete(CHROME_SESSION_DIR, 0).catch(() => null);
      const http = Number.isInteger(nav?.status) ? nav.status : null;
      const challenge = ["unsolved", "cleared"].includes(nav?.challenge)
        ? nav.challenge : nav ? "none" : "unavailable";
      log(`navigation http=${http ?? "unknown"} challenge=${challenge}`);
      if (!failure && challenge === "unsolved") {
        failure = "Chrome reported an unsolved challenge" + (http ? ` (HTTP ${http})` : "");
      }
    }
    if (!failure && detected && !solvedCaptchas) {
      failure = "1 captcha detected, 0 captchas solved";
    } else if (!failure && (!reads || interrupted)) {
      failure = "2Captcha observer could not read the page";
    }
    const status = failure ? "failed" : solvedCaptchas ? "succeeded" : "noresults";
    const summary = failure || formatCaptchaCount(solvedCaptchas);
    log(`stop=${reason} status=${status}`);
    if (failure) console.error(failure);
    emitArchiveResultRecord(status, summary);
    if (browser) {
      try {
        browser.disconnect();
      } catch (error) {}
    }
    setImmediate(() => process.exit(failure ? 1 : 0));
  };

  installShutdownHandler((signal) => void finish(signal));
  if (!running) return;

  try {
    ensureNodeModuleResolution(module);
    const { connectToPage } = require("../chrome/chrome_utils.js");

    if (hookConfig.CHROME_ISOLATION === "snapshot") {
      const { configure2Captcha } = require("./twocaptcha_internal.js");
      const result = await configure2Captcha(CHROME_SESSION_DIR);
      if (!result.verified) {
        await finish("configuration", result.error || "2Captcha extension unavailable");
        return;
      }
    }
    const connection = await connectToPage({
      networkEnabled: false,
      chromeSessionDir: CHROME_SESSION_DIR,
      timeoutMs,
      requireTargetId: true,
    });
    browser = connection.browser;
    const page = connection.page;
    log("attached");
    emitProcessReady("twocaptcha observer attached");
    lastProgressLine = "0 captchas detected";

    // Observe during navigation. A cleared challenge replaces its document
    // before Chrome writes navigation.json, taking the widget with it.
    while (running) {
      let state = null;
      try {
        state = await getCaptchaState(page);
      } catch (error) {
        if (!running) break;
        // Chrome can replace the execution context during navigation.
        // Record the interruption once, then report recovery or shutdown.
        readErrors++;
        if (page.isClosed() || !browser.connected) {
          await finish("disconnected", "2Captcha observer lost the page");
          return;
        }
        if (!interrupted) log("page read interrupted");
        interrupted = true;
      }
      if (state && running) {
        reads++;
        if (interrupted) log("page read resumed");
        interrupted = false;
        const changed = (!detected && state.detected) ||
          state.solved > solvedCaptchas || state.extension !== extension;
        detected ||= state.detected;
        solvedCaptchas = Math.max(solvedCaptchas, state.solved);
        extension = state.extension;
        if (changed) log("observation");
        if (state.error) {
          // Keep the marker consumed by the plugin's CAPTURE_COMPLETED
          // rules exclusive to errors actually reported by the extension.
          await finish("extension", `2Captcha extension failed: ${state.error}`);
          return;
        }
        if (solvedCaptchas > 0) {
          emitProgress(formatCaptchaCount(solvedCaptchas));
        } else if (state.detected) {
          emitProgress("1 captcha detected");
        }
      }
      await sleep(pollIntervalMs);
    }
  } catch {
    await finish("observer", browser ? "2Captcha observer failed" : "2Captcha observer could not attach");
  }
}

main().catch(() => {
  console.error("Fatal error: 2Captcha observer startup failed");
  process.exit(1);
});
