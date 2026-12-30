#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
/**
 * Extract the title of a URL.
 *
 * Requires a Chrome session (from chrome plugin) and connects to it via CDP
 * to get the page title (which includes JS-rendered content).
 *
 * Usage: on_Snapshot__54_title.js --url=<url>
 * Output: Writes title/title.txt
 *
 * Environment variables:
 *     TITLE_TIMEOUT: Timeout in seconds (default: 30)
 */

const fs = require("fs");
const path = require("path");
const {
  ensureNodeModuleResolution,
  getEnvInt,
  loadConfig,
  parseArgs,
  emitArchiveResultRecord,
  writeFileAtomic,
} = require("../base/utils.js");
const hookConfig = loadConfig();
if (!hookConfig.TITLE_ENABLED) {
  emitArchiveResultRecord("skipped", "TITLE_ENABLED=False");
  process.exit(0);
}
ensureNodeModuleResolution(module);
const { connectToPage } = require("../chrome/chrome_utils.js");

// Extractor metadata
const PLUGIN_DIR = path.basename(__dirname);
const SNAP_DIR = path.resolve((hookConfig.SNAP_DIR || ".").trim());
const OUTPUT_DIR = path.join(SNAP_DIR, PLUGIN_DIR);
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);
const OUTPUT_FILE = "title.txt";
const CHROME_SESSION_DIR = "../chrome";

async function extractTitle() {
  // Output directory is current directory (hook already runs in output dir)
  const outputPath = path.join(OUTPUT_DIR, OUTPUT_FILE);
  const timeoutMs = getEnvInt("TITLE_TIMEOUT", getEnvInt("TIMEOUT", 30)) * 1000;
  let browser = null;

  try {
    const connection = await connectToPage({
      networkEnabled: false,
      chromeSessionDir: CHROME_SESSION_DIR,
      timeoutMs,
      waitForNavigationComplete: true,
      postLoadDelayMs: 200,
    });
    browser = connection.browser;
    const page = connection.page;
    console.log("Title extraction started");

    // Social posts can keep a brand-only document.title after rendering (e.g.
    // Instagram). Prefer their descriptive sharing metadata without relying on
    // site-specific user agents, then fall back to the rendered page title.
    const title = await page.evaluate(() => (
      document.querySelector('meta[property="og:title"]')?.content?.trim() ||
      document.querySelector('meta[name="twitter:title"]')?.content?.trim() ||
      document.title.trim() ||
      document.querySelector("h1")?.textContent?.trim()
    ));

    if (title) {
      writeFileAtomic(outputPath, title);
      return { success: true, output: OUTPUT_FILE, title, method: "cdp" };
    }
    return { success: true, noresults: true, output: "No title found" };
  } catch (e) {
    return { success: false, error: e.message };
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
    console.error("Usage: on_Snapshot__54_title.js --url=<url>");
    emitArchiveResultRecord("failed", "missing required args");
    process.exit(1);
  }

  let status = "failed";
  let output = null;
  let error = "";
  let extractedTitle = null;

  try {
    const result = await extractTitle();

    if (result.success) {
      if (result.noresults) {
        status = "noresults";
        output = result.output;
      } else {
        status = "succeeded";
        output = result.output;
        extractedTitle = result.title;
        console.error(`Title extracted (${result.method}): ${result.title}`);
      }
    } else {
      error = result.error;
      status = "failed";
    }
  } catch (e) {
    error = `${e.name}: ${e.message}`;
    status = "failed";
  }

  if (error) {
    console.error(`ERROR: ${error}`);
  }

  // Output ArchiveResult JSONL
  emitArchiveResultRecord(status, extractedTitle || output || error || "");
  process.exit(status === "failed" ? 1 : 0);
}

main().catch((e) => {
  console.error(`Fatal error: ${e.message}`);
  emitArchiveResultRecord("failed", `${e.name}: ${e.message}`);
  process.exit(1);
});
