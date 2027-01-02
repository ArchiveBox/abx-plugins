#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
const fs = require("node:fs");
const path = require("node:path");
const { spawnSync } = require("node:child_process");
const { parseArgs, loadConfig, emitArchiveResultRecord, hasFailedSourceNavigation } = require("../base/utils.js");
const chrome = require("../chrome/chrome_utils.js");
const config = loadConfig();
const root = path.resolve(config.SNAP_DIR || ".");
const output = path.join(root, "ebooks");
const chromeSessionDir = path.join(root, "chrome");

// Run in Chrome's isolated realm. Restrict discovery to actual resources and
// download links. Never click checkout, lending, sign-in or verification UI.
function discover() {
  const candidates = new Map();
  const bookPage = document.querySelector('[itemtype$="/Book"],meta[property="og:type"][content="book"]');
  for (const el of document.querySelectorAll("a[href],area[href],link[href],[data-download-url],button[data-url],object[data],embed[src]")) {
    if (el.matches('[disabled],[aria-disabled="true"]')) continue;
    const rel = el.getAttribute("rel") || "";
    const acquisition = /https?:\/\/opds-spec\.org\/acquisition(?:\/open-access)?(?:\s|$)/i.test(rel);
    if (el.localName === "link" && !acquisition && !/\balternate\b/.test(rel)) continue;
    if (/\bpayment\b/i.test(rel)) continue;
    const raw = el.dataset?.downloadUrl || el.dataset?.url || el.getAttribute("href") || el.getAttribute("data") || el.getAttribute("src");
    if (!raw || raw.startsWith("#") || !URL.canParse(raw, document.baseURI)) continue;
    const url = new URL(raw, document.baseURI);
    if (!["https:", "http:", "blob:"].includes(url.protocol) || url.username || url.password) continue;
    url.hash = "";
    const label = [el.getAttribute("title"), el.getAttribute("aria-label"), el.textContent?.slice(0, 150)].join(" ").trim();
    if (/\b(?:buy|borrow|checkout|purchase|send to|sign in|log in)\b/i.test(label)) continue;
    const filename = el.getAttribute("download") || url.searchParams.get("filename") || url.searchParams.get("file") || url.pathname.split("/").pop();
    const type = el.getAttribute("type") || el.getAttribute("data-type") || "";
    candidates.set(url.href, {url: url.href, filename, type, label, book: !!bookPage || acquisition});
  }
  // A URL can be signed and extensionless. Keep credentials, cookies and
  // redirects in the browser and only use format evidence from this page.
  return [...candidates.values()].filter(item =>
    /epub|\.azw|\.mobi|\.fb[2z]|\.cbz|mobipocket|amazon.ebook|fictionbook|comicbook|\b(?:mobi|azw3?|fb2|cbz)\b/i.test([item.filename, item.label, item.type, item.url].join(" ")) ||
    /\.pdf$/i.test(item.filename) || (item.book && /pdf/i.test(item.type + item.label)));
}

function format({ url, filename, type, label, book }) {
  const mime = type?.split(";")[0].trim().toLowerCase();
  const link = url && new URL(url);
  const ext = [filename, link?.pathname].map(value => value?.toLowerCase().match(/\.(epub|mobi|azw3?|fb2|fbz|cbz|fb2\.zip)$/)?.[1]).find(Boolean);
  if (ext) return ext === "fb2.zip" ? "fbz" : ext;
  const known = {
    "application/epub+zip": "epub",
    "application/x-mobipocket-ebook": "mobi",
    "application/vnd.amazon.ebook": "azw3",
    "application/x-fictionbook+xml": "fb2",
    "application/x-zip-compressed-fb2": "fbz",
    "application/vnd.comicbook+zip": "cbz",
  };
  if (Object.hasOwn(known, mime)) return known[mime];
  if (book && (mime === "application/pdf" || /\.pdf$/i.test(filename))) return "pdf";
  const hint = link?.searchParams.get("format") || label || "";
  const token = hint.match(/\b(epub[23]?|mobi|azw3?|fb2|fbz|cbz)\b/i)?.[1].toLowerCase();
  if (token && (hint !== label || /\bdownload\b/i.test(label) || label.trim().toLowerCase() === token))
    return token.startsWith("epub") ? "epub" : token;
}

// Publishers often put print, tablet and reflowable editions together. Match
// the filename within that directory, never every PDF on a catalog page.
function editions(links) {
  const books = [];
  const pdfs = [];
  const titles = new Map();
  for (const link of links) {
    const kind = format(link);
    const [key] = link.url.split("?", 1);
    const directory = key.slice(0, key.lastIndexOf("/") + 1);
    const stem = link.filename.toLowerCase().replace(/\.(?:fb2\.zip|[^.]+)$/, "");
    if (kind === "pdf" || /\.pdf$/i.test(link.filename)) {
      pdfs.push({link, kind, key: directory + stem.replace(/[-_.](?:a[3456]|letter|tablet|print)$/, "")});
    } else if (kind) {
      const item = {...link, kind};
      books.push(item);
      if (stem && !titles.has(directory + stem)) titles.set(directory + stem, item);
    }
  }
  // Prefer the reflowable edition when selecting the file for the preview.
  for (const {link, kind, key} of pdfs) {
    const edition = titles.get(key);
    if (kind || edition) books.push({...link, kind: "pdf", edition});
  }
  return books;
}

async function main() {
  if (!config.EBOOKS_ENABLED) return emitArchiveResultRecord("skipped", "EBOOKS_ENABLED=False");
  const { url } = parseArgs();
  const items = [];
  // Reuse finished originals from Static File and document exports. These
  // are optional, untrusted inputs. The local reader validates each one.
  for (const directory of ["staticfile", "ao3/files", "googledocs/files"]) {
    const folder = path.join(root, directory);
    if (!fs.existsSync(folder)) continue;
    for (const file of fs.readdirSync(folder, {withFileTypes: true})) {
      if (!file.isFile()) continue;
      const kind = format({filename: file.name});
      const relative = directory + "/" + file.name;
      if (kind) items.push({path: relative, name: "../" + relative, kind, url});
    }
  }
  const timeoutMs = config.TIMEOUT * 1000 || 2147483647;
  const deadline = Date.now() + timeoutMs;
  let browser, staging;
  let stopped = false;
  process.once("SIGTERM", () => {
    stopped = true;
    browser?.disconnect();
  });
  try {
    let budget = config.EBOOKS_MAX_SIZE;
    let failed = 0;
    if (!items.length) {
      if (!fs.existsSync(path.join(chromeSessionDir, "navigation.json")) || hasFailedSourceNavigation(url, root))
        return emitArchiveResultRecord("noresults", "No settled page or ebook");
      const connection = await chrome.connectToPage({chromeSessionDir, timeoutMs, waitForNavigationComplete: true});
      browser = connection.browser;
      const {page, cdpSession} = connection;
      const links = await page.mainFrame().isolatedRealm().evaluate(discover);
      const direct = new URL(url);
      const primary = {url, filename: direct.pathname.split("/").pop()};
      if (format(primary) && !links.some(link => link.url === url)) links.unshift(primary);
      for (const link of editions(links)) {
        if (stopped || Date.now() >= deadline) throw new Error("Ebook capture interrupted");
        const {kind} = link;
        if (!budget) break;
        fs.mkdirSync(output, {recursive: true});
        staging ||= fs.mkdtempSync(path.join(output, ".ebooks-"));
        const file = path.join(staging, String(items.length));
        try {
          const {headers, status} = await chrome.downloadBrowserResource({
            cdpSession, url: link.url, outputPath: file, timeoutMs: deadline - Date.now(), maxBytes: budget,
          });
          const size = fs.statSync(file).size;
          const mime = headers["content-type"] || headers["Content-Type"] || "";
          if (status !== 200 || !size || /html/i.test(mime)) throw new Error("Expected an ebook download");
          budget -= size;
          const stem = link.filename.replace(/\..*$/, "").replace(/[^\p{L}\p{N}._-]+/gu, "-").slice(0, 52) || "book";
          const name = String(items.length + 1).padStart(3, "0") + "-" + stem + "." + kind;
          // Do not persist a signed acquisition URL. The catalog page is the
          // stable source and can supply a fresh URL on a later capture.
          link.saved = name;
          items.push({path: path.relative(root, file), name, kind, url, edition: link.edition?.saved});
        } catch (error) {
          failed++;
          // A transfer may already have exhausted the shared byte budget.
          // Count its partial file before attempting the next acquisition.
          if (fs.existsSync(file)) {
            budget = Math.max(0, budget - fs.statSync(file).size);
            fs.unlinkSync(file);
          }
          console.error("Ebook download:", error.message);
        }
      }
    }
    if (stopped) throw new Error("Ebook capture interrupted");
    if (!items.length) {
      if (failed) throw new Error("No ebook download completed");
      return emitArchiveResultRecord("noresults", "No ebooks");
    }
    fs.mkdirSync(output, {recursive: true});
    const result = spawnSync(path.join(__dirname, "books.py"), [], {
      cwd: output, input: JSON.stringify(items), encoding: "utf8", stdio: ["pipe", "pipe", "inherit"],
      timeout: Math.max(1, deadline - Date.now()), maxBuffer: 8 << 20,
    });
    if (result.status !== 0) throw result.error || new Error("Book metadata extraction failed");
    const records = JSON.parse(result.stdout);
    if (!records.length) throw new Error("No valid ebooks");
    const first = records[0].contentUrl;
    emitArchiveResultRecord("succeeded", first.startsWith("../") ? "books.ldjson" : first, {output_json: {"@graph": records}});
  } finally {
    browser?.disconnect();
    if (staging) fs.rmSync(staging, {recursive: true, force: true});
  }
}
main().catch(error => {
  console.error(error.message);
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
