#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const {
  loadConfig,
  parseArgs,
  writeFileAtomic,
  emitArchiveResultRecord,
  emitSnapshotRecord,
} = require("../base/utils.js");
const { saveDownloads } = require("../base/downloads.js");
const { connectToPage, readNavigatedUrls, downloadBrowserResource } = require("../chrome/chrome_utils.js");

const { captureShutdownSignals } = require("../base/daemon_lifecycle.js");
// Standalone, foreground hooks have no readiness phase. Remember shutdown
// during startup so a late CDP attach can't start a second round of downloads.
const onShutdown = captureShutdownSignals({ keepAlive: false });
const config = loadConfig();
const root = path.resolve(config.SNAP_DIR || ".");
const output = path.join(root, "ao3");
const chromeSessionDir = path.join(root, "chrome");

function matches(value) {
  if (!URL.canParse(value)) return false;
  const url = new URL(value);
  return (
    url.protocol === "https:" &&
    /(^|\.)archiveofourown\.org$/.test(url.hostname) &&
    /^\/(works\/\d+(?:\/chapters\/\d+)?|series\/\d+|(?:users\/[^/]+\/(?:pseuds\/[^/]+\/)?|collections\/[^/]+\/)?bookmarks(?:\/\d+)?)\/?$/.test(
      url.pathname
    )
  );
}

function extract(privateCapture) {
  const text = (el) => el?.textContent.trim().replace(/\s+/g, " ");
  const summary = (el) => {
    if (!el) return;
    // Preserve paragraph and line boundaries when AO3's markup has no
    // whitespace between paragraphs, including under the consent overlay.
    const copy = el.cloneNode(true);
    copy.querySelectorAll("br,p").forEach((node) => node.after("\n"));
    return copy.textContent.trim();
  };
  const all = (selector, scope = document) => Array.from(scope.querySelectorAll(selector));
  function authors(scope) {
    return all('[rel="author"]', scope).map((a) => ({ "@type": "Person", name: text(a), url: a.href }));
  }
  const id = location.pathname.match(/^\/works\/(\d+)/)?.[1];
  if (!id) {
    const works = [];
    for (const row of all("li.bookmark.blurb, li.work.blurb, #bookmark-show .bookmark")) {
      const a = row.querySelector('h4.heading a[href^="/works/"], h4.heading a[href^="/series/"]');
      if (!a) continue;
      const work = {
        "@type": a.pathname.startsWith("/series/") ? "BookSeries" : "Book",
        name: text(a),
        url: a.href,
        author: authors(row.querySelector("h4.heading")),
        description: summary(row.querySelector("blockquote.summary")),
        keywords: all(".tags a.tag", row)
          .filter((a) => !a.closest(".user.module"))
          .map(text),
        identifier: row.id,
        position: works.length + 1,
      };
      // Personal notes should never be copied into a public capture or into
      // discovery records (which are eligible for separate crawls).
      if (privateCapture) {
        const bookmark = row.querySelector(".user.module");
        if (bookmark)
          work.comment = {
            "@type": "Comment",
            text: text(bookmark.querySelector("blockquote")),
            keywords: all(".tags a", bookmark).map(text),
          };
      }
      works.push(work);
    }
    return { works, next: document.querySelector(".pagination li.next a")?.href };
  }
  const intro = document.querySelector("#workskin > .preface");
  const name = text(intro?.querySelector("h2.title"));
  if (!name) return null;
  const tags = (key) => all("dl.work.meta dd." + key + " a.tag").map(text);
  const stat = (key) => text(document.querySelector("dl.stats dd." + key));
  const work = {
    "@type": "Book",
    identifier: id,
    url: location.origin + "/works/" + id,
    name,
    author: authors(intro),
    description: summary(intro.querySelector(".summary blockquote")),
    contentRating: tags("rating").join(", "),
    contentWarning: tags("warning"),
    genre: tags("fandom"),
    character: tags("character"),
    keywords: tags("freeform"),
    about: tags("relationship"),
    isPartOf: all('dd.series a[href^="/series/"]').map((a) => ({
      "@type": "BookSeries",
      url: a.href,
      name: text(a),
      position: Number(text(a.parentElement)?.match(/Part (\d+)/)?.[1]) || undefined,
    })),
    datePublished: stat("published"),
    dateModified: stat("status"),
    inLanguage: text(document.querySelector("dd.language")),
    wordCount: Number(stat("words")?.replaceAll(",", "")),
    numberOfChapters: parseInt(stat("chapters"), 10),
    encoding: [],
    image: [],
  };
  // A chapter URL shows only one chapter. AO3's native exports contain
  // the entire work including end notes and the author's chapter sequence.
  const links = all("li.download a[href]").filter(
    (a) =>
      a.protocol === "https:" &&
      ["archiveofourown.org", "www.archiveofourown.org", "download.archiveofourown.org"].includes(
        a.hostname
      ) &&
      a.pathname.startsWith("/downloads/" + id + "/")
  );
  return {
    work,
    html: links.find((a) => a.pathname.endsWith(".html"))?.href,
    epub: links.find((a) => a.pathname.endsWith(".epub"))?.href,
  };
}

async function main() {
  if (!config.AO3_ENABLED) return emitArchiveResultRecord("skipped", "AO3_ENABLED=False");
  const { url, depth } = parseArgs();
  if (!(readNavigatedUrls(chromeSessionDir) || [url]).some(matches))
    return emitArchiveResultRecord("noresults", "No AO3 work, series or bookmarks URL");
  const timeoutMs = config.TIMEOUT * 1000;
  const deadline = Date.now() + timeoutMs;
  const { browser, page, cdpSession } = await connectToPage({
    chromeSessionDir,
    timeoutMs,
    waitForNavigationComplete: true,
  });
  let staging;
  let stopped = false;
  onShutdown(() => {
    stopped = true;
    browser.disconnect();
  });
  function remaining() {
    if (stopped || Date.now() >= deadline) throw new Error("AO3 capture interrupted");
    return deadline - Date.now();
  }
  try {
    const realm = page.mainFrame().isolatedRealm();
    const data =
      matches(page.url()) && (await realm.evaluate(extract, process.env.PERMISSIONS === "private"));
    if (!data) return emitArchiveResultRecord("noresults", "No AO3 work");
    let records;
    if (data.works) {
      records = data.works.filter((entry) => matches(entry.url));
      if (!records.length) return emitArchiveResultRecord("noresults", "No AO3 works");
      for (const entry of [...records, { url: data.next }]) {
        if (matches(entry.url))
          emitSnapshotRecord({
            url: entry.url,
            title: entry.name,
            depth: Number(depth || 0) + 1,
            plugin: "ao3",
          });
      }
    } else {
      const { work, html, epub } = data;
      records = [work];
      if (!html && !epub) return emitArchiveResultRecord("noresults", "No AO3 downloads");
      staging = fs.mkdtempSync(path.join(config.TMP_DIR || os.tmpdir(), "ao3-"));
      const downloads = [];
      async function download(url, name, maxBytes) {
        const filePath = path.join(staging, name);
        const { headers } = await downloadBrowserResource({
          cdpSession,
          url,
          outputPath: filePath,
          timeoutMs: remaining(),
          maxBytes,
        });
        return {
          filePath,
          type: String(headers["content-type"] || headers["Content-Type"] || "").split(";")[0],
        };
      }
      if (html) {
        const { filePath } = await download(html, "work.html", 32 * 1024 * 1024);
        // Parse the downloaded document inertly, outside the page's script
        // context. A sign-in or rate-limit page isn't a saved copy.
        const images = await realm.evaluate((source) => {
          const template = document.createElement("template");
          template.innerHTML = source;
          if (!template.content.querySelector("#chapters")) throw new Error("Invalid AO3 HTML export");
          return Array.from(template.content.querySelectorAll("img[src]"), (img) => img.getAttribute("src"));
        }, fs.readFileSync(filePath, "utf8"));
        downloads.push({ filePath, suggestedFilename: "work.html" });
        work.encoding.push({
          "@type": "MediaObject",
          contentUrl: "files/work.html",
          encodingFormat: "text/html",
        });
        for (const src of new Set(images)) {
          if (!src.startsWith("https://") || work.image.length >= 50) continue;
          try {
            const name = "image-" + (work.image.length + 1);
            const image = await download(src, name, 16 * 1024 * 1024);
            const ext = /^image\/(jpeg|png|gif|webp|avif)$/.exec(image.type)?.[1];
            if (!ext) continue;
            downloads.push({ filePath: image.filePath, suggestedFilename: name + "." + ext });
            work.image.push({ "@type": "ImageObject", url: src, contentUrl: "files/" + name + "." + ext });
          } catch (error) {
            if (stopped) throw error;
            console.error("AO3 illustration:", error.message);
          }
        }
      }
      if (epub) {
        const { filePath } = await download(epub, "work.epub", 128 * 1024 * 1024);
        const file = fs.openSync(filePath, "r");
        const prefix = Buffer.alloc(4);
        try {
          fs.readSync(file, prefix);
        } finally {
          fs.closeSync(file);
        }
        if (prefix.toString() !== "PK\x03\x04") throw new Error("Invalid AO3 EPUB export");
        downloads.push({ filePath, suggestedFilename: "work.epub" });
        work.encoding.push({
          "@type": "MediaObject",
          contentUrl: "files/work.epub",
          encodingFormat: "application/epub+zip",
        });
      }
      await saveDownloads(output, work.name, downloads, { timeoutMs: remaining() });
    }
    fs.mkdirSync(output, { recursive: true });
    writeFileAtomic(
      path.join(output, "ao3.ldjson"),
      records.map((record) => JSON.stringify({ "@context": "https://schema.org", ...record })).join("\n") +
        "\n"
    );
    emitArchiveResultRecord("succeeded", "ao3/ao3.ldjson");
  } finally {
    browser.disconnect();
    if (staging) fs.rmSync(staging, { recursive: true, force: true });
  }
}

main().catch((error) => {
  console.error(error.message);
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
