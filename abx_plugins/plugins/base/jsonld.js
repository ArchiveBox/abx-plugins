// Provider hooks share Chrome's settled page and reference existing JSON-LD
// blocks instead of storing a second copy in each result.
const fs = require("fs");
const path = require("path");
const {
  parseArgs,
  emitArchiveResultRecord,
  writeFileAtomic,
} = require("./utils.js");
const {
  connectToPage,
  readNavigatedUrls,
} = require("../chrome/chrome_utils.js");

function readJSON(file) {
  try {
    return JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (error) {
    if (error.code === "ENOENT" || error instanceof SyntaxError) return null;
    throw error;
  }
}

function structuredData(root) {
  const blocks = readJSON(path.join(root, "seo/jsonld.json"));
  if (!Array.isArray(blocks)) return [];
  const entries = [];
  function collect(node, pointer) {
    if (Array.isArray(node)) {
      node.forEach((item, i) => collect(item, pointer + "/" + i));
    } else if (node && typeof node === "object") {
      entries.push({ node, pointer });
      if (node["@graph"]) collect(node["@graph"], pointer + "/@graph");
    }
  }
  collect(blocks, "../seo/jsonld.json#");
  return entries;
}

async function capture(name, config, matches, extract) {
  const key = name.toUpperCase() + "_ENABLED";
  if (!config[key]) return emitArchiveResultRecord("skipped", key + "=False");
  const { url } = parseArgs();
  if (!url) throw new Error("Missing --url");
  const root = path.resolve(config.SNAP_DIR || ".");
  const chromeSessionDir = path.join(root, "chrome");
  // A short share link can resolve to a supported URL. Avoid opening CDP
  // for unrelated snapshots, and always recheck the actual target after navigation.
  const urls = readNavigatedUrls(chromeSessionDir) || [url];
  const supported = (value) =>
    URL.canParse(value) &&
    new URL(value).protocol === "https:" &&
    matches(new URL(value));
  if (!urls.some(supported))
    return emitArchiveResultRecord("noresults", "No matching " + name + " URL");
  const { browser, page } = await connectToPage({
    chromeSessionDir,
    timeoutMs: config.TIMEOUT * 1000,
    waitForNavigationComplete: true,
  });
  try {
    // Never point at another page's graph after a redirect or failed recapture.
    const seo = readJSON(path.join(root, "seo/seo.json"));
    const saved = seo?.url === page.url() ? seo : null;
    // Provider hooks compare the preferred Open Graph values with page text.
    for (const [key, value] of Object.entries(saved || {})) {
      if (Array.isArray(value)) saved[key] = value[0];
    }
    const result =
      supported(page.url()) &&
      (await extract(
        page,
        new URL(page.url()),
        saved ? structuredData(root) : [],
        saved,
      ));
    if (!result)
      return emitArchiveResultRecord(
        "noresults",
        "No saved " + name + " content",
      );
    const folder = path.join(root, name);
    fs.mkdirSync(folder, { recursive: true });
    const file = name + ".json";
    writeFileAtomic(
      path.join(folder, file),
      JSON.stringify({ "@context": "https://schema.org", ...result }, null, 2),
    );
    emitArchiveResultRecord("succeeded", file);
  } finally {
    await browser.disconnect();
  }
}

module.exports = { capture };
