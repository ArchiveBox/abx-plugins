#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
/**
 * Take a screenshot of a URL using an existing Chrome session.
 *
 * Requires chrome plugin to have already created a Chrome session.
 * Connects to the existing session via CDP and takes a screenshot.
 *
 * Usage: on_Snapshot__51_screenshot.js --url=<url>
 * Output: Writes screenshot/screenshot.png and numbered PNGs for tall pages.
 *
 * Environment variables:
 *     SCREENSHOT_ENABLED: Enable screenshot capture (default: true)
 */

const fs = require("fs");
const path = require("path");
const {
  ensureNodeModuleResolution,
  getEnvBool,
  loadConfig,
  parseArgs,
  emitArchiveResultRecord,
  writeFileAtomic,
} = require("../base/utils.js");
const { hasStaticFileOutput } = require("../staticfile/utils.js");
ensureNodeModuleResolution(module);
const {
  connectToPage,
  waitForVisibleImages,
  withTimeout,
} = require("../chrome/chrome_utils.js");
const hookConfig = loadConfig();

// Flush V8 coverage before exiting (for NODE_V8_COVERAGE support)
function flushCoverageAndExit(exitCode) {
  if (hookConfig.NODE_V8_COVERAGE) {
    try {
      const v8 = require("v8");
      v8.takeCoverage();
    } catch (e) {
      // Ignore errors during coverage flush
    }
  }
  process.exit(exitCode);
}

function tempPathFor(filePath) {
  const dir = path.dirname(filePath);
  const base = path.basename(filePath);
  return path.join(dir, `.${base}.${process.pid}.tmp`);
}

function getScreenshotViewport(current) {
  const resolutionSource = Object.prototype.hasOwnProperty.call(
    process.env,
    "SCREENSHOT_RESOLUTION"
  )
    ? process.env.SCREENSHOT_RESOLUTION
    : hookConfig.SCREENSHOT_RESOLUTION;
  // A second default resolution can silently change responsive layouts
  // after navigation. Only an explicit screenshot size requests a resize.
  if (!resolutionSource) return { ...current, deviceScaleFactor: 0 };
  const match = String(resolutionSource).match(
    /^\s*(\d+)\s*,\s*(\d+)\s*$/
  );
  if (!match) {
    throw new Error(`Invalid SCREENSHOT_RESOLUTION=${resolutionSource}`);
  }

  const width = Number(match[1]);
  const height = Number(match[2]);
  if (width <= 0 || height <= 0) {
    throw new Error(`Invalid SCREENSHOT_RESOLUTION=${resolutionSource}`);
  }
  // CDP's zero preserves the browser's launch scale. Switching to 1x here
  // resizes cross-site frames for the capture and again on disconnect.
  return { width, height, deviceScaleFactor: 0 };
}

async function waitForTextInPageFrames(page, expectedText, frameUrlPart, deadline) {
  if (!expectedText) return;

  while (Date.now() < deadline) {
    for (const frame of page.frames()) {
      if (frameUrlPart && !frame.url().includes(frameUrlPart)) continue;
      try {
        const matched = await frame.evaluate(
          (text) => (document.body?.innerText || document.documentElement?.innerText || "").includes(text),
          expectedText
        );
        if (matched) return;
      } catch (_error) {
        // Frames may navigate or detach while an async replay viewer starts.
      }
    }
    await new Promise((resolve) => setTimeout(resolve, Math.min(250, deadline - Date.now())));
  }

  throw new Error(`Screenshot wait text not found before timeout: ${expectedText}`);
}

// Check if screenshot is enabled BEFORE requiring puppeteer
if (!getEnvBool("SCREENSHOT_ENABLED", true)) {
  console.error("Skipping screenshot (SCREENSHOT_ENABLED=False)");
  emitArchiveResultRecord("skipped", "SCREENSHOT_ENABLED=False");
  flushCoverageAndExit(0);
}

// Extractor metadata
const PLUGIN_DIR = path.basename(__dirname);
const SNAP_DIR = path.resolve((hookConfig.SNAP_DIR || ".").trim());
const OUTPUT_DIR = path.join(SNAP_DIR, PLUGIN_DIR);
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);
const OUTPUT_FILE = "screenshot.png";
const METADATA_FILE = "screenshot.json";
const CHROME_SESSION_DIR = "../chrome";

async function capturePages(page, viewport, maxPages, deadline) {
  const remaining = () => {
    const ms = deadline - Date.now();
    if (ms <= 0) throw new Error("Screenshot capture timed out");
    return ms;
  };
  const pending = new Set();
  const parts = [];
  const measure = () => page.evaluate(() => ({
    x: window.scrollX,
    y: Math.round(window.scrollY),
    height: (document.scrollingElement || document.documentElement).scrollHeight,
  }));
  const capture = async (name, clip) => {
    pending.add(name);
    // Selecting the target activates the headless compositor even when another
    // snapshot has taken focus while we waited for images.
    await page.bringToFront();
    const pixels = await withTimeout(
      // Puppeteer enables captureBeyondViewport for clips, which can make
      // Chrome rasterize a tall document and exhaust several GiB per tab.
      // Each strip is already visible after scrolling, including the last crop.
      () => page.screenshot({ type: "png", fullPage: false, captureBeyondViewport: false, clip }),
      remaining(),
      "Screenshot capture timed out"
    );
    await fs.promises.writeFile(tempPathFor(name), pixels);
    return pixels;
  };

  // Keep the image-readiness error distinct from a compositor timeout.
  // Both phases and all pages share the same capture deadline.
  await waitForVisibleImages(page, remaining(), CHROME_SESSION_DIR);
  const original = await measure();
  let bottom = 0;
  try {
    const viewportPixels = await capture(OUTPUT_FILE);
    if (maxPages > 1 && original.height > viewport.height) {
      // Like the extension, keep the original viewport separate from the
      // top-to-bottom sequence. Reuse its pixels when already at the top.
      while (parts.length < maxPages) {
        const name = `screenshot-${parts.length + 1}.png`;
        let height = viewport.height;
        let metrics = original;
        if (bottom === 0 && original.x === 0 && original.y === 0) {
          pending.add(name);
          // Node's copyFile tries to preserve ownership with fchown, which
          // can kill the hook under systemd's @chown filter.
          await fs.promises.writeFile(tempPathFor(name), viewportPixels);
        } else {
          await page.evaluate(async (top) => {
            window.scrollTo({ top, left: 0, behavior: "instant" });
            // Let scroll handlers and lazy loading run before checking images.
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          }, bottom);
          await waitForVisibleImages(page, remaining(), CHROME_SESSION_DIR);
          metrics = await measure();
          // Chrome clamps the last scroll to the document bottom. Clip in
          // document coordinates so the overlap is never saved twice.
          height = Math.min(metrics.height, metrics.y + viewport.height) - bottom;
          if (height <= 0 || metrics.y > bottom) break;
          await capture(name, { x: 0, y: bottom, width: viewport.width, height });
        }
        parts.push({ path: name, x: 0, y: bottom, width: viewport.width, height });
        bottom += height;
        if (bottom >= metrics.height) break;
      }
    }

    // Publish only after all the captures succeed. A shorter recapture must
    // not leave old numbered PNGs in the next ArchiveResult's file list.
    for (const name of pending) fs.renameSync(tempPathFor(name), name);
    for (const name of fs.readdirSync(".")) {
      if (/^screenshot-[1-9]\d*\.png$/.test(name) && !pending.has(name)) fs.unlinkSync(name);
    }
    return parts.length ? { height: bottom, parts } : { height: viewport.height };
  } catch (error) {
    for (const name of pending) fs.rmSync(tempPathFor(name), { force: true });
    throw error;
  } finally {
    if (maxPages > 1 && original.height > viewport.height && !page.isClosed()) {
      // Later plugins share this tab and should see the original position.
      await page.evaluate(({ x, y }) => window.scrollTo({ left: x, top: y, behavior: "instant" }), original);
    }
  }
}

async function takeScreenshot(url) {
  const pageLimit = process.env.SCREENSHOT_MAX_PAGES ?? hookConfig.SCREENSHOT_MAX_PAGES;
  const maxPages = Number(pageLimit);
  if (!Number.isSafeInteger(maxPages) || maxPages < 1) {
    throw new Error(`Invalid SCREENSHOT_MAX_PAGES=${pageLimit}`);
  }

  // Wait for chrome_navigate to complete (writes navigation.json)
  // Keep runtime default aligned with config.json (default: 60s).
  const timeoutSource = Object.prototype.hasOwnProperty.call(
    process.env,
    "SCREENSHOT_TIMEOUT"
  )
    ? process.env.SCREENSHOT_TIMEOUT
    : hookConfig.SCREENSHOT_TIMEOUT;
  const timeoutSeconds = Number(timeoutSource ?? 60);
  if (!Number.isFinite(timeoutSeconds) || timeoutSeconds <= 0) {
    throw new Error(`Invalid SCREENSHOT_TIMEOUT=${timeoutSource}`);
  }
  // Startup, navigation, waiting for text and every strip share the hook budget.
  const timeoutMs = Math.max(0, timeoutSeconds * 1000 - performance.now());
  const deadline = Date.now() + timeoutMs;

  const { browser, page } = await connectToPage({
    // Rendering and image readiness use the DOM. The recorder already
    // collects the resources requested by viewport changes.
    networkEnabled: false,
    chromeSessionDir: CHROME_SESSION_DIR,
    timeoutMs,
    waitForNavigationComplete: true,
  });
  console.error("Screenshot capture started");
  const captureStartedAt = Date.now();

  let captureSession;
  let captureError;
  try {
    const current = await page.evaluate(() => ({ width: innerWidth, height: innerHeight }));
    const viewport = getScreenshotViewport(current);
    // The capturing CDP session must know the tab's dimensions even when
    // another session already set them. Otherwise headed Chrome captures
    // the outer window's layout and a clip just crops its right edge.
    console.error(`[screenshot] setting viewport (${Date.now() - captureStartedAt}ms)`);
    await page.setViewport(viewport);
    // Keep image decoding active even while another snapshot selects its tab.
    // Detaching below restores this target's prior state.
    captureSession = await page.target().createCDPSession();
    await captureSession.send("Emulation.setFocusEmulationEnabled", {enabled: true});
    const waitForText = Object.prototype.hasOwnProperty.call(
      process.env,
      "SCREENSHOT_WAIT_FOR_TEXT"
    )
      ? process.env.SCREENSHOT_WAIT_FOR_TEXT
      : hookConfig.SCREENSHOT_WAIT_FOR_TEXT;
    const waitForFrameUrl = Object.prototype.hasOwnProperty.call(
      process.env,
      "SCREENSHOT_WAIT_FOR_FRAME_URL"
    )
      ? process.env.SCREENSHOT_WAIT_FOR_FRAME_URL
      : hookConfig.SCREENSHOT_WAIT_FOR_FRAME_URL;
    await waitForTextInPageFrames(
      page,
      String(waitForText || ""),
      String(waitForFrameUrl || ""),
      deadline
    );
    await captureSession.send("Emulation.setScrollbarsHidden", { hidden: true });
    const dimensions = await capturePages(page, viewport, maxPages, deadline);
    const navigationPath = path.resolve(CHROME_SESSION_DIR, "navigation.json");
    const navigation = fs.existsSync(navigationPath)
      ? JSON.parse(fs.readFileSync(navigationPath, "utf8"))
      : {};
    writeFileAtomic(
      path.join(OUTPUT_DIR, METADATA_FILE),
      JSON.stringify(
        {
          requestedUrl: url,
          finalUrl: page.url(),
          status: navigation.status ?? null,
          width: viewport.width,
          ...dimensions,
        },
        null,
        2
      )
    );

    return OUTPUT_FILE;
  } catch (error) {
    captureError = error;
    throw error;
  } finally {
    // Disconnect from browser (don't close it - we're connected to a shared session)
    // The chrome_launch hook manages the browser lifecycle
    try {
      if (captureSession) await captureSession.detach();
    } catch (error) {
      // Target loss can also detach this session. Preserve the capture failure,
      // but still fail a successful capture when restoring its state fails.
      // oxlint-disable-next-line no-unsafe-finally -- Only propagate cleanup failures after a successful capture.
      if (!captureError) throw error;
      console.error(`Screenshot cleanup failed: ${error.stack || error.message}`);
    } finally {
      await browser.disconnect();
    }
  }
}

async function main() {
  const args = parseArgs();
  const url = args.url;

  if (!url) {
    console.error("Usage: on_Snapshot__51_screenshot.js --url=<url>");
    emitArchiveResultRecord("failed", "missing required args");
    flushCoverageAndExit(1);
  }

  // Check if staticfile extractor already handled this (permanent skip)
  if (hasStaticFileOutput()) {
    console.error(
      `Skipping screenshot - staticfile extractor already downloaded this`
    );
    emitArchiveResultRecord("noresults", "staticfile already handled");
    flushCoverageAndExit(0);
  }

  // Take screenshot (throws on error)
  const outputPath = await takeScreenshot(url);

  // Success - emit ArchiveResult
  const size = fs.statSync(path.join(OUTPUT_DIR, outputPath)).size;
  console.error(`Screenshot saved (${size} bytes)`);
  emitArchiveResultRecord("succeeded", `${PLUGIN_DIR}/${outputPath}`);
  flushCoverageAndExit(0);
}

main().catch((e) => {
  console.error(`ERROR: ${e.message}`);
  // Frame evaluation errors otherwise lose the originating page/helper location.
  if (e.stack) console.error(e.stack);
  emitArchiveResultRecord("failed", e.message || "unknown error");
  flushCoverageAndExit(1);
});
