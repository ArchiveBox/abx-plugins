#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
const fs = require("fs");
const path = require("path");
const { loadConfig, emitArchiveResultRecord, writeFileAtomic, isNonHtmlDocument } = require("../base/utils.js");
const { hasStaticFileOutput } = require("../staticfile/utils.js");
const { connectToPage } = require("../chrome/chrome_utils.js");

async function main() {
  const config = loadConfig(null, { hydrateUserAgent: false });
  if (!config.JSONLD_ENABLED) return {status: "skipped", output: "JSONLD_ENABLED=False"};
  const root = path.resolve(config.SNAP_DIR || ".");
  const file = path.join(root, "jsonld/graph.jsonld");
  if (hasStaticFileOutput(path.join(root, "staticfile")) || isNonHtmlDocument(path.join(root, "chrome/navigation.json"))) {
    fs.rmSync(file, {force: true});
    return {status: "noresults", output: "Not an HTML page"};
  }
  const { browser, page } = await connectToPage({
    chromeSessionDir: path.join(root, "chrome"),
    networkEnabled: false,
    timeoutMs: config.TIMEOUT * 1000,
    waitForNavigationComplete: true,
  });
  try {
    const blocks = await page.evaluate(() => {
      const nodes = [];
      let remaining = 2_000_000;
      for (const script of document.querySelectorAll('script[type="application/ld+json" i]')) {
        const text = script.textContent.trim();
        if (!text || text.length > remaining) continue;
        try {
          // Preserve contexts, nested arrays and named graphs verbatim.
          for (const node of [JSON.parse(text)].flat()) {
            if (node && typeof node === "object" && !Array.isArray(node)) nodes.push(node);
          }
          remaining -= text.length;
        } catch { /* A broken script must not hide the next one. */ }
      }
      return nodes;
    });
    if (!blocks.length) {
      // Retire stale data only after the current page was read successfully.
      fs.rmSync(file, {force: true});
      return {status: "noresults", output: "No JSON-LD"};
    }
    fs.mkdirSync(path.dirname(file), {recursive: true});
    writeFileAtomic(file, JSON.stringify(blocks));
  } finally {
    await browser.disconnect();
  }
  return {status: "succeeded", output: "jsonld/graph.jsonld"};
}

// A failed disconnect must replace the pending result, never emit a second one.
main().then(({status, output}) => emitArchiveResultRecord(status, output)).catch(error => {
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
