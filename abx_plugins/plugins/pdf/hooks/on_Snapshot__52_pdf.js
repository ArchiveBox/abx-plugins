#!/usr/bin/env -S abxpkg run --script --deps-from=../../chrome/config.json:binaries,../config.json:binaries node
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
 *     PDF_ENABLED: Enable PDF generation (default: true)
 */

const fs = require("fs");
const path = require("path");
const {
  ensureNodeModuleResolution,
  getEnvBool,
  getEnvInt,
  loadConfig,
  parseArgs,
  emitArchiveResultRecord,
  hasStaticFileOutput,
  isNonHtmlDocument,
} = require("../../base/utils.js");
ensureNodeModuleResolution(module);
const { connectToPage } = require("../../chrome/chrome_utils.js");
const hookConfig = loadConfig();

function tempPathFor(filePath) {
  const dir = path.dirname(filePath);
  const base = path.basename(filePath);
  return path.join(dir, `.${base}.${process.pid}.tmp`);
}

// Check if PDF is enabled BEFORE requiring puppeteer
if (!getEnvBool("PDF_ENABLED", true)) {
  console.error("Skipping PDF (PDF_ENABLED=False)");
  emitArchiveResultRecord("skipped", "PDF_ENABLED=False");
  process.exit(0);
}

// Extractor metadata
const PLUGIN_NAME = "pdf";
const PLUGIN_DIR = path.basename(path.dirname(__dirname));
const SNAP_DIR = path.resolve((hookConfig.SNAP_DIR || ".").trim());
const OUTPUT_DIR = path.join(SNAP_DIR, PLUGIN_DIR);
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);
const OUTPUT_FILE = "output.pdf";
const CHROME_SESSION_DIR = "../chrome";

async function printToPdf(url, timeoutMs) {
  // Output directory is current directory (hook already runs in output dir)
  const outputPath = path.join(OUTPUT_DIR, OUTPUT_FILE);
  const tempOutputPath = tempPathFor(outputPath);

  let browser = null;

  try {
    const connection = await connectToPage({
      chromeSessionDir: CHROME_SESSION_DIR,
      timeoutMs,
      waitForNavigationComplete: true,
      postLoadDelayMs: 200,
    });
    browser = connection.browser;
    const page = connection.page;
    console.log("PDF capture started");

    // Print to PDF
    console.log("rendering page to PDF...");
    await page.pdf({
      // Keep rendering on the configured deadline, not Puppeteer's implicit 30s.
      timeout: timeoutMs,
      path: tempOutputPath,
      format: "A4",
      printBackground: true,
      margin: {
        top: "0.5in",
        right: "0.5in",
        bottom: "0.5in",
        left: "0.5in",
      },
    });

    fs.renameSync(tempOutputPath, outputPath);

    if (fs.existsSync(outputPath) && fs.statSync(outputPath).size > 0) {
      return { success: true, output: OUTPUT_FILE };
    } else {
      return { success: false, error: "PDF file not created" };
    }
  } catch (e) {
    return { success: false, error: `${e.name}: ${e.message}` };
  } finally {
    if (browser) {
      browser.disconnect();
    }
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
