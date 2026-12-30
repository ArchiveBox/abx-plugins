#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
/**
 * Print a URL to PDF using Chrome/Puppeteer.
 *
 * Requires a Chrome session (from chrome plugin) and connects to it via CDP.
 *
 * Usage: on_Snapshot__52_pdf.js --url=<url>
 * Output: Writes pdf/output.pdf
 *
 * Environment variables:
 *     PDF_ENABLED: Enable PDF generation (default: false)
 */

const fs = require("fs");
const path = require("path");
const {
  ensureNodeModuleResolution,
  getEnvInt,
  loadConfig,
  parseArgs,
  emitArchiveResultRecord,
  isNonHtmlDocument,
} = require("../base/utils.js");
const { hasStaticFileOutput } = require("../staticfile/utils.js");
ensureNodeModuleResolution(module);
const { connectToPage } = require("../chrome/chrome_utils.js");
const hookConfig = loadConfig();

function tempPathFor(filePath) {
  const dir = path.dirname(filePath);
  const base = path.basename(filePath);
  return path.join(dir, `.${base}.${process.pid}.tmp`);
}

// Check if PDF is enabled BEFORE requiring puppeteer
if (!hookConfig.PDF_ENABLED) {
  console.error("Skipping PDF (PDF_ENABLED=False)");
  emitArchiveResultRecord("skipped", "PDF_ENABLED=False");
  process.exit(0);
}

// Extractor metadata
const PLUGIN_DIR = path.basename(__dirname);
const SNAP_DIR = path.resolve((hookConfig.SNAP_DIR || ".").trim());
const OUTPUT_DIR = path.join(SNAP_DIR, PLUGIN_DIR);
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);
const OUTPUT_FILE = "output.pdf";
const CHROME_SESSION_DIR = "../chrome";

// Chrome's PDF compositor can spend minutes on one unbroken glyph run,
// even if the line is clipped to a small embedded data preview. Adjacent
// Text nodes paint in smaller runs without inserting line breaks or markup.
function splitPrintRuns() {
  const changes = [];
  for (const pre of document.querySelectorAll("pre")) {
    const node = pre.firstChild;
    if (node?.nodeType !== Node.TEXT_NODE || node.nextSibling) continue;
    const text = node.data;
    // Keep ordinary source listings and complex shaping untouched.
    if (text.length < 65536 || /[^ -~]/.test(text)) continue;
    const pieces = document.createDocumentFragment();
    for (let i = 0; i < text.length; i += 1024) {
      pieces.appendChild(document.createTextNode(text.slice(i, i + 1024)));
    }
    const parts = Array.from(pieces.childNodes);
    node.replaceWith(pieces);
    changes.push([pre, node, parts]);
  }
  if (!changes.length) return null;
  return () => {
    // Other extractors share this document. Restore the original node
    // identity, without rolling back live page edits made during printing.
    for (const [pre, node, parts] of changes) {
      if (
        pre.childNodes.length === parts.length &&
        parts.every((part, i) => pre.childNodes[i] === part) &&
        pre.textContent === node.data
      ) pre.replaceChildren(node);
    }
  };
}

async function printToPdf(url, timeoutMs) {
  // Output directory is current directory (hook already runs in output dir)
  const outputPath = path.join(OUTPUT_DIR, OUTPUT_FILE);
  const tempOutputPath = tempPathFor(outputPath);

  let browser = null;
  let restores = [];

  try {
    const connection = await connectToPage({
      chromeSessionDir: CHROME_SESSION_DIR,
      timeoutMs,
      waitForNavigationComplete: true,
      postLoadDelayMs: 200,
    });
    browser = connection.browser;
    const page = connection.page;
    console.error("PDF capture started");

    // Data previews often live in a cross-origin iframe. A frame can
    // navigate or disappear while preparing the print, so keep cleanup
    // independent for each document and report any failed preparation.
    restores = await Promise.allSettled(
      page.frames().map((frame) => frame.evaluateHandle(splitPrintRuns)),
    );

    // Print to PDF
    console.error("rendering page to PDF...");
    const [width, height] = hookConfig.PDF_RESOLUTION.split(",").map(Number);
    if (!(width > 0 && height > 0)) throw new Error("Invalid PDF_RESOLUTION");
    const pdf = await page.pdf({
      // Keep rendering on the configured deadline, not Puppeteer's implicit 30s.
      timeout: timeoutMs,
      path: tempOutputPath,
      width,
      height,
      printBackground: true,
      margin: {
        top: "0.5in",
        right: "0.5in",
        bottom: "0.5in",
        left: "0.5in",
      },
    });

    // Keep the prior capture until Chrome returns a complete PDF.
    if (Buffer.from(pdf.subarray(0, 5)).toString() !== "%PDF-" ||
        !Buffer.from(pdf.subarray(-1024)).includes("%%EOF")) {
      return { success: false, error: "Incomplete PDF" };
    }
    fs.renameSync(tempOutputPath, outputPath);
    return { success: true, output: OUTPUT_FILE };
  } catch (e) {
    return { success: false, error: `${e.name}: ${e.message}` };
  } finally {
    await Promise.all(
      restores.map(async (result) => {
        if (result.status === "rejected") {
          console.error("PDF text preparation:", result.reason.message);
          return;
        }
        const handle = result.value;
        // No remote object was allocated for ordinary frames returning null.
        if (!handle.remoteObject().objectId) return;
        try {
          await handle.evaluate((undo) => undo());
        } catch (error) {
          // Navigation destroys the old context, including its text nodes.
          console.error("PDF text cleanup:", error.message);
        } finally {
          await handle.dispose();
        }
      }),
    );
    if (browser) browser.disconnect();
    fs.rmSync(tempOutputPath, { force: true });
  }
}

async function main() {
  const args = parseArgs();
  const url = args.url;

  if (!url) {
    console.error("Usage: on_Snapshot__52_pdf.js --url=<url>");
    emitArchiveResultRecord("failed", "missing required args");
    process.exit(1);
  }

  try {
    // Check if staticfile extractor already handled this (permanent skip)
    if (hasStaticFileOutput()) {
      console.error(
        `Skipping PDF - staticfile extractor already downloaded this`
      );
      emitArchiveResultRecord("noresults", "staticfile already handled");
      process.exit(0);
    }
    if (isNonHtmlDocument()) {
      console.error("Browser document is not HTML");
      emitArchiveResultRecord("noresults", "Browser document is not HTML");
      process.exit(0);
    }

    const timeoutMs = getEnvInt("PDF_TIMEOUT", getEnvInt("TIMEOUT", 30)) * 1000;

    const result = await printToPdf(url, timeoutMs);

    if (result.success) {
      // Success - emit ArchiveResult
      const size = fs.statSync(path.join(OUTPUT_DIR, result.output)).size;
      console.error(`PDF saved (${size} bytes)`);
      emitArchiveResultRecord("succeeded", `${PLUGIN_DIR}/${result.output}`);
      process.exit(0);
    } else {
      console.error(`ERROR: ${result.error}`);
      emitArchiveResultRecord("failed", result.error);
      process.exit(1);
    }
  } catch (e) {
    console.error(`ERROR: ${e.name}: ${e.message}`);
    emitArchiveResultRecord("failed", `${e.name}: ${e.message}`);
    process.exit(1);
  }
}

main().catch((e) => {
  console.error(`Fatal error: ${e.message}`);
  emitArchiveResultRecord("failed", `${e.name}: ${e.message}`);
  process.exit(1);
});
