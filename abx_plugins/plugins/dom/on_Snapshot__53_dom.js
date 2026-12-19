#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,./config.json:required_binaries node
// /// script
// ///
/**
 * Dump the DOM of a URL using Chrome/Puppeteer.
 *
 * Requires a Chrome session (from chrome plugin) and connects to it via CDP.
 *
 * Usage: on_Snapshot__53_dom.js --url=<url>
 * Output: Writes dom/output.html
 *
 * Environment variables:
 *     DOM_ENABLED: Enable DOM extraction (default: true)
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
  writeFileAtomic,
  hasStaticFileOutput,
  isNonHtmlDocument,
  hasFailedSourceNavigation,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);
const { connectToPage } = require("../chrome/chrome_utils.js");
const hookConfig = loadConfig();

// Check if DOM is enabled BEFORE requiring puppeteer
if (!getEnvBool("DOM_ENABLED", true)) {
  console.error("Skipping DOM (DOM_ENABLED=False)");
  emitArchiveResultRecord("skipped", "DOM_ENABLED=False");
  process.exit(0);
}

// Extractor metadata
const PLUGIN_NAME = "dom";
const PLUGIN_DIR = path.basename(__dirname);
const SNAP_DIR = path.resolve((hookConfig.SNAP_DIR || ".").trim());
const OUTPUT_DIR = path.join(SNAP_DIR, PLUGIN_DIR);
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);
const OUTPUT_FILE = "output.html";
const CHROME_SESSION_DIR = "../chrome";

async function dumpDom(url, timeoutMs) {
  // Output directory is current directory (hook already runs in output dir)
  const outputPath = path.join(OUTPUT_DIR, OUTPUT_FILE);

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
    console.log("DOM extraction started");

    // Get the full DOM content
    const domContent = await page.evaluate(() => {
      // Serialize computed image and SVG sizes on a clone: stylesheets are discarded
      // by article extractors, and the live page must remain untouched.
      // Import into an inert document: cloning in the live custom-element
      // registry reruns constructors, which can expand templates again and
      // change both the cloned image order and the original page's state.
      const clone = document.implementation.createHTMLDocument("")
        .importNode(document.documentElement, true);
      const originals = document.querySelectorAll('img,svg');
      clone.querySelectorAll('img,svg').forEach((img, index) => {
        const original = originals[index];
        const style = getComputedStyle(original);
        if (parseFloat(style.width) > 0 && parseFloat(style.height) > 0) {
          img.style.width = style.width;
          img.style.height = style.height;
          if (img.tagName.toLowerCase() === 'svg') {
            img.setAttribute('width', style.width);
            img.setAttribute('height', style.height);
          }
        }
      });
      return (document.doctype ? new XMLSerializer().serializeToString(document.doctype) : '') + clone.outerHTML;
    });

    if (domContent && domContent.length > 100) {
      writeFileAtomic(outputPath, domContent);
      return { success: true, output: OUTPUT_FILE };
    } else {
      return {
        success: true,
        noresults: true,
        output: "DOM content too short or empty",
      };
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
    console.error("Usage: on_Snapshot__53_dom.js --url=<url>");
    emitArchiveResultRecord("failed", "missing required args");
    process.exit(1);
  }

  try {
    // Check if staticfile extractor already handled this (permanent skip)
    if (hasStaticFileOutput()) {
      console.error(
        `Skipping DOM - staticfile extractor already downloaded this`
      );
      emitArchiveResultRecord("noresults", "staticfile already handled");
      process.exit(0);
    }
    if (isNonHtmlDocument()) {
      console.error("Browser document is not HTML");
      emitArchiveResultRecord("noresults", "Browser document is not HTML");
      process.exit(0);
    }
    if (hasFailedSourceNavigation(url, SNAP_DIR)) {
      emitArchiveResultRecord("failed", "Source navigation failed");
      process.exit(1);
    }

    const timeoutMs = getEnvInt("DOM_TIMEOUT", getEnvInt("TIMEOUT", 30)) * 1000;

    const result = await dumpDom(url, timeoutMs);

    if (result.success) {
      if (result.noresults) {
        emitArchiveResultRecord("noresults", result.output);
        process.exit(0);
      }
      const size = fs.statSync(path.join(OUTPUT_DIR, result.output)).size;
      console.error(`DOM saved (${size} bytes)`);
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
