#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,./config.json:required_binaries node
// /// script
// ///
/**
 * Extract SEO metadata from a URL.
 *
 * Extracts all <meta> tags including:
 * - og:* (Open Graph)
 * - twitter:*
 * - description, keywords, author
 * - Any other meta tags
 *
 * Usage: on_Snapshot__38_seo.js --url=<url>
 * Output: Writes seo/seo.json
 *
 * Environment variables:
 *     SAVE_SEO: Enable SEO extraction (default: true)
 */

const fs = require("fs");
const path = require("path");

// Import generic helpers from base/utils.js
const {
  ensureNodeModuleResolution,
  getEnvBool,
  getEnvInt,
  loadConfig,
  writeFileAtomic,
  parseArgs,
  emitArchiveResultRecord,
  hasStaticFileOutput,
  isNonHtmlDocument,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);

// Import chrome-specific utilities from chrome_utils.js
const { connectToPage } = require("../chrome/chrome_utils.js");

// Extractor metadata
const PLUGIN_NAME = "seo";
const PLUGIN_DIR = path.basename(__dirname);
const hookConfig = loadConfig();
const SNAP_DIR = path.resolve((hookConfig.SNAP_DIR || ".").trim());
const OUTPUT_DIR = path.join(SNAP_DIR, PLUGIN_DIR);
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);
const OUTPUT_FILE = "seo.json";
const OUTPUT_PATH_STR = `${PLUGIN_DIR}/${OUTPUT_FILE}`;
const CHROME_SESSION_DIR = "../chrome";

// Extract SEO metadata
async function extractSeo(url) {
  // Output directory is current directory (hook already runs in output dir)
  const outputPath = path.join(OUTPUT_DIR, OUTPUT_FILE);
  const timeout = getEnvInt("SEO_TIMEOUT", getEnvInt("TIMEOUT", 30)) * 1000;
  let browser = null;

  try {
    // Connect to existing Chrome session and get target page
    const connection = await connectToPage({
      chromeSessionDir: CHROME_SESSION_DIR,
      timeoutMs: timeout,
      waitForNavigationComplete: true,
      postLoadDelayMs: 200,
    });
    browser = connection.browser;
    const page = connection.page;
    console.log("extracting seo metadata...");

    // Extract all meta tags
    const { seoData, social } = await page.evaluate(() => {
      const metaTags = Array.from(document.querySelectorAll("meta"));
      const seo = {
        url: window.location.href,
        title: document.title || "",
      };

      const social = {};
      const repeated = Object.create(null);
      // Keep scalar keys for existing consumers. Preserve earlier values of
      // repeated social tags in document order, including image attributes.
      metaTags.forEach((tag) => {
        // Get the key (name or property attribute)
        const property = tag.getAttribute("property") || "";
        const key = /^og:/i.test(property) ? property : tag.getAttribute("name") || property;
        const content = tag.getAttribute("content") || "";

        if (key && content) {
          const name = /^(og|twitter|article|video|music|profile|book):/i.test(key)
            ? key.toLowerCase() : key;
          if (name.includes(":") && Object.hasOwn(seo, name) && seo[name] !== content) {
            (repeated[name] ??= []).push(seo[name]);
          }
          seo[name] = content;
        }
      });

      // Also get canonical URL if present
      const canonical = document.querySelector('link[rel="canonical"]');
      if (canonical) {
        seo.canonical = canonical.getAttribute("href");
      }

      // Get language
      const htmlLang = document.documentElement.lang;
      if (htmlLang) {
        seo.language = htmlLang;
      }

      if (Object.keys(repeated).length) social.repeated = repeated;

      // Keep structured data separate so large graphs never push the small
      // seo.json past the bounded reader used by snapshot link previews.
      let remaining = 2_000_000;
      for (const node of document.querySelectorAll('script[type="application/ld+json" i]')) {
        const text = node.textContent.trim();
        if (!text || text.length > remaining) continue;
        try {
          const graph = JSON.parse(text);
          (social.json_ld ??= []).push(graph);
          remaining -= text.length;
        } catch { /* One malformed block must not hide the following graphs. */ }
      }
      const embeds = new Set();
      for (const element of document.querySelectorAll(
        'link[type="application/json+oembed"], link[type="text/xml+oembed"], iframe[src], video[src], audio[src], source[src], blockquote[cite]',
      )) {
        const url = element.href || element.src || element.cite;
        if (!/^https?:/i.test(url) || embeds.has(url) || url.length > 8192) continue;
        embeds.add(url);
        (social.embeds ??= []).push({url, title: element.title.slice(0, 512), type: element.type || element.localName});
        if (social.embeds.length >= 100) break;
      }
      for (const item of document.querySelectorAll(
        '[itemtype$="/Comment"], [data-test-id="comment"], [data-test-id="comment-item"], .tgme_post_discussion .tgme_widget_message',
      )) {
        const text = item.innerText?.trim();
        if (text) (social.comments ??= []).push(text.slice(0, 8192));
        if (social.comments?.length >= 100) break;
      }
      return {seoData: seo, social};
    });

    // Cross-origin post widgets are missing from the parent's serialized DOM.
    // Keep only the visible post and links, never scripts or application state.
    for (const frame of page.frames()) {
      if (social.posts?.length >= 100) break;
      if (frame === page.mainFrame() || !/^https:\/\/t\.me\//i.test(frame.url())) continue;
      const posts = await frame.evaluate(() =>
        [...document.querySelectorAll(".tgme_widget_message[data-post]")].slice(0, 100).map(node => ({
          post: node.dataset.post,
          author: node.querySelector(".tgme_widget_message_owner_name")?.innerText,
          text: node.querySelector(".tgme_widget_message_text")?.innerText?.slice(0, 16384),
          date: node.querySelector("time")?.dateTime,
          views: node.querySelector(".tgme_widget_message_views")?.innerText,
          links: [...node.querySelectorAll(".tgme_widget_message_text a, .tgme_widget_message_link_preview")].slice(0, 20).map(a => ({url: a.href.slice(0, 4096), title: a.innerText.slice(0, 1024)})),
          comment: Boolean(node.closest(".tgme_post_discussion")),
        })),
      ).catch(() => []); // An optional widget may detach while the page settles.
      if (posts.length) {
        social.posts ??= [];
        social.posts.push(...posts.slice(0, 100 - social.posts.length));
      }
    }

    // Archive the social preview image even when it is not displayed in the page.
    for (const name of fs.readdirSync(OUTPUT_DIR)) {
      if (/^featured-image\.[a-z0-9]+$/i.test(name)) fs.unlinkSync(path.join(OUTPUT_DIR, name));
    }
    const imageTypes = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif", "image/avif": "avif", "image/svg+xml": "svg", "image/x-icon": "ico", "image/vnd.microsoft.icon": "ico"};
    const imageURLs = [...new Set([seoData["og:image:secure_url"], seoData["og:image"], seoData["og:image:url"], seoData["twitter:image"], seoData["twitter:image:src"], seoData.image].filter(Boolean))];
    for (const candidate of imageURLs) {
      try {
        const imageURL = new URL(candidate, seoData.url);
        if (!["http:", "https:"].includes(imageURL.protocol)) continue;
        const response = await fetch(imageURL, {signal: AbortSignal.timeout(Math.min(timeout, 10000))});
        const extension = imageTypes[(response.headers.get("content-type") || "").split(";")[0].trim().toLowerCase()];
        if (!response.ok || !extension) { await response.body?.cancel(); continue; }
        const bytes = Buffer.from(await response.arrayBuffer());
        if (!bytes.length) continue;
        fs.writeFileSync(path.join(OUTPUT_DIR, `featured-image.${extension}`), bytes);
        break;
      } catch (error) {
        console.warn(`Could not archive featured image: ${error.message}`);
      }
    }

    // Write output
    const extra = path.join(OUTPUT_DIR, "social.json");
    if (Object.keys(social).length) writeFileAtomic(extra, JSON.stringify(social));
    else fs.rmSync(extra, {force: true});
    writeFileAtomic(outputPath, JSON.stringify(seoData, null, 2));

    return { success: true, output: OUTPUT_PATH_STR, seoData };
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
    console.error("Usage: on_Snapshot__38_seo.js --url=<url>");
    process.exit(1);
  }

  const startTs = new Date();
  let status = "failed";
  let output = null;
  let error = "";

  try {
    // Check if enabled
    if (!getEnvBool("SEO_ENABLED", true)) {
      console.log("Skipping SEO (SEO_ENABLED=False)");
      emitArchiveResultRecord("skipped", "SEO_ENABLED=False");
      process.exit(0);
    }

    if (hasStaticFileOutput()) {
      console.error("Skipping seo - staticfile extractor already downloaded this");
      emitArchiveResultRecord("noresults", "staticfile already handled");
      process.exit(0);
    }
    if (isNonHtmlDocument()) {
      console.error("Browser document is not HTML");
      emitArchiveResultRecord("noresults", "Browser document is not HTML");
      process.exit(0);
    }

    const result = await extractSeo(url);

    if (result.success) {
      status = "succeeded";
      output = result.output;
      const metaCount = Object.keys(result.seoData).length - 2; // Subtract url and title
      console.log(`SEO metadata extracted: ${metaCount} meta tags`);
    } else {
      error = result.error;
      status = "failed";
    }
  } catch (e) {
    error = `${e.name}: ${e.message}`;
    status = "failed";
  }

  const endTs = new Date();

  if (error) console.error(`ERROR: ${error}`);

  emitArchiveResultRecord(status, output || error || "");

  process.exit(status === "succeeded" ? 0 : 1);
}

main().catch((e) => {
  console.error(`Fatal error: ${e.message}`);
  process.exit(1);
});
