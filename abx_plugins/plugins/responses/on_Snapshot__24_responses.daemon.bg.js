#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
/**
 * Archive all network responses during page load.
 *
 * This hook sets up CDP listeners BEFORE chrome_navigate loads the page,
 * then waits for navigation to complete. The listeners capture all network
 * responses during the navigation.
 *
 * Usage: on_Snapshot__24_responses.daemon.bg.js --url=<url>
 * Output: Creates responses/ directory with index.jsonl
 */

const installShutdownHandler = require("../base/daemon_lifecycle.js").captureShutdownSignals();

const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { Transform } = require("node:stream");
const { pipeline } = require("node:stream/promises");
const {
  buildUniqueFilename,
  getExtensionFromMimeType,
  getExtensionFromUrl,
  getResponseAliasPath,
} = require("./filename_utils.js");

// Import generic helpers from base/utils.js
const {
  ensureNodeModuleResolution,
  getEnv,
  getEnvBool,
  getEnvInt,
  loadConfig,
  parseArgs,
  emitArchiveResultRecord,
  writeFileAtomic,
  emitProcessReady,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);

// Import chrome-specific utilities from chrome_utils.js
const {
  connectToPage,
  captureOriginalResponseBodies,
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
const CHROME_SESSION_DIR = "../chrome";

let browser = null;
let page = null;
let originalResponses = null;
let responseCount = 0;
let captureFailureCount = 0;
let firstCaptureError = "";
let shuttingDown = false;
let mainOutputPath = "";
let preferredOutputPath = "";
let preferredOutputSize = -1;
let lastProgressLine = "";
let lastProgressAt = 0;
let pendingProgressTimer = null;
let pendingResponseWork = Promise.resolve();
const recording = new WeakSet();
const onRequest = (request) => recording.add(request);
let responseListener = null;
const PROGRESS_DEBOUNCE_MS = 3000;

function emitProgress(line) {
  if (!line) {
    return;
  }
  if (line === lastProgressLine) {
    return;
  }
  const now = Date.now();
  const emitLine = () => {
    pendingProgressTimer = null;
    lastProgressAt = Date.now();
    lastProgressLine = line;
    console.error(line);
  };
  if (lastProgressAt === 0 || now - lastProgressAt >= PROGRESS_DEBOUNCE_MS) {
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

function emitResponseProgress(force = false) {
  const line = `${responseCount} response${
    responseCount === 1 ? "" : "s"
  } captured`;
  if (force) {
    if (line === lastProgressLine && !pendingProgressTimer) {
      return;
    }
    if (pendingProgressTimer) {
      clearTimeout(pendingProgressTimer);
      pendingProgressTimer = null;
    }
    lastProgressAt = Date.now();
    lastProgressLine = line;
    console.error(line);
    return;
  }
  emitProgress(line);
}

// Keep only paths and index records in flight. Body reads and writes remain
// serial so slow archive storage cannot pile up whole response buffers.
const pendingWrites = [];

async function publishResponse(indexPath, entry, target, paths) {
  // A parent URL can become a directory when a child arrives, and repeated
  // requests replace aliases. Preserve arrival order for these operations,
  // while unrelated paths can create their B2 directories concurrently.
  const previous = pendingWrites.at(-1)?.done;
  const dependencies = pendingWrites.filter(write => write.paths.some(a =>
    paths.some(b => a === b || a.startsWith(b + path.sep) || b.startsWith(a + path.sep))
  ));
  const aliases = Promise.all(dependencies.map(write => write.aliases)).then(() =>
    Promise.allSettled(paths.map(link => createSymlink(target, link)))
  );
  // Index readers expect an ordered stream of already published responses.
  // A failed write must be reported without poisoning the rest of the queue.
  const done = Promise.all([previous, aliases]).then(async ([, results]) => {
    for (const alias of results) {
      if (alias.status === "rejected") {
        captureFailureCount += 1;
        const message = `${alias.reason.name}: ${alias.reason.message}`;
        if (!firstCaptureError) firstCaptureError = message;
        console.error(`ERROR: Cannot save response alias: ${message}`);
      }
    }
    // Downstream hooks read this index during capture. Publish the first
    // complete record atomically, then stream subsequent records in order.
    const line = JSON.stringify(entry) + "\n";
    if (responseCount) await fs.promises.appendFile(indexPath, line);
    else writeFileAtomic(indexPath, line);
    responseCount += 1;
    emitResponseProgress();
  }).catch(error => {
    captureFailureCount += 1;
    const message = `${error.name}: ${error.message}`;
    if (!firstCaptureError) firstCaptureError = message;
    console.error(`ERROR: Cannot save response: ${message}`);
  });
  pendingWrites.push({paths, aliases, done});
  // On FUSE a single deep alias can require several remote directory
  // listings. Let independent paths progress past it while the ordered
  // index waits. Only metadata queues here, never response bodies.
  if (pendingWrites.length >= (fuse ? 64 : 8)) await pendingWrites.shift().done;
}

// FUSE_SUPER_MAGIC on Linux. On an S3 mount an unlisted directory
// makes every new filename pay a remote existence check. A single readdir
// populates the VFS cache. A resumed capture may already have thousands of
// files, so consume just the first entry and leave the listing in the mount cache.
const fuse = process.platform === "linux" && fs.statfsSync(OUTPUT_DIR).type === 0x65735546;
async function cacheDirectory(dir) {
  if (!fuse) return;
  const handle = await fs.promises.opendir(dir, { bufferSize: 1 });
  try {
    await handle.read();
  } finally {
    await handle.close();
  }
}

const symlinkDirectories = new Map();

async function ensureAliasDirectory(dir) {
  // Siblings can need the same parent at once. In particular only one
  // caller may promote a pre-existing alias to an index in a directory.
  if (!symlinkDirectories.has(dir)) {
    symlinkDirectories.set(dir, makeAliasDirectory(dir).catch(error => {
      symlinkDirectories.delete(dir);
      throw error;
    }));
  }
  return symlinkDirectories.get(dir);
}

async function makeAliasDirectory(dir) {
  // Create each parent once, top down. Concurrent recursive mkdir calls
  // otherwise race on shared ancestors, particularly on object mounts.
  const parent = path.dirname(dir);
  if (dir === OUTPUT_DIR || parent === dir) return;
  await ensureAliasDirectory(parent);
  try {
    await fs.promises.mkdir(dir);
  } catch (blocked) {
    if (blocked.code !== "EEXIST") throw blocked;
    const stat = await fs.promises.lstat(dir);
    if (stat.isDirectory()) return cacheDirectory(dir);
    if (!stat.isSymbolicLink()) throw blocked;
    const saved = path.resolve(parent, await fs.promises.readlink(dir));
    // Only promote our response aliases; never move unrelated saved files.
    if (path.dirname(saved) !== path.join(OUTPUT_DIR, "all")) throw blocked;
    const indexPath = path.join(dir, "index" + path.extname(saved));
    await fs.promises.unlink(dir);
    await fs.promises.mkdir(dir);
    await fs.promises.symlink(path.relative(dir, saved), indexPath);
  }
  await cacheDirectory(dir);
}

async function createSymlink(target, linkPath, isIndex = false) {
  const dir = path.dirname(linkPath);
  await ensureAliasDirectory(dir);
  const relativePath = path.relative(dir, target);
  try {
    await fs.promises.symlink(relativePath, linkPath);
  } catch (error) {
    if (error.code !== "EEXIST") throw error;
    if ((await fs.promises.lstat(linkPath)).isDirectory()) {
      const indexName = "index" + path.extname(target);
      if (isIndex) throw error;
      return createSymlink(target, path.join(linkPath, indexName), true);
    }
    // Keep the parent nonempty: object-store mounts can forget a directory
    // between unlink and symlink. Rename also replaces dangling links safely.
    const temporaryPath = path.join(dir, `.response-${crypto.randomUUID()}`);
    await fs.promises.symlink(relativePath, temporaryPath);
    try {
      await fs.promises.rename(temporaryPath, linkPath);
    } catch (replacementError) {
      await fs.promises.unlink(temporaryPath);
      throw replacementError;
    }
  }
  return linkPath;
}

async function writeSpooledResponse(filename, outputPath) {
  const sha256 = crypto.createHash("sha256");
  const hashBody = new Transform({
    transform(chunk, _encoding, done) {
      sha256.update(chunk);
      done(null, chunk);
    },
  });
  // Do not use copyFile: preserving scratch timestamps can rewrite the full
  // object on a remote mount. Hash the bytes in the one archive write pass.
  const file = await fs.promises.open(outputPath, "wx");
  try {
    await pipeline(
      fs.createReadStream(filename),
      hashBody,
      file.createWriteStream(),
    );
  } catch (error) {
    await fs.promises.rm(outputPath, { force: true }).catch(() => {});
    throw error;
  }
  return sha256.digest("hex");
}

async function setupListener() {
  const timeout = getEnvInt("RESPONSES_TIMEOUT", 30) * 1000;
  const typesStr = getEnv("RESPONSES_TYPES");
  const typesToSave = typesStr.split(",").map((t) => t.trim().toLowerCase());

  // Create subdirectories
  const allDir = path.join(OUTPUT_DIR, "all");
  if (!fs.existsSync(allDir)) {
    fs.mkdirSync(allDir, { recursive: true });
  }

  await Promise.all([cacheDirectory(OUTPUT_DIR), cacheDirectory(allDir)]);

  // Connect to Chrome page using shared utility
  const { browser, page } = await connectToPage({
    chromeSessionDir: CHROME_SESSION_DIR,
    timeoutMs: timeout,
    puppeteer,
  });

  const indexPath = path.join(OUTPUT_DIR, "index.jsonl");
  originalResponses = await captureOriginalResponseBodies(page, { resourceTypes: typesToSave });
  fs.closeSync(fs.openSync(indexPath, "a"));

  // One capture can request every srcset width for the same animated GIF.
  // Keep the URL records and both aliases, but store identical raster bytes
  // once. Documents, scripts and stylesheets need their own URL for replay.
  const images = new Map();
  async function captureResponse(response) {
    try {
      const request = response.request();
      const url = response.url();
      const resourceType = request.resourceType().toLowerCase();
      const method = request.method();
      const status = response.status();

      // Skip redirects and errors
      if (status >= 300 && status < 400) return;
      if (status >= 400 && status < 600) return;

      // Check if we should save this resource type
      if (typesToSave.length && !typesToSave.includes(resourceType)) {
        return;
      }

      const body = await originalResponses.read(response, { fileBacked: true });
      if (body === null) return;
      const spool = body && !Buffer.isBuffer(body) ? body : null;
      let bodyBuffer = spool ? undefined : body;
      if (!spool) {
        try {
          bodyBuffer ??= await response.buffer();
        } catch (e) {
          return;
        }
      }
      const bodySize = spool?.size ?? bodyBuffer?.length;
      if (!bodySize) return;

      const isMainNavigationResponse =
        request.isNavigationRequest?.() === true &&
        request.frame?.() === page.mainFrame();

      // Determine file extension
      const headers = response.headers();
      const mimeType = headers["content-type"] || "";
      const mimeBase = mimeType.split(";")[0].trim().toLowerCase();
      let extension =
        getExtensionFromMimeType(mimeType) || getExtensionFromUrl(url);

      // Create timestamp-based unique filename
      const timestamp = new Date()
        .toISOString()
        .replace(/[-:]/g, "")
        .replace(/\..+/, "");
      const uniqueFilename = buildUniqueFilename({
        timestamp,
        method,
        url,
        extension,
      });
      const image = method === "GET" && status === 200 &&
        ["image", "fetch", "xhr"].includes(resourceType) &&
        /^image\/(?:gif|png|jpeg|webp|avif|jxl)$/.test(mimeBase);
      const key = image && `${mimeBase}:${extension}:${bodySize}`;
      const previous = images.get(key);
      // A first size still hashes during the write. Only a possible match
      // warrants reading scratch before opening a new file in the archive.
      let sha256;
      if (!spool) {
        sha256 = crypto.createHash("sha256").update(bodyBuffer).digest("hex");
      } else if (previous) {
        const digest = crypto.createHash("sha256");
        for await (const chunk of fs.createReadStream(spool.filename)) digest.update(chunk);
        sha256 = digest.digest("hex");
      }

      let uniquePath = previous?.get(sha256);
      if (!uniquePath) {
        uniquePath = path.join(allDir, uniqueFilename);
        if (spool) {
          sha256 = await writeSpooledResponse(spool.filename, uniquePath);
        } else {
          await fs.promises.writeFile(uniquePath, bodyBuffer);
        }
        if (image) {
          if (!previous) images.set(key, new Map());
          images.get(key).set(sha256, uniquePath);
        }
      }

      const relativeOutputPath = path.posix.join(
        PLUGIN_DIR,
        path.relative(OUTPUT_DIR, uniquePath).split(path.sep).join("/")
      );
      const isHtmlResponse =
        mimeBase === "text/html" ||
        mimeBase === "application/xhtml+xml" ||
        ["html", "htm", "xhtml"].includes((extension || "").toLowerCase());
      if (isHtmlResponse) {
        if (
          bodySize > preferredOutputSize ||
          (bodySize === preferredOutputSize &&
            (!preferredOutputPath || relativeOutputPath < preferredOutputPath))
        ) {
          preferredOutputPath = relativeOutputPath;
          preferredOutputSize = bodySize;
        }
      }

      const aliasPaths = [];
      try {
        const alias = getResponseAliasPath(url, extension);
        if (alias) {
          aliasPaths.push(
            path.join(OUTPUT_DIR, resourceType, alias),
            path.join(OUTPUT_DIR, alias)
          );
        }
      } catch (e) {
        // URL parsing or symlink creation failed, skip
      }

      if (isMainNavigationResponse) {
        // Output manifests exclude symlink aliases. Report the captured file so
        // viewers retain the main document instead of choosing a larger iframe.
        mainOutputPath = relativeOutputPath;
      }

      const urlSha256 = crypto.createHash("sha256").update(url).digest("hex");

      // Write to index
      const originalRequest = request.redirectChain()[0];
      const indexEntry = {
        ts: timestamp,
        method,
        ...(originalRequest
          ? {
              requestUrl: originalRequest.url(),
              requestMethod: originalRequest.method(),
            }
          : {}),
        url: method === "DATA" ? url.slice(0, 128) : url,
        urlSha256,
        status,
        resourceType,
        // Parsers run before this daemon emits mainOutputPath. Preserve the
        // frame identity even when a reload or iframe shares the page URL.
        ...(isMainNavigationResponse ? { isMainNavigationResponse } : {}),
        mimeType: mimeBase,
        responseSha256: sha256,
        path: "./" + path.relative(OUTPUT_DIR, uniquePath),
        extension,
      };

      if (resourceType === "script") {
        // An empty object confirms Chrome saw no map header. Keep only these
        // two fields so the consumer never has to re-request every script.
        indexEntry.headers = {
          sourcemap: headers.sourcemap,
          "x-sourcemap": headers["x-sourcemap"],
        };
      }
      await publishResponse(indexPath, indexEntry, uniquePath, aliasPaths);
    } catch (error) {
      // A body/index write failure is not an empty successful capture. Retain
      // other completed responses and surface the storage failure at shutdown.
      captureFailureCount += 1;
      const request = response.request();
      const address = new URL(response.url());
      // Keep request identity without recording query tokens or credentials.
      const location = ["http:", "https:"].includes(address.protocol)
        ? `${address.origin}${address.pathname}`.slice(0, 512) : address.protocol;
      const context = `${request.resourceType()} ${request.id} ${location}`;
      const message = `${error.name}: ${error.message} [${context}]`;
      if (!firstCaptureError) firstCaptureError = message;
      console.error(`ERROR: Cannot save response: ${message}`);
    }
  }

  // Queue only completed requests: the response event fires at headers, and
  // its body promise can remain unresolved if Chrome closes before completion.
  // Materialize one body at a time to bound retained response buffers.
  // Puppeteer starts tracking requests before our byte collector is ready.
  // An in-flight request can finish after startup without ever having a body
  // in our CDP session. Own requests from the same boundary as the recorder.
  page.on("request", onRequest);
  responseListener = (request) => {
    if (!recording.has(request)) return;
    const response = request.response();
    if (!response) return;
    pendingResponseWork = pendingResponseWork.then(() =>
      captureResponse(response)
    );
  };
  page.on("requestfinished", responseListener);

  return { browser, page };
}

function emitResult(
  status = "succeeded",
  outputStr = mainOutputPath ||
    preferredOutputPath ||
    `${responseCount} responses`
) {
  if (shuttingDown) return Promise.resolve();
  shuttingDown = true;
  emitResponseProgress(true);
  emitArchiveResultRecord(status, outputStr);
  return Promise.resolve();
}

async function handleShutdown(signal) {
  console.error(`\nReceived ${signal}, finishing response capture...`);
  if (page && !page.isClosed() && browser?.connected) {
    try {
      // The capture control connection can finish before this recorder sees
      // its final network events. A same-session round trip drains them first.
      // Use the page's CDP session without requiring a JavaScript realm that
      // navigation can destroy while this recorder is shutting down.
      await page.metrics();
    } catch (error) {
      const targetClosed = page.isClosed() || !browser?.connected ||
        error.name === "TargetCloseError";
      if (!targetClosed) {
        const message = `Response event flush failed: ${error.name}: ${error.message}`;
        console.error(`ERROR: ${message}`);
        captureFailureCount += 1;
        firstCaptureError ||= message;
      }
    }
  }
  if (page && responseListener) {
    page.off("request", onRequest);
    page.off("requestfinished", responseListener);
  }
  // Distinguish pending body writes from collector shutdown: a final count
  // alone cannot show which await prevented the terminal result from emitting.
  const writesStarted = Date.now();
  await pendingResponseWork;
  await pendingWrites.at(-1)?.done;
  console.error(`Response writes finished after ${Date.now() - writesStarted}ms`);
  try {
    const closeStarted = Date.now();
    await originalResponses?.close();
    console.error(`Original response capture closed after ${Date.now() - closeStarted}ms`);
  } catch (error) {
    const message = `${error.name}: ${error.message}`;
    console.error(`ERROR: Cannot close response capture: ${message}`);
    captureFailureCount += 1;
    firstCaptureError ||= message;
  }
  if (captureFailureCount) {
    await emitResult("failed", `${captureFailureCount} response capture error(s), ${responseCount} saved: ${firstCaptureError}`);
  } else {
    if (!responseCount) writeFileAtomic(path.join(OUTPUT_DIR, "index.jsonl"), "");
    await emitResult(responseCount > 0 ? "succeeded" : "noresults");
  }
  if (browser) {
    try {
      browser.disconnect();
    } catch (e) {}
  }
  process.exit(captureFailureCount ? 1 : 0);
}

async function main() {
  const args = parseArgs();
  const url = args.url;

  if (!url) {
    console.error("Usage: on_Snapshot__24_responses.daemon.bg.js --url=<url>");
    process.exit(1);
  }

  if (!getEnvBool("RESPONSES_ENABLED", true)) {
    console.error("Skipping (RESPONSES_ENABLED=False)");
    emitArchiveResultRecord("skipped", "RESPONSES_ENABLED=False");
    process.exit(0);
  }

  try {
    // Set up listener BEFORE navigation
    const connection = await setupListener();
    browser = connection.browser;
    page = connection.page;
    emitProcessReady("responses listener attached");
    emitResponseProgress(true);

    // Register signal handlers for graceful shutdown
    installShutdownHandler(handleShutdown);

    // Wait for chrome_navigate to complete (non-fatal)
    try {
      const timeout = getEnvInt("RESPONSES_TIMEOUT", 30) * 1000;
      await waitForNavigationComplete(CHROME_SESSION_DIR, timeout * 4, 1000);
      emitResponseProgress(true);
    } catch (e) {
      console.error(`WARN: ${e.message}`);
    }

    // console.error('Responses listener active, waiting for cleanup signal...');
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
