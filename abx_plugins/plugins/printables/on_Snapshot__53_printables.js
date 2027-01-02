#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
const fs = require("node:fs");
const path = require("node:path");
const { pipeline } = require("node:stream/promises");
const {
  loadConfig, parseArgs, hasFailedSourceNavigation, emitArchiveResultRecord, writeFileAtomic,
} = require("../base/utils.js");
const chrome = require("../chrome/chrome_utils.js");
const { saveDownloads } = require("../base/downloads.js");

function modelId(value) {
  if (!URL.canParse(value)) return null;
  const { protocol, hostname, pathname } = new URL(value);
  if (protocol !== "https:" || !["printables.com", "www.printables.com"].includes(hostname)) return null;
  return pathname.match(/^\/(?:[a-z-]+\/)?model\/(\d+)(?:-|\/|$)/)?.[1];
}

// Printables publishes the model, project variants, printer settings and
// makes together. Use their public API so a /files or /comments URL still
// saves the designer's instructions even though that tab omits them.
const query = `query Print($id: ID!) {
  print(id: $id) {
    id name slug datePublished modified summary description
    user { publicUsername handle }
    license { name }
    images { filePath }
    tags { name }
    remixParents { url parentPrint { id slug name } }
    stls { id name fileSize folder note }
    gcodes { id name fileSize folder note material { name } printer { name } layerHeight }
    slas { id name fileSize folder note }
    otherFiles { id name fileSize folder note }
    comments(limit: 20) { id text author { publicUsername } images { filePath } }
  }
}`;

async function saveImages(output, model, comments, signal) {
  const images = [...model.images, ...comments.flatMap((c) => c.images || [])];
  for (const [index, image] of images.entries()) {
    if (signal.aborted) break;
    const { filePath } = image;
    if (!/^media\/(prints|comment_images)\/.+\.(jpe?g|png|webp|avif)$/i.test(filePath)) continue;
    const name = "image-" + (index + 1) + path.extname(filePath).toLowerCase();
    const file = path.join(output, name);
    const temp = file + "." + process.pid + ".tmp";
    try {
      // Never use a remote filename as a path or follow third-party links
      // embedded in user-supplied descriptions.
      const response = await fetch("https://media.printables.com/" + filePath, { signal, redirect: "error" });
      // Older make photos are served as binary/octet-stream. Validate the
      // saved bytes instead of throwing away valid images based on the MIME.
      if (!response.ok) {
        await response.body?.cancel();
        throw new Error("Invalid image response, HTTP " + response.status);
      }
      await pipeline(response.body, fs.createWriteStream(temp, { flags: "wx" }), { signal });
      const prefix = Buffer.alloc(12);
      const fd = fs.openSync(temp, "r");
      try {
        fs.readSync(fd, prefix);
      } finally {
        fs.closeSync(fd);
      }
      if (!/^(?:\xff\xd8\xff|\x89PNG\r\n|RIFF[\s\S]{4}WEBP|[\s\S]{4}ftypavi[fs])/.test(prefix.toString("latin1")))
        throw new Error("Invalid photo format");
      fs.renameSync(temp, file);
      image.contentUrl = name;
    } catch (error) {
      console.error("Printables image:", error.message);
    } finally {
      fs.rmSync(temp, { force: true });
    }
  }
}

async function saveFiles(output, config, chromeSessionDir, model, remaining, signal) {
  const { browser, page } = await chrome.connectToPage({
    chromeSessionDir, timeoutMs: remaining(), waitForNavigationComplete: true, networkEnabled: false,
  });
  let files;
  let downloads = [];
  const disconnect = () => browser.disconnect();
  signal.addEventListener("abort", disconnect, { once: true });
  try {
    signal.throwIfAborted();
    if (modelId(page.url()) !== model.id) return;
    // The file download requires browser authorization. Use the provider's
    // export control in an owned tab and never store temporary signed links.
    files = await chrome.openExportPage({ page, chromeSessionDir, timeoutMs: remaining() });
    await files.goto(model.url + "/files", { waitUntil: "networkidle2", timeout: remaining() });
    if (modelId(files.url()) !== model.id) return;
    const button = await files.mainFrame().isolatedRealm().evaluateHandle(() =>
      [...document.querySelectorAll("button, a, [role=button]")].find((el) =>
        !el.matches(":disabled, [aria-disabled=true]") && el.getClientRects().length &&
        /^(?:download\s+all\b|all\s*model\s*files\b)/i.test((el.innerText || el.getAttribute("aria-label") || "").trim()),
      ),
    );
    if (!button.asElement()) {
      console.error("Printables Download all unavailable");
      return;
    }
    downloads = await chrome.captureBrowserDownloads({
      browser, page: files, timeoutMs: remaining(),
      downloadPath: chrome.resolveChromeLaunchOptions(config).CHROME_DOWNLOADS_DIR,
      trigger: () => button.asElement().click(),
    });
    const manifest = await saveDownloads(output, model.name, downloads, {
      requireZip: true, timeoutMs: remaining(),
    });
    model.files = manifest.files;
  } finally {
    signal.removeEventListener("abort", disconnect);
    for (const item of downloads) fs.rmSync(item.filePath, { force: true });
    if (files) await chrome.closeExportPage({ page: files, chromeSessionDir });
    await browser.disconnect();
  }
}

async function main() {
  const config = loadConfig(null, { hydrateUserAgent: false });
  if (!config.PRINTABLES_ENABLED)
    return emitArchiveResultRecord("skipped", "PRINTABLES_ENABLED=False");
  const root = path.resolve(config.SNAP_DIR || ".");
  const chromeSessionDir = path.join(root, "chrome");
  const navigation = chrome.readNavigatedUrls(chromeSessionDir);
  const id = modelId(navigation?.at(-1)) || modelId(parseArgs().url);
  if (!id) return emitArchiveResultRecord("noresults", "No Printables model");
  const deadline = Date.now() + (config.TIMEOUT * 1000 || 2147483647);
  const remaining = () => {
    const ms = deadline - Date.now();
    if (ms <= 0) throw new Error("Printables capture deadline exceeded");
    return ms;
  };
  const stop = new AbortController();
  process.once("SIGTERM", () => stop.abort(new Error("Printables capture interrupted")));
  const signal = AbortSignal.any([stop.signal, AbortSignal.timeout(remaining())]);
  const response = await fetch("https://api.printables.com/graphql/", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ query, variables: { id } }), signal,
  });
  if (!response.ok) {
    await response.body?.cancel();
    throw new Error("Printables HTTP " + response.status);
  }
  const { data, errors } = await response.json();
  if (errors?.length && !data?.print) throw new Error(errors[0].message);
  if (!data?.print) return emitArchiveResultRecord("noresults", "No public Printables model");
  const { comments, ...model } = data.print;
  if (String(model.id) !== id || !model.name) throw new Error("Invalid Printables model");
  model.url = "https://www.printables.com/model/" + id + "-" + encodeURIComponent(model.slug);
  const output = path.join(root, "printables");
  fs.mkdirSync(output, { recursive: true });
  const rows = [model, ...comments];
  const publish = () => writeFileAtomic(path.join(output, "printables.ldjson"),
    rows.map((row) => JSON.stringify(row) + "\n").join(""));
  // Keep the exact HTML in the API record. Provide a plain text copy for
  // full-text searches on materials and layer changes when the page is unavailable.
  const text = [
    model.name, model.user?.publicUsername, model.url, model.license?.name, model.summary,
    model.description?.replace(/<(?:br\b[^>]*|\/(?:p|li|tr|h[1-6]))>/gi, "\n")
      .replace(/<[^>]*>/g, "").replaceAll("&nbsp;", " ").replaceAll("&amp;", "&"),
    ...[...model.stls, ...model.gcodes, ...model.slas, ...model.otherFiles].map((item) =>
      [item.name, item.note, item.printer?.name, item.material?.name].filter(Boolean).join(" · ")),
    ...comments.map((comment) => comment.text),
  ];
  writeFileAtomic(path.join(output, "instructions.txt"), text.filter(Boolean).join("\n") + "\n");
  // Keep the instructions and exact file inventory even if the site's
  // optional ZIP export needs sign-in, or media transfer gets interrupted.
  publish();
  await saveImages(output, model, comments, signal);
  publish();
  signal.throwIfAborted();
  if (navigation && !hasFailedSourceNavigation(navigation[0], root)) {
    await saveFiles(output, config, chromeSessionDir, model, remaining, signal);
    if (model.files) publish();
  }
  emitArchiveResultRecord("succeeded", "printables/printables.ldjson", {
    output_json: { name: model.name, author: model.user?.publicUsername, image: model.images[0]?.contentUrl },
  });
}

main().catch((error) => {
  console.error(error.message);
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
