#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
const fs = require("node:fs");
const path = require("node:path");
const {
  loadConfig, parseArgs, emitArchiveResultRecord, writeFileAtomic,
} = require("../base/utils.js");
const { saveDownloads } = require("../base/downloads.js");
const chrome = require("../chrome/chrome_utils.js");

function source(value) {
  if (!URL.canParse(value)) return null;
  const { protocol, hostname, pathname } = new URL(value);
  if (protocol !== "https:") return null;
  if (hostname === "ancestors.familysearch.org")
    return pathname.match(/^\/(?:[a-z-]+\/)?([A-Z0-9]+-[A-Z0-9]+)(?:\/|$)/)?.[1];
  if (!["www.familysearch.org", "familysearch.org"].includes(hostname)) return null;
  return pathname.match(/^\/(?:[a-z-]+\/)?ark:\/61903\/((?:1:1|3:1|3:2):[\w-]+)/)?.[1];
}

function extract(id) {
  const main = document.querySelector("main") || document;
  const text = (element) => element?.textContent.trim().replace(/\s+/g, " ");
  if (location.hostname === "ancestors.familysearch.org") {
    for (const script of document.querySelectorAll('script[type="application/ld+json"]')) {
      let person;
      try {
        person = JSON.parse(script.textContent);
      } catch {
        continue;
      }
      if (person?.["@type"] !== "Person" || person.identifier !== id) continue;
      // The profile embeds relatives and vital dates, but its biography and
      // source references are published separately in the visible cards.
      person.description = text(main.querySelector('[data-testid="life-of-card"] p'));
      person.citation = Array.from(main.querySelectorAll('[data-testid="source-item"]'), text);
      return [person];
    }
    return [];
  }

  // Retain repeated labels and leading zeroes. A film identifier, page,
  // image number and line number can all describe the same entry.
  const record = {
    "@context": "https://schema.org",
    "@type": id.startsWith("3:") ? "ImageObject" : "ArchiveComponent",
    identifier: id,
    url: location.origin + "/ark:/61903/" + id,
    name: text(main.querySelector("h1")),
    description: text(main.querySelector("h2")),
    citation: text(main.querySelector('[data-testid="documentInformationCitation"]')),
    additionalProperty: [],
  };
  const collection = main.querySelector('a[href*="/search/collection/"]');
  if (collection)
    record.isPartOf = { "@type": "Collection", name: text(collection), url: collection.href };
  const image = main.querySelector('a[href*="/ark:/61903/3:"]');
  if (image) record.image = image.href;

  const rows = [record];
  for (const row of main.querySelectorAll("table tr")) {
    const label = row.querySelector('th[scope="row"]');
    if (!label) continue;
    const related = label.querySelector('a[href*="/ark:/61903/1:1:"]');
    const values = Array.from(row.querySelectorAll("td"), (cell) =>
      cell.innerText.trim().replace(/\s+/g, " ")).filter(Boolean);
    if (related) {
      rows.push({ "@type": "Person", name: text(related), url: related.href, description: values.join(" · ") });
    } else if (values.length) {
      record.additionalProperty.push({ "@type": "PropertyValue", name: text(label), value: values.join(" · ") });
    }
  }
  if (id.startsWith("1:") && !record.citation && !record.additionalProperty.length) return [];
  return rows;
}

// Only the selected image's enabled Download control can authorize an export.
// Never infer a scan URL from the identifier, tiles or a thumbnail.
const downloadControl = [
  'button[aria-label="Download"]', 'button[title="Download"]',
  'button[aria-label="Download image" i]', 'a[download][href]',
].map((s) => s + ':not([disabled]):not([aria-disabled="true"])').join(",");

async function downloadImage(connection, chromeSessionDir, url, config, output, remaining) {
  const { browser, page } = connection;
  // Use a separate export tab so the rest of the snapshot stays on the record.
  const viewer = await chrome.openExportPage({ page, chromeSessionDir, timeoutMs: remaining() });
  let downloads = [];
  try {
    await viewer.goto(url, { waitUntil: "networkidle2", timeout: remaining() });
    if (!source(viewer.url())?.startsWith("3:")) return;
    const button = await viewer.$(downloadControl);
    if (!button || !(await button.isVisible())) return;
    downloads = await chrome.captureBrowserDownloads({
      browser, page: viewer, timeoutMs: remaining(),
      downloadPath: chrome.resolveChromeLaunchOptions(config).CHROME_DOWNLOADS_DIR,
      trigger: () => button.click(),
    });
    if (!/\.(jpe?g|png|tiff?|pdf|webp)$/i.test(downloads[0].suggestedFilename))
      throw new Error("Expected a FamilySearch image or PDF");
    const manifest = await saveDownloads(output, url, downloads, { timeoutMs: remaining() });
    return manifest.files[0].path;
  } finally {
    for (const item of downloads) fs.rmSync(item.filePath, { force: true });
    await chrome.closeExportPage({ page: viewer, chromeSessionDir });
  }
}

async function main() {
  const config = loadConfig(null, { hydrateUserAgent: false });
  if (!config.FAMILYSEARCH_ENABLED)
    return emitArchiveResultRecord("skipped", "FAMILYSEARCH_ENABLED=False");
  const root = path.resolve(config.SNAP_DIR || ".");
  const chromeSessionDir = path.join(root, "chrome");
  const urls = chrome.readNavigatedUrls(chromeSessionDir) || [parseArgs().url];
  if (!urls.some(source))
    return emitArchiveResultRecord("noresults", "No FamilySearch record");

  const timeoutMs = config.TIMEOUT * 1000 || 2147483647;
  const deadline = Date.now() + timeoutMs;
  let stopped = false;
  const remaining = () => {
    if (stopped || Date.now() >= deadline) throw new Error("FamilySearch capture interrupted");
    return deadline - Date.now();
  };
  const connection = await chrome.connectToPage({
    chromeSessionDir, timeoutMs, waitForNavigationComplete: true, networkEnabled: false,
  });
  const { browser, page } = connection;
  process.once("SIGTERM", () => {
    stopped = true;
    browser.disconnect();
  });
  try {
    const id = source(page.url());
    if (!id) return emitArchiveResultRecord("noresults", "No FamilySearch record");
    // Record details hydrate after the navigation marker. Wait for a record
    // element, not network idle, since the viewer keeps connections open.
    if (id.startsWith("1:"))
      await page.waitForSelector(
        'main [data-testid="documentInformationCitation"],main table caption,main [role="alert"],main form[action*="login"]',
        { timeout: remaining() },
      );
    if (!id.includes(":"))
      await page.waitForSelector('main [data-testid="life-of-card"] p', { timeout: remaining() });
    const rows = await page.mainFrame().isolatedRealm().evaluate(extract, id);
    if (!rows.length)
      return emitArchiveResultRecord("noresults", "No FamilySearch record");
    const record = rows[0];
    const output = path.join(root, "familysearch");
    // An image-only page has no transcription to save. For a record, save
    // its citation and household first in case the image export stalls.
    if (id.startsWith("3:")) {
      record.contentUrl = await downloadImage(connection, chromeSessionDir, page.url(), config, output, remaining);
      if (!record.contentUrl && !record.citation)
        return emitArchiveResultRecord("noresults", "Image download unavailable");
    }
    fs.mkdirSync(output, { recursive: true });
    if (record.citation?.length)
      writeFileAtomic(path.join(output, "citation.txt"), [record.citation].flat().join("\n") + "\n");
    // Names in a household and exact film numbers must be searchable
    // independently of the spelling used in the catalog citation.
    const relatives = [record.parent, record.spouse, record.children, record.sibling].flat().filter(Boolean);
    const text = [
      record.name, record.identifier, record.url, record.description,
      ...(record.additionalProperty || []).map(({ name, value }) => name + "\t" + value),
      ...[...rows.slice(1), ...relatives].map((person) =>
        [person.name, person.identifier, person.description, person.url].filter(Boolean).join("\t")),
    ];
    writeFileAtomic(path.join(output, "record.txt"), text.filter(Boolean).join("\n") + "\n");
    const publish = () => writeFileAtomic(path.join(output, "familysearch.ldjson"),
      rows.map((row) => JSON.stringify(row) + "\n").join(""));
    publish();
    if (id.startsWith("1:") && source(record.image)?.startsWith("3:")) {
      record.contentUrl = await downloadImage(connection, chromeSessionDir, record.image, config, output, remaining);
      if (record.contentUrl) publish();
    }
    return emitArchiveResultRecord("succeeded", "familysearch/familysearch.ldjson", {
      output_json: { name: record.name || id, description: record.isPartOf?.name || record.description },
    });
  } finally {
    await browser.disconnect();
  }
}

main().catch((error) => {
  console.error(error.message);
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
