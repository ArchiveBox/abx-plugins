#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
/**
 * Write Chrome screencast JPEGs for the admin live progress UI.
 *
 * Live frames are snapshot-scoped temporary files. Only explicitly kept frames
 * become durable plugin output when the screencast stops.
 */


const installShutdownHandler = require("../base/daemon_lifecycle.js").captureShutdownSignals();

const { startPageScreencast } = require("../chrome/screencast.js");
const fs = require("fs");
const path = require("path");
const os = require("os");
const { createHash } = require("crypto");

const {
  ensureNodeModuleResolution,
  getEnv,
  getEnvBool,
  getEnvInt,
  loadConfig,
  parseArgs,
  emitArchiveResultRecord,
  emitProcessReady,
  writeFileAtomic,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);

const {
  connectToBrowserEndpoint,
  getTargetIdFromTarget,
  resolvePuppeteerModule,
  waitForChromeSessionState,
} = require("../chrome/chrome_utils.js");

const PLUGIN_DIR = path.basename(__dirname);
const hookConfig = loadConfig();
const IS_CRAWL_SETUP = path
  .basename(process.argv[1] || "")
  .startsWith("on_CrawlSetup__");
const CRAWL_DIR_VALUE = (hookConfig.CRAWL_DIR || "").trim();
const CRAWL_DIR = path.resolve(CRAWL_DIR_VALUE || ".");
const SNAP_DIR = path.resolve((hookConfig.SNAP_DIR || CRAWL_DIR).trim());
const CHROME_SESSION_DIR = path.join(
  IS_CRAWL_SETUP ? CRAWL_DIR : SNAP_DIR,
  "chrome"
);
const CHROME_ISOLATION =
  getEnv("CHROME_ISOLATION", "crawl").toLowerCase() === "snapshot"
    ? "snapshot"
    : "crawl";
const OUTPUT_DIR = path.join(SNAP_DIR, PLUGIN_DIR);
const LIVE_DIR = path.join(
  path.resolve(getEnv("TMP_DIR") || os.tmpdir()),
  PLUGIN_DIR,
  createHash("sha256").update(SNAP_DIR).digest("hex")
);
const LATEST_FRAME = path.join(LIVE_DIR, "latest.jpg");
const LIVE_FRAME_BUFFER = 10;
if (CRAWL_DIR_VALUE) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
  process.chdir(OUTPUT_DIR);
}

let browser = null;
let stopFrames = null;
let shuttingDown = false;
let frameCount = 0;
let nextFrameNumber = 1;
let keepFramesOnExit = 0;

function emitResult(status, output) {
  emitArchiveResultRecord(status, output);
}

function cleanupOldFrames(maxFrames) {
  if (maxFrames <= 0 || frameCount % 5 !== 0) return;
  let frames = [];
  try {
    frames = fs
      .readdirSync(LIVE_DIR)
      .filter((name) => /^frame-\d+\.jpg$/.test(name))
      .sort();
  } catch (error) {
    return;
  }
  for (const name of frames.slice(0, Math.max(0, frames.length - maxFrames))) {
    try {
      fs.unlinkSync(path.join(LIVE_DIR, name));
    } catch (error) {}
  }
}

function cleanupFinalFrames(keepFrames) {
  let frames = [];
  try {
    frames = fs
      .readdirSync(LIVE_DIR)
      .filter((name) => /^frame-\d+\.jpg$/.test(name))
      .sort();
  } catch (error) {
    return 0;
  }
  const retainedFrames = frames.slice(Math.max(0, frames.length - keepFrames));
  for (const name of retainedFrames) {
    writeFileAtomic(path.join(OUTPUT_DIR, name), fs.readFileSync(path.join(LIVE_DIR, name)));
  }
  // A shorter recapture must not advertise retained frames from a prior run.
  if (frameCount > 0) {
    const keep = new Set(retainedFrames);
    for (const name of fs.readdirSync(OUTPUT_DIR)) {
      if (/^frame-\d+\.jpg$/.test(name) && !keep.has(name)) {
        fs.unlinkSync(path.join(OUTPUT_DIR, name));
      }
    }
  }
  for (const name of frames) {
    try {
      fs.unlinkSync(path.join(LIVE_DIR, name));
    } catch (error) {}
  }
  try {
    fs.unlinkSync(LATEST_FRAME);
  } catch (error) {}
  return retainedFrames.length;
}

async function startScreencast() {
  if (!getEnvBool("CHROME_SCREENCAST_ENABLED", true)) {
    emitResult("skipped", "CHROME_SCREENCAST_ENABLED=False");
    process.exit(0);
  }
  if (!CRAWL_DIR_VALUE) {
    emitResult("skipped", "CRAWL_DIR is not set");
    process.exit(0);
  }

  console.error("chrome screencast starting");
  fs.mkdirSync(LIVE_DIR, { recursive: true });
  // An interrupted process may have left live JPEGs for this Snapshot.
  cleanupFinalFrames(0);

  const timeoutMs =
    getEnvInt("CHROME_TIMEOUT", getEnvInt("TIMEOUT", 60)) * 1000;
  const chromeSession = await waitForChromeSessionState(CHROME_SESSION_DIR, {
    timeoutMs,
    requireTargetId: true,
  });
  if (!chromeSession?.cdpUrl) {
    throw new Error("No Chrome session found (chrome plugin must run first)");
  }
  const puppeteer = resolvePuppeteerModule();
  browser = await connectToBrowserEndpoint(puppeteer, chromeSession.cdpUrl, {
    // Keep the real Chrome viewport created by the chrome plugin.
    defaultViewport: null,
    // Page.startScreencast delivers the frames independently of Network.
    networkEnabled: false,
  });
  const targetId = chromeSession.targetId;
  const target = browser.targets().find(
    (candidate) =>
      candidate.type() === "page" &&
      getTargetIdFromTarget(candidate) === targetId
  );
  if (!target) {
    throw new Error(`Chrome page target ${targetId} not found`);
  }
  const page = await target.page();
  if (!page) {
    throw new Error(`Chrome target ${targetId} has no page handle`);
  }

  const quality = Math.max(
    1,
    Math.min(100, getEnvInt("CHROME_SCREENCAST_QUALITY", 65))
  );
  const fps = Math.max(1, Math.min(5, getEnvInt("CHROME_SCREENCAST_FPS", 1)));
  keepFramesOnExit = Math.max(
    0,
    getEnvInt("CHROME_SCREENCAST_KEEP", 0)
  );
  const rawScale = Number.parseFloat(
    getEnv("CHROME_SCREENCAST_SCALE", "0.5")
  );
  const screenshotScale = Number.isFinite(rawScale)
    ? Math.max(0.1, Math.min(1, rawScale))
    : 0.5;
  const writeFrame = (jpeg) => {
    const framePath = path.join(
      LIVE_DIR,
      `frame-${String(nextFrameNumber).padStart(6, "0")}.jpg`
    );
    nextFrameNumber += 1;
    frameCount += 1;
    writeFileAtomic(framePath, jpeg);
    writeFileAtomic(LATEST_FRAME, jpeg);
    cleanupOldFrames(Math.max(LIVE_FRAME_BUFFER, keepFramesOnExit));
  };
  stopFrames = await startPageScreencast(page, writeFrame, {
    quality, fps, scale: screenshotScale, bringToFront: true,
  });

  emitProcessReady("chrome screencast attached");
  console.error(`screencast frames: ${LIVE_DIR}`);
}

async function publishCrawlScreencastReady() {
  if (!getEnvBool("CHROME_SCREENCAST_ENABLED", true)) {
    console.error("Skipping crawl screencast (CHROME_SCREENCAST_ENABLED=False)");
    return;
  }
  if (CHROME_ISOLATION !== "crawl") {
    console.error("Skipping crawl screencast (CHROME_ISOLATION=snapshot)");
    return;
  }
  if (!CRAWL_DIR_VALUE) {
    console.error("Skipping crawl screencast (CRAWL_DIR is not set)");
    return;
  }

  fs.mkdirSync(LIVE_DIR, { recursive: true });
  console.error("chrome screencast starting");
  emitProcessReady("chrome screencast ready");
}

async function stopScreencast(status = "succeeded", output = "") {
  if (shuttingDown) return;
  shuttingDown = true;
  if (stopFrames) await stopFrames();
  stopFrames = null;
  if (browser) {
    try {
      browser.disconnect();
    } catch (error) {}
    browser = null;
  }
  const remainingFrames = cleanupFinalFrames(keepFramesOnExit);
  emitResult(
    status,
    output || `${frameCount} screencast frames (${remainingFrames} kept)`
  );
}

async function handleShutdown(signal) {
  console.error(`\nReceived ${signal}, stopping screencast...`);
  await stopScreencast();
  process.exit(0);
}

async function main() {
  const args = parseArgs();
  if (!args.url) {
    console.error(
      "Usage: on_Snapshot__02_chrome_screencast.daemon.bg.js --url=<url>"
    );
    process.exit(1);
  }
  installShutdownHandler(handleShutdown);

  try {
    if (IS_CRAWL_SETUP) {
      await publishCrawlScreencastReady();
      process.exit(0);
    }
    await startScreencast();
    await new Promise(() => {});
  } catch (error) {
    const message = `${error.name}: ${error.message}`;
    console.error(`ERROR: ${message}`);
    await stopScreencast("failed", message);
    process.exit(1);
  }
}

main().catch(async (error) => {
  const message = `${error.name}: ${error.message}`;
  console.error(`Fatal error: ${message}`);
  await stopScreencast("failed", message);
  process.exit(1);
});
