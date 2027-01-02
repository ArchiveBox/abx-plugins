#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const { randomUUID } = require("node:crypto");
const {
  loadConfig,
  parseArgs,
  writeFileAtomic,
  emitArchiveResultRecord,
  emitSnapshotRecord,
} = require("../base/utils.js");
const { saveDownloads } = require("../base/downloads.js");
const {
  connectToPage,
  readNavigatedUrls,
  downloadBrowserResource,
  openExportPage,
  closeExportPage,
} = require("../chrome/chrome_utils.js");

const { captureShutdownSignals } = require("../base/daemon_lifecycle.js");
// Standalone, foreground hooks have no readiness phase. Remember shutdown
// during startup so a late CDP attach can't start a second round of downloads.
const onShutdown = captureShutdownSignals({ keepAlive: false });
const config = loadConfig();
const root = path.resolve(config.SNAP_DIR || ".");
const output = path.join(root, "ravelry");
const chromeSessionDir = path.join(root, "chrome");

function matches(value) {
  if (!URL.canParse(value)) return false;
  const url = new URL(value);
  return (
    url.protocol === "https:" &&
    /(^|\.)ravelry\.com$/.test(url.hostname) &&
    /^\/(patterns\/library\/[^/]+|people\/[^/]+\/library)\/?$/.test(url.pathname)
  );
}

async function extract() {
  const all = (selector, scope = document) => Array.from(scope.querySelectorAll(selector));
  const text = (el) => el?.textContent.replace(/\s+/g, " ").trim();
  if (location.pathname.startsWith("/people/")) {
    const patterns = new Map();
    for (const a of all('a[href*="/patterns/library/"]')) {
      if (text(a) || !patterns.has(a.href))
        patterns.set(a.href, { "@type": "HowTo", url: a.href, name: text(a) || a.title });
    }
    return { library: Array.from(patterns.values()), next: document.querySelector('a[rel="next"]')?.href };
  }
  const item = document.querySelector(".view_core_item");
  const name = text(item?.querySelector("h2"));
  if (!name) return null;
  const fields = {};
  for (const field of all(".core_item_content__field", item)) {
    const label = text(field.querySelector("label"));
    const value = all(".value", field).map(text).join(" · ").replace(/ \?$/, "");
    if (label && value) fields[label] = value;
  }
  const pattern = {
    "@type": "HowTo",
    name,
    url: location.href,
    author: { "@type": "Person", name: text(item.querySelector(".pattern_author a")) },
    datePublished: fields.Published,
    description: item.querySelector(".notes")?.innerText.trim(),
    keywords: all(".tag_set .tag a", item).map(text),
    tool: fields["Needle size"] || fields["Hook size"],
    supply: [fields["Suggested yarn"], fields["Yarn weight"], fields.Yardage].filter(Boolean).join(" · "),
    additionalProperty: Object.entries(fields).map(([name, value]) => ({
      "@type": "PropertyValue",
      name,
      value,
    })),
    image: [],
    encoding: [],
  };
  const photos = all(".photo_gallery__photo img").map(
    (img) => img.srcset.split(",").at(-1).trim().split(/\s+/)[0] || img.src
  );
  const links = all(".downloadable a[href], .link a[href], .notes a[href], #pattern_buy_box a[href]");
  const free = all(".downloadable a[href]", item).find(
    (a) => /free/i.test(text(a)) && a.hostname !== location.hostname
  );
  const errata = links.filter((a) => /errata|corrections/i.test(text(a))).map((a) => a.href);
  // The free-download link opens a read-only dialog. Fetch the same document
  // without clicking on the shared tab or activating purchase/library controls.
  const id = item
    .querySelector('[onclick*="freePattern("]')
    ?.getAttribute("onclick")
    ?.match(/freePattern\((\d+)\)/)?.[1];
  if (id) {
    const response = await fetch("/patterns/library/" + id + "/free");
    if (!response.ok) throw new Error("Ravelry download dialog returned " + response.status);
    const template = document.createElement("template");
    template.innerHTML = await response.text();
    links.push(...all("#buy_popup a[href]", template.content));
  }
  const pdfs = links
    .filter((a) => URL.canParse(a.getAttribute("href"), location.href))
    .map((a) => new URL(a.getAttribute("href"), location.href))
    .filter(
      (url) =>
        /\.pdf$/i.test(url.pathname) ||
        (url.pathname.startsWith("/dl/") && /\.pdf$/i.test(url.searchParams.get("filename")))
    )
    .map((url) => url.href);
  return { pattern, photos, pdfs, free: free?.href, errata };
}

function instructions() {
  const article =
    document.querySelector(".entry-content, .post-content, [itemprop=articleBody]") ||
    document.querySelector("article, main, [role=main]");
  if (!article) return null;
  const photos = Array.from(article.querySelectorAll("img"), (img) => {
    const src = img.dataset.src || img.currentSrc || img.src;
    return src && URL.canParse(src, location.href) ? new URL(src, location.href).href : "";
  });
  return { text: article.innerText.trim(), photos };
}

async function main() {
  if (!config.RAVELRY_ENABLED) return emitArchiveResultRecord("skipped", "RAVELRY_ENABLED=False");
  const { url, depth } = parseArgs();
  if (!(readNavigatedUrls(chromeSessionDir) || [url]).some(matches))
    return emitArchiveResultRecord("noresults", "No Ravelry pattern URL");
  const timeoutMs = config.TIMEOUT * 1000;
  const deadline = Date.now() + timeoutMs;
  const { browser, page } = await connectToPage({
    chromeSessionDir,
    timeoutMs,
    waitForNavigationComplete: true,
  });
  let staging, exportPage, designer;
  let stopped = false;
  onShutdown(() => {
    stopped = true;
    browser.disconnect();
  });
  function remaining() {
    if (stopped || Date.now() >= deadline) throw new Error("Ravelry capture interrupted");
    return deadline - Date.now();
  }
  const discover = (url, title) =>
    emitSnapshotRecord({ url, title, depth: Number(depth || 0) + 1, plugin: "ravelry" });
  try {
    const realm = page.mainFrame().isolatedRealm();
    const data = matches(page.url()) && (await realm.evaluate(extract));
    if (!data) return emitArchiveResultRecord("noresults", "No Ravelry pattern");
    let records;
    if (data.library) {
      records = data.library.filter((entry) => matches(entry.url));
      if (!records.length) return emitArchiveResultRecord("noresults", "No library patterns");
      for (const entry of records) discover(entry.url, entry.name);
      if (matches(data.next)) discover(data.next);
    } else {
      const { pattern, photos, pdfs, free, errata } = data;
      records = [pattern];
      // Ravelry allows these as navigations, but its document CSP blocks
      // signed PDF redirects and designer websites as subresources. Own the
      // download target via Chrome's export lease, leaving the listing untouched.
      exportPage = await openExportPage({ page, chromeSessionDir, timeoutMs: remaining() });
      const cdpSession = await exportPage.createCDPSession();
      const downloads = [];
      staging = fs.mkdtempSync(path.join(config.TMP_DIR || os.tmpdir(), "ravelry-"));
      async function download(url, maxBytes) {
        const filePath = path.join(staging, randomUUID());
        const { headers } = await downloadBrowserResource({
          cdpSession,
          url,
          outputPath: filePath,
          timeoutMs: remaining(),
          maxBytes,
        });
        const type = String(headers["content-type"] || headers["Content-Type"] || "")
          .split(";")[0]
          .toLowerCase();
        return { filePath, type };
      }
      const seen = new Set();
      for (const url of [...pdfs, free, ...errata]) {
        if (!url?.startsWith("https://") || seen.has(url)) continue;
        seen.add(url);
        if (url === free || errata.includes(url)) discover(url, pattern.name);
        if (!pdfs.includes(url)) {
          // The listing can outlive the designer's website. Retain its data
          // and source URL even when the linked instructions have gone away.
          designer ??= await openExportPage({
            page,
            chromeSessionDir,
            timeoutMs: remaining(),
            isolateStorage: true,
          });
          const response = await designer
            .goto(url, { waitUntil: "domcontentloaded", timeout: remaining() })
            .catch((error) => {
              if (stopped) throw error;
              console.error("Ravelry designer page:", error.message);
            });
          const article =
            response?.ok() && (await designer.mainFrame().isolatedRealm().evaluate(instructions));
          if (article?.text) {
            const filename = errata.includes(url) ? "errata.txt" : "pattern.txt";
            fs.mkdirSync(output, { recursive: true });
            writeFileAtomic(path.join(output, filename), article.text);
            pattern.encoding.push({
              "@type": "MediaObject",
              contentUrl: filename,
              encodingFormat: "text/plain",
              url,
            });
            photos.push(...article.photos);
          } else console.error("No pattern instructions at", url, response?.status());
        } else {
          const { filePath } = await download(url, 64 * 1024 * 1024);
          const file = fs.openSync(filePath, "r");
          const prefix = Buffer.alloc(5);
          try {
            fs.readSync(file, prefix);
          } finally {
            fs.closeSync(file);
          }
          if (prefix.toString() !== "%PDF-") throw new Error("Invalid pattern PDF");
          const name = new URL(url).searchParams.get("filename") || path.basename(new URL(url).pathname);
          const label = name.replace(/[^a-z0-9._ -]/gi, "_");
          downloads.push({ filePath, suggestedFilename: /\.pdf$/i.test(label) ? label : "pattern.pdf" });
        }
      }
      // A deleted photo shouldn't make the remaining pattern unusable.
      for (const url of new Set(photos)) {
        if (!url.startsWith("https://") || downloads.length >= 60) continue;
        try {
          const { filePath, type } = await download(url, 16 * 1024 * 1024);
          const extension = /^image\/(jpeg|png|webp|gif|avif)$/.exec(type)?.[1];
          if (extension)
            downloads.push({
              filePath,
              suggestedFilename: "photo-" + (downloads.length + 1) + "." + extension,
            });
        } catch (error) {
          if (stopped) throw error;
          console.error("Ravelry photo:", error.message);
        }
      }
      if (downloads.length) {
        const manifest = await saveDownloads(output, pattern.name, downloads, { timeoutMs: remaining() });
        for (const file of manifest.files) {
          if (file.format === "pdf")
            pattern.encoding.push({
              "@type": "MediaObject",
              contentUrl: file.path,
              encodingFormat: "application/pdf",
            });
          else pattern.image.push(file.path);
        }
      }
      if (free) pattern.isBasedOn = free;
    }
    fs.mkdirSync(output, { recursive: true });
    writeFileAtomic(
      path.join(output, "ravelry.ldjson"),
      records.map((record) => JSON.stringify({ "@context": "https://schema.org", ...record })).join("\n") +
        "\n"
    );
    emitArchiveResultRecord("succeeded", "ravelry/ravelry.ldjson");
  } finally {
    for (const tab of [designer, exportPage]) {
      if (tab)
        await closeExportPage({ page: tab, chromeSessionDir }).catch((error) => console.error(error.message));
    }
    browser.disconnect();
    if (staging) fs.rmSync(staging, { recursive: true, force: true });
  }
}

main().catch((error) => {
  console.error(error.message);
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
