const fs = require("fs");
const path = require("path");
const {
  parseArgs,
  emitArchiveResultRecord,
  writeFileAtomic,
} = require("../base/utils.js");
const {
  connectToPage,
  readNavigatedUrls,
  withTimeout,
} = require("../chrome/chrome_utils.js");

function readJSON(file) {
  try {
    const stat = fs.lstatSync(file);
    if (!stat.isFile() || stat.size > 8 * 1024 * 1024) return null;
    return JSON.parse(fs.readFileSync(file, "utf8"));
  } catch (error) {
    if (error.code || error instanceof SyntaxError) return null;
    throw error;
  }
}

function structuredData(root, url, canonical) {
  const blocks = readJSON(path.join(root, "jsonld/graph.jsonld"));
  if (!Array.isArray(blocks)) return [];
  const entries = [], unkeyed = [];
  function collect(node, pointer, depth = 0) {
    if (depth > 32) return;
    if (Array.isArray(node)) {
      node.forEach((item, i) => collect(item, pointer + "/" + i, depth + 1));
    } else if (node && typeof node === "object") {
      // Recommendations often have the same type as the page subject.
      // Keep original pointers and prefer an explicit permalink over an unnamed node.
      const main = node.mainEntityOfPage;
      const target = node.url || main?.["@id"] || main?.url || (typeof main === "string" && main) || node["@id"];
      if (!target) unkeyed.push({ node, pointer });
      else if (typeof target === "string" && URL.canParse(target, url)) {
        const link = new URL(target, url);
        // A shared URL may have a different canonical permalink in Open Graph.
        link.hash = "";
        if (link.href === canonical || (link.origin === url.origin && link.pathname === url.pathname && link.search === url.search))
          entries.push({ node, pointer });
      }
      if (node["@graph"]) collect(node["@graph"], pointer + "/@graph", depth + 1);
    }
  }
  collect(blocks, "../jsonld/graph.jsonld#");
  return entries.concat(unkeyed);
}

// Keep channel, pin and conversation records interchangeable outside the UI.
// Leave pointers into the page graph intact instead of duplicating its contents.
function normalizePosting(item, url) {
  if (Array.isArray(item["@graph"])) {
    item.url ??= url;
    for (const child of item["@graph"]) normalizePosting(child);
    return;
  }
  if (!["SocialMediaPosting", "Comment"].includes(item["@type"])) return;
  if (url) item.url ??= url;
  if (typeof item.author === "string" && item.author)
    item.author = { "@type": "Person", name: item.author };
  for (const counter of [item.interactionStatistic].flat()) {
    if (!counter || counter.userInteractionCount != null) continue;
    // Abbreviated counts (8.5M, 18K) are labels, not exact measurements.
    const label = counter.description?.trim();
    if (/^\d+$/.test(label)) counter.userInteractionCount = Number(label);
  }
  for (const reply of [item.comment].flat()) {
    if (!reply || typeof reply !== "object") continue;
    if (item.url) reply.parentItem ??= { "@id": item.url };
    normalizePosting(reply);
  }
}

async function capture(name, config, matches, extract, filenames = {}) {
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
  // Connecting and reading frames share the same hook budget. Disconnect
  // the browser in finally even when a widget never answers its CDP call.
  const timeoutMs = config.TIMEOUT * 1000;
  const deadline = performance.now() + timeoutMs;
  const { browser, page } = await connectToPage({
    chromeSessionDir,
    timeoutMs,
    waitForNavigationComplete: true,
  });
  try {
    // Never point at another page's graph after a redirect or failed recapture.
    const document = readJSON(path.join(root,"seo/Article.jsonld")) || readJSON(path.join(root,"seo/WebPage.jsonld"));
    const saved = document?.url === page.url() ? document : null;
    const current = new URL(page.url());
    const result =
      supported(current.href) &&
      (await withTimeout(
        () =>
          extract(
            page,
            current,
            urls.includes(current.href) ? structuredData(root, current, saved?.["@id"]) : [],
            saved,
          ),
        Math.max(1, deadline - performance.now()),
        "Timed out extracting " + name,
      ));
    if (!result)
      return emitArchiveResultRecord(
        "noresults",
        "No saved " + name + " content",
      );
    normalizePosting(result, page.url());
    const folder = path.join(root, name);
    fs.mkdirSync(folder, { recursive: true });
    const primary = readJSON(path.join(__dirname, "..", name, "config.json")).default_output_path;
    // Only use filenames declared by the plugin. A captured @type is untrusted.
    const kind = [result["@type"]].flat().find(type => Object.hasOwn(filenames, type));
    const file = kind ? filenames[kind] : primary;
    writeFileAtomic(
      path.join(folder, file),
      JSON.stringify({ "@context": "https://schema.org", ...result }, null, 2),
    );
    for (const other of [primary, ...Object.values(filenames)]) {
      if (other !== file) fs.rmSync(path.join(folder, other), {force:true});
    }
    emitArchiveResultRecord("succeeded", name + "/" + file);
  } finally {
    await browser.disconnect();
  }
}

module.exports = { capture };
