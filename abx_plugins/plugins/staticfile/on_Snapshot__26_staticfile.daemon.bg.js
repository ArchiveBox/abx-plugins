#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
/**
 * Detect static-file main responses using CDP during initial request.
 *
 * This hook sets up CDP listeners BEFORE chrome_navigate to capture the
 * Content-Type from the initial response. If it's a static file (PDF, image, etc.),
 * it prefers the artifact saved by the responses hook and only falls back to
 * saving its own copy when that artifact is unavailable.
 *
 * Usage: on_Snapshot__26_staticfile.daemon.bg.js --url=<url>
 * Output: Emits the saved main-response path. A successful result is also saved
 * as result.json for sibling hooks, independently of the host's log layout.
 * The next capture removes this record before accepting a new response.
 */


const installShutdownHandler = require("../base/daemon_lifecycle.js").captureShutdownSignals();

const fs = require("fs");
const path = require("path");
const { createInterface } = require("node:readline");

// Import generic helpers from base/utils.js
const {
  ensureNodeModuleResolution,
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
  copyBrowserDownload,
  captureOriginalResponseBodies,
  resolvePuppeteerModule,
  resolveChromeLaunchOptions,
} = require("../chrome/chrome_utils.js");
const puppeteer = resolvePuppeteerModule();

const PLUGIN_NAME = "staticfile";
const PLUGIN_DIR = path.basename(__dirname);
const hookConfig = loadConfig();
const SNAP_DIR = path.resolve((hookConfig.SNAP_DIR || ".").trim());
const OUTPUT_DIR = path.join(SNAP_DIR, PLUGIN_DIR);
const RESPONSES_INDEX_PATH = path.join(SNAP_DIR, "responses", "index.jsonl");
// Responses atomically replaces the index on its first current write. A
// previous attempt may have left a valid-looking document and URL alias.
const previousIndex = fs.statSync(RESPONSES_INDEX_PATH, { throwIfNoEntry: false });
const maxSize = hookConfig.STATICFILE_MAX_SIZE;
const RESULT_PATH = path.join(OUTPUT_DIR, "result.json");
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);
const CHROME_SESSION_DIR = "../chrome";

// Content-Types that indicate static files
const STATIC_CONTENT_TYPES = new Set([
  // Documents
  "application/pdf",
  "application/msword",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/vnd.ms-excel",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "application/vnd.ms-powerpoint",
  "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  "application/rtf",
  "application/epub+zip",
  // Images
  "image/png",
  "image/jpeg",
  "image/gif",
  "image/webp",
  "image/svg+xml",
  "image/x-icon",
  "image/bmp",
  "image/tiff",
  "image/avif",
  "image/heic",
  "image/heif",
  // Audio
  "audio/mpeg",
  "audio/mp3",
  "audio/wav",
  "audio/flac",
  "audio/aac",
  "audio/ogg",
  "audio/webm",
  "audio/m4a",
  "audio/opus",
  // Video
  "video/mp4",
  "video/webm",
  "video/x-matroska",
  "video/avi",
  "video/quicktime",
  "video/x-ms-wmv",
  "video/x-flv",
  // Archives
  "application/zip",
  "application/x-tar",
  "application/gzip",
  "application/x-bzip2",
  "application/x-xz",
  "application/x-7z-compressed",
  "application/x-rar-compressed",
  "application/vnd.rar",
  // Data
  "application/json",
  "application/xml",
  "text/csv",
  "text/xml",
  "application/x-yaml",
  // Executables/Binaries
  "application/octet-stream",
  "application/x-executable",
  "application/x-msdos-program",
  "application/x-apple-diskimage",
  "application/vnd.debian.binary-package",
  "application/x-rpm",
  // Other
  "application/x-bittorrent",
  "application/wasm",
]);

const STATIC_CONTENT_TYPE_PREFIXES = [
  "image/",
  "audio/",
  "video/",
  "application/zip",
  "application/x-",
];

// Global state
let detectedContentType = null;
let isStaticFile = false;
let savedOutputPath = null;
let downloadError = null;
let pendingMainResponse = null;
// Last top-level 4xx/5xx document response. Keep listening after it because
// bot challenges often answer 403 and then navigate to the real resource.
let errorMainResponse = null;
let page = null;
let browser = null;
let finalized = false;

function isStaticContentType(contentType) {
  if (!contentType) return false;

  const ct = contentType.split(";")[0].trim().toLowerCase();

  // Check exact match
  if (STATIC_CONTENT_TYPES.has(ct)) return true;

  // Check prefixes
  for (const prefix of STATIC_CONTENT_TYPE_PREFIXES) {
    if (ct.startsWith(prefix)) return true;
  }

  return false;
}

function sanitizeFilename(str, maxLen = 200) {
  const name = str.replace(/[^a-zA-Z0-9._-]/g, "_").slice(0, maxLen);
  // The hook writes result.json after publication, including on volumes
  // where case alone does not distinguish two names.
  return name.toLowerCase() === "result.json" ? "downloaded_result.json" : name;
}

function getFilenameFromUrl(url) {
  try {
    const pathname = new URL(url).pathname;
    const filename = path.basename(pathname) || "downloaded_file";
    return sanitizeFilename(filename);
  } catch (e) {
    return "downloaded_file";
  }
}

function isTopLevelNavigationRequest(request) {
  try {
    if (!request || request.isNavigationRequest?.() !== true) return false;
    const url = request.url?.() || "";
    if (!url.startsWith("http")) return false;
    const frame = request.frame?.() || null;
    return (
      !frame || frame.parentFrame?.() === null || frame === page?.mainFrame?.()
    );
  } catch (error) {
    return false;
  }
}

function getOutputPathRelativeToSnapshot(filePath) {
  if (!filePath) return null;
  return path.posix.join(
    PLUGIN_DIR,
    String(filePath).split(path.sep).join("/")
  );
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function waitForResponsesOutput(url, timeoutMs, downloadStarted) {
  const deadline = Date.now() + timeoutMs;
  const startupDeadline = Date.now() + Math.min(timeoutMs, 2000);
  const root = path.dirname(RESPONSES_INDEX_PATH);
  let scanned = 0;
  while (Date.now() < deadline && !downloadStarted()) {
    const info = fs.statSync(RESPONSES_INDEX_PATH, { throwIfNoEntry: false });
    if (!info && Date.now() >= startupDeadline) return null;
    if (info && info.ino !== previousIndex?.ino && info.size > scanned) {
      const stream = fs.createReadStream(RESPONSES_INDEX_PATH, {start: scanned, end: info.size - 1});
      try {
        for await (const line of createInterface({input: stream, crlfDelay: Infinity})) {
          let entry;
          try {
            entry = JSON.parse(line);
          } catch {
            continue;
          }
          if (!entry?.isMainNavigationResponse || entry.resourceType !== "document"
              || entry.url !== url || !(entry.status >= 200 && entry.status < 300)
              || typeof entry.path !== "string") continue;
          const file = fs.realpathSync(path.join(root, entry.path));
          if (!file.startsWith(root + path.sep)) continue;
          const stats = fs.statSync(file);
          if (!stats.isFile() || !stats.size) continue;
          if (stats.size > maxSize) throw new Error("File too large: " + stats.size + " bytes");
          return path.relative(SNAP_DIR, file).split(path.sep).join("/");
        }
      } finally {
        stream.destroy();
      }
      scanned = info.size;
    }
    await sleep(100);
  }
  return null;
}

function buildArchiveResult() {
  const outputMimeType = detectedContentType || "unknown";

  // Without a 2xx main document there is nothing static to save. The snapshot
  // ending (SIGTERM) is the normal way this daemon learns that; the page
  // failure itself belongs to chrome_navigate, not to staticfile.
  if (!detectedContentType && errorMainResponse) {
    return {
      type: "ArchiveResult",
      status: "noresults",
      output_str: `Main response was HTTP ${errorMainResponse.status} ${
        errorMainResponse.contentType || "unknown"
      } (not staticfile)`,
      plugin: PLUGIN_NAME,
      content_type: errorMainResponse.contentType || undefined,
    };
  }
  if (!detectedContentType) {
    return {
      type: "ArchiveResult",
      status: "noresults",
      output_str: "No main response captured",
      plugin: PLUGIN_NAME,
    };
  }

  if (!isStaticFile) {
    return {
      type: "ArchiveResult",
      status: "noresults",
      output_str: detectedContentType.startsWith("text/html")
        ? "Page is HTML (not staticfile)"
        : outputMimeType,
      plugin: PLUGIN_NAME,
      content_type: detectedContentType,
    };
  }

  if (downloadError) {
    return {
      type: "ArchiveResult",
      status: "failed",
      output_str: downloadError,
      plugin: PLUGIN_NAME,
      content_type: detectedContentType,
    };
  }

  if (savedOutputPath) {
    return {
      type: "ArchiveResult",
      status: "succeeded",
      output_str: savedOutputPath,
      plugin: PLUGIN_NAME,
      content_type: detectedContentType,
    };
  }

  return {
    type: "ArchiveResult",
    status: "failed",
    output_str: outputMimeType,
    plugin: PLUGIN_NAME,
    content_type: detectedContentType,
  };
}

async function setupStaticFileListener() {
  const timeout = getEnvInt("STATICFILE_TIMEOUT", 30) * 1000;

  // Connect to Chrome page using shared utility
  const connection = await connectToPage({
    chromeSessionDir: CHROME_SESSION_DIR,
    timeoutMs: timeout,
    puppeteer,
  });
  browser = connection.browser;
  page = connection.page;
  const originalPdfResponses = getEnvBool("RESPONSES_ENABLED", true)
    ? null : await captureOriginalResponseBodies(page);

  // Chrome handles Content-Disposition attachments as downloads, so their
  // response bodies are unavailable to response.buffer(). Keep the existing
  // persona-wide download directory shared with ArchiveWeb.page exports; only
  // claim a completed download from this snapshot's main frame.
  const downloadDir = path.resolve(
    resolveChromeLaunchOptions(hookConfig).CHROME_DOWNLOADS_DIR
  );
  fs.mkdirSync(downloadDir, { recursive: true });
  const pageSession = await page.target().createCDPSession();
  const frameTree = await pageSession.send("Page.getFrameTree");
  const mainFrameId = frameTree.frameTree.frame.id;
  // Read-only Page events leave the persistent browser download policy intact.
  await pageSession.send("Page.enable");
  let downloadGuid = null;
  let downloadFilename = null;
  let downloadTerminal = null;
  let resolveDownload;
  const browserDownload = new Promise((resolve) => {
    resolveDownload = resolve;
  });
  const onDownloadWillBegin = (event) => {
    if (event.frameId !== mainFrameId || downloadGuid) return;
    downloadGuid = event.guid;
    downloadFilename = event.suggestedFilename;
  };
  const onDownloadProgress = (event) => {
    if (event.guid !== downloadGuid) return;
    if (["completed", "canceled", "interrupted"].includes(event.state)) {
      downloadTerminal = { event, filename: downloadFilename };
      resolveDownload(downloadTerminal);
    }
  };
  pageSession.on("Page.downloadWillBegin", onDownloadWillBegin);
  pageSession.on("Page.downloadProgress", onDownloadProgress);

  async function waitForDownloadUntil(deadline) {
    if (downloadTerminal) return downloadTerminal;
    const remaining = deadline - Date.now();
    if (remaining <= 0) throw new Error("Browser download did not complete");
    let timer;
    try {
      return await Promise.race([
        browserDownload,
        new Promise((_, reject) => {
          timer = setTimeout(
            () => reject(new Error("Browser download did not complete")),
            remaining
          );
        }),
      ]);
    } finally {
      clearTimeout(timer);
    }
  }

  async function saveBrowserDownload(download, deadline) {
    const { event, filename } = download;
    if (event.state !== "completed") {
      throw new Error(`Browser download ${event.state}`);
    }
    const sourcePath = path.resolve(downloadDir, event.guid);
    const relativeSource = path.relative(downloadDir, sourcePath);
    if (relativeSource.startsWith("..") || path.isAbsolute(relativeSource)) {
      throw new Error("Browser download escaped shared directory");
    }
    do {
      const size = fs.existsSync(sourcePath) ? fs.statSync(sourcePath).size : 0;
      if (size === event.receivedBytes && size > 0) {
        if (size > maxSize) throw new Error(`File too large: ${size} bytes`);
        const outputName = sanitizeFilename(filename || path.basename(sourcePath));
        await copyBrowserDownload(sourcePath, path.join(OUTPUT_DIR, outputName));
        return getOutputPathRelativeToSnapshot(outputName);
      }
      await sleep(50);
    } while (Date.now() < deadline);
    throw new Error("Completed browser download was not published");
  }

  let resolveMainResponse;
  let rejectMainResponse;
  const mainResponseHandled = new Promise((resolve, reject) => {
    resolveMainResponse = resolve;
    rejectMainResponse = reject;
  });

  const failTimer = setTimeout(() => {
    // No 2xx main document yet means there is no static file to save, which
    // is a noresults outcome rather than a staticfile failure.
    if (!firstResponseHandled) {
      finish();
      return;
    }
    rejectMainResponse(
      new Error(
        `Timed out waiting for main response after ${
          (timeout * 4) / 1000
        } seconds`
      )
    );
  }, timeout * 4);

  const finish = () => {
    clearTimeout(failTimer);
    pageSession.off("Page.downloadWillBegin", onDownloadWillBegin);
    pageSession.off("Page.downloadProgress", onDownloadProgress);
    resolveMainResponse(buildArchiveResult());
  };

  let firstResponseHandled = false;

  page.on("response", async (response) => {
    if (firstResponseHandled) return;

    try {
      const request = response.request();
      const url = response.url();
      const headers = response.headers();
      const contentType = headers["content-type"] || "";
      const status = response.status();

      // Only process the main document response
      if (!isTopLevelNavigationRequest(request)) return;
      if (status >= 400) {
        errorMainResponse = {
          status,
          contentType: contentType.split(";")[0].trim(),
        };
        return;
      }
      if (status < 200 || status >= 300) return;

      firstResponseHandled = true;
      detectedContentType = contentType.split(";")[0].trim();

      console.error(`Detected Content-Type: ${detectedContentType}`);

      // Check if it's a static file
      if (!isStaticContentType(detectedContentType)) {
        console.error("Not a static file, skipping download");
        finish();
        return;
      }

      isStaticFile = true;
      console.error("Static file detected, waiting for saved output...");

      const responsesEnabled = getEnvBool("RESPONSES_ENABLED", true);
      const isAttachment = /\battachment\b/i.test(
        headers["content-disposition"] || ""
      );
      const deadline = Date.now() + timeout;
      if (!isAttachment && responsesEnabled) {
        const responsesOutputPath = await waitForResponsesOutput(
          url,
          timeout,
          () => Boolean(downloadGuid)
        );
        if (responsesOutputPath) {
          savedOutputPath = responsesOutputPath;
          finish();
          return;
        }
      }

      // Chrome also downloads unsupported document types without an attachment
      // header. Its main-frame download event is authoritative: those bytes will
      // never appear in responses/, so do not spend the hook budget waiting there.
      if (isAttachment || downloadGuid) {
        savedOutputPath = await saveBrowserDownload(
          await waitForDownloadUntil(deadline),
          deadline
        );
        finish();
        return;
      }

      console.error("Saving static file fallback locally...");

      // Download the file
      let buffer;
      try {
        if (detectedContentType === "application/pdf") {
          buffer = await originalPdfResponses?.read(response);
          if (!buffer) throw new Error("Original PDF response was not captured");
        } else {
          buffer = await response.buffer();
        }
      } catch (bodyError) {
        try {
          savedOutputPath = await saveBrowserDownload(
            await waitForDownloadUntil(deadline),
            deadline
          );
          finish();
          return;
        } catch (browserError) {
          throw new Error(
            `Response body unavailable: ${bodyError.message}; ${browserError.message}`
          );
        }
      }

      if (buffer.length > maxSize) {
        downloadError = `File too large: ${buffer.length} bytes > ${maxSize} max`;
        finish();
        return;
      }

      // Determine filename
      let filename = getFilenameFromUrl(url);

      // Check content-disposition header for better filename
      const contentDisp = headers["content-disposition"] || "";
      const extended = contentDisp.match(/filename\*\s*=\s*UTF-8'[^']*'([^;\r\n]+)/i);
      const regular = contentDisp.match(/filename\s*=\s*["']?([^"';\r\n]+)/i);
      if (regular) filename = sanitizeFilename(regular[1].trim());
      if (extended) {
        try {
          filename = sanitizeFilename(decodeURIComponent(extended[1].trim()));
        } catch {
          // A malformed extended value still permits the ordinary filename.
        }
      }

      const outputPath = path.join(OUTPUT_DIR, filename);
      fs.writeFileSync(outputPath, buffer);

      savedOutputPath = getOutputPathRelativeToSnapshot(filename);
      console.error(
        `Static file downloaded (${buffer.length} bytes): ${filename}`
      );
      finish();
    } catch (e) {
      downloadError = `${e.name}: ${e.message}`;
      console.error(`Error downloading static file: ${downloadError}`);
      firstResponseHandled = true;
      finish();
    }
  });

  page.on("requestfailed", (request) => {
    if (firstResponseHandled) return;
    try {
      if (!isTopLevelNavigationRequest(request)) return;
      firstResponseHandled = true;
      const failure = request.failure();
      downloadError = failure ? failure.errorText : "Request failed";
      rejectMainResponse(new Error(downloadError));
    } catch (e) {
      rejectMainResponse(e);
    }
  });

  return { browser, page, mainResponseHandled, originalPdfResponses };
}

function emitResult(result) {
  // Consumers must not depend on the host's per-attempt stdout log layout.
  if (result.status === "succeeded") {
    writeFileAtomic(RESULT_PATH, JSON.stringify(result));
  }
  emitArchiveResultRecord(result.status, result.output_str, {
    plugin: result.plugin,
    content_type: result.content_type,
  });
  return Promise.resolve();
}

async function handleShutdown(signal) {
  console.error(`\nReceived ${signal}, emitting final results...`);
  // A navigation can finish by starting a browser download. Let the main
  // response handler publish its bytes and result before this hook exits.
  if (isStaticFile && pendingMainResponse && !finalized) {
    await pendingMainResponse;
    return;
  }
  if (finalized) {
    process.exit(0);
  }
  finalized = true;
  await emitResult(buildArchiveResult());
  process.exit(0);
}

async function main() {
  const args = parseArgs();
  const url = args.url;

  if (!url) {
    console.error("Usage: on_Snapshot__26_staticfile.daemon.bg.js --url=<url>");
    process.exit(1);
  }

  fs.rmSync(RESULT_PATH, {force: true});

  if (!getEnvBool("STATICFILE_ENABLED", true)) {
    console.error("Skipping (STATICFILE_ENABLED=False)");
    emitArchiveResultRecord("skipped", "STATICFILE_ENABLED=False");
    process.exit(0);
  }


  // Register signal handlers for graceful shutdown
  installShutdownHandler(handleShutdown);

  try {
    // Set up static file listener BEFORE navigation and finish on the
    // first successful main-document response.
    const connection = await setupStaticFileListener();
    pendingMainResponse = connection.mainResponseHandled;
    emitProcessReady("staticfile listener attached");
    console.error("waiting for initial response...");
    const result = await connection.mainResponseHandled;
    await connection.originalPdfResponses?.close();
    finalized = true;
    await emitResult(result);
    if (browser) {
      try {
        browser.disconnect();
      } catch (e) {}
    }
    process.exit(result.status === "failed" ? 1 : 0);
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
  const error = `${e.name}: ${e.message}`;
  await emitResult({
    type: "ArchiveResult",
    status: "failed",
    output_str: error,
  });
  process.exit(1);
});
