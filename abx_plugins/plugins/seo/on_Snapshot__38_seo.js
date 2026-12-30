#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
/**
 * Extract SEO metadata from a URL.
 *
 * Extracts all <meta> tags including:
 * - og:* (Open Graph)
 * - description, keywords, author
 * - Any other meta tags
 *
 * Usage: on_Snapshot__38_seo.js --url=<url>
 * Output: seo/seo.json plus optional embeds.json and WebPage.jsonld or Article.jsonld.
 *
 * Environment variables:
 *     SAVE_SEO: Enable SEO extraction (default: true)
 */

const fs = require("fs");
const path = require("path");
const { pipeline } = require("node:stream/promises");

// Import generic helpers from base/utils.js
const {
  ensureNodeModuleResolution,
  loadConfig,
  writeFileAtomic,
  parseArgs,
  emitArchiveResultRecord,
  isNonHtmlDocument,
} = require("../base/utils.js");
const { hasStaticFileOutput } = require("../staticfile/utils.js");
ensureNodeModuleResolution(module);

// Import chrome-specific utilities from chrome_utils.js
const { connectToPage } = require("../chrome/chrome_utils.js");

// Extractor metadata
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
async function extractSeo() {
  // Output directory is current directory (hook already runs in output dir)
  const outputPath = path.join(OUTPUT_DIR, OUTPUT_FILE);
  const timeout = hookConfig.SEO_TIMEOUT * 1000;
  const deadline = Date.now() + timeout;
  let browser = null;

  try {
    // Connect to existing Chrome session and get target page
    const connection = await connectToPage({
      networkEnabled: false,
      chromeSessionDir: CHROME_SESSION_DIR,
      timeoutMs: timeout,
      waitForNavigationComplete: true,
      postLoadDelayMs: 200,
    });
    browser = connection.browser;
    const page = connection.page;
    console.error("extracting seo metadata...");

    // Extract all meta tags
    const { seoData, embeds } = await page.evaluate(() => {
      const metaTags = Array.from(document.querySelectorAll("meta"));
      const seo = {
        url: window.location.href,
        title: document.title.trim().slice(0, 4096),
      };

      // Open Graph gives the first tag precedence. Keep single values scalar
      // for existing readers and only use arrays for repeated properties.
      metaTags.forEach((tag) => {
        // Get the key (name or property attribute)
        const property = tag.getAttribute("property") || "";
        const key = /^og:/i.test(property) ? property : tag.getAttribute("name") || property;
        const content = tag.getAttribute("content") || "";

        if (key && content) {
          // Keep the HTML byline separate from a profile URL, and never
          // let named meta tags overwrite the page title or structured data.
          if (["title", "url", "@graph", "__proto__"].includes(key.toLowerCase())) return;
          const name = /^(?:(og|article|video|music|profile|book):|author$)/i.test(key)
            ? key.toLowerCase() : key;
          if (name.includes(":") && Object.hasOwn(seo, name)) {
            if (!Array.isArray(seo[name])) seo[name] = [seo[name]];
            seo[name].push(content);
          } else {
            seo[name] = content;
          }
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

      // Only the publisher's page or article describes this URL. Ignore
      // unrelated products, organizations, breadcrumbs and linked articles.
      let page, unkeyed;
      for (const script of document.querySelectorAll('script[type="application/ld+json"]')) {
        if (script.textContent.length > 262144) continue;
        let value;
        try { value = JSON.parse(script.textContent); } catch { continue; }
        for (const node of [value].flat().flatMap(item => item?.["@graph"] || item)) {
          if (!node || ![node["@type"]].flat().some(type => /^(?:https?:\/\/schema.org\/)?(?:WebPage|Article|NewsArticle|TechArticle|BlogPosting)$/.test(type))) continue;
          const main = node.mainEntityOfPage;
          const target = node.url || (typeof main === "string" ? main : main?.["@id"] || main?.url) || node["@id"];
          if (target) {
            try {
              const url = new URL(target, location.href);
              if (url.origin !== location.origin || url.pathname !== location.pathname || url.search !== location.search) continue;
            } catch { continue; }
            page ||= node;
          } else {
            unkeyed ||= node;
          }
        }
      }
      page ||= unkeyed;
      if (page) {
        const author = [page.author].flat()[0];
        const image = [page.image || page.primaryImageOfPage].flat()[0];
        const text = value => typeof value === "string" ? value.trim().slice(0, 4096) : undefined;
        seo["@graph"] = [{
          "@type": page["@type"], name: text(page.name), headline: text(page.headline),
          description: text(page.description), url: text(page.url), datePublished: text(page.datePublished),
          author: text(author?.name || author), image: text(image?.url || image?.contentUrl || image),
        }];
      }

      // A discovery link describes a remote resource. Preserve the advertised
      // media type without contacting the provider or executing its embed.
      const embeds = [];
      const seen = new Set();
      for (const element of document.querySelectorAll(
        'link[type="application/json+oembed"], link[type="text/xml+oembed"], iframe[src], video[src], audio[src], source[src], blockquote[cite]',
      )) {
        const url = element.href || element.src || element.cite;
        if (!/^https?:/i.test(url) || seen.has(url) || url.length > 8192) continue;
        seen.add(url);
        embeds.push({url, title: element.title.slice(0, 512), type: element.type || element.localName});
        if (embeds.length >= 100) break;
      }
      return {seoData: seo, embeds};
    });

    // Archive the social preview image even when it is not displayed in the page.
    const imageTypes = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif", "image/avif": "avif", "image/svg+xml": "svg", "image/x-icon": "ico", "image/vnd.microsoft.icon": "ico"};
    const pageData = seoData["@graph"]?.[0] || {};
    const imageURLs = [...new Set([seoData["og:image:secure_url"], seoData["og:image"], seoData["og:image:url"], seoData.image, pageData.image].flat().filter(Boolean))];
    let cover;
    // All candidates share the image budget. A list of unreachable images
    // should not consume a separate timeout per URL and lose the metadata.
    const signal = AbortSignal.timeout(Math.max(0, Math.min(deadline - Date.now(), 10000)));
    for (const candidate of imageURLs) {
      if (signal.aborted) break;
      try {
        const imageURL = new URL(candidate, seoData.url);
        if (!["http:", "https:"].includes(imageURL.protocol)) continue;
        const response = await fetch(imageURL, {signal});
        const extension = imageTypes[(response.headers.get("content-type") || "").split(";")[0].trim().toLowerCase()];
        if (!response.ok || !extension) { await response.body?.cancel(); continue; }
        if (!response.body) continue;
        const filename = "featured-image." + extension;
        const temporary = path.join(OUTPUT_DIR, `.${filename}.${process.pid}.tmp`);
        try {
          await pipeline(response.body, fs.createWriteStream(temporary), { signal });
          if (!fs.statSync(temporary).size) continue;
          fs.renameSync(temporary, path.join(OUTPUT_DIR, filename));
        } finally {
          fs.rmSync(temporary, { force: true });
        }
        cover = {"@type":"ImageObject",url:imageURL.href,contentUrl:filename};
        break;
      } catch (error) {
        console.warn(`Could not archive featured image: ${error.message}`);
      }
    }

    // On recapture, remove absent optional outputs so the next hook cannot
    // read stale data from an earlier version of this page.
    const embedFile = path.join(OUTPUT_DIR, "embeds.json");
    if (embeds.length) writeFileAtomic(embedFile, JSON.stringify(embeds, null, 2));
    else fs.rmSync(embedFile, {force: true});

    const first = key => [seoData[key]].flat()[0];
    // Retain the raw tags for the SEO inspector. Other plugins can read a
    // complete document even when the publisher only provided a title.
    const name = first("og:title") || pageData.headline || pageData.name || seoData.title;
    const article = first("og:type") === "article";
    const postFile = path.join(OUTPUT_DIR, article ? "Article.jsonld" : "WebPage.jsonld");
    const authors = [first("article:author"), pageData.author, first("author"), first("citation_author")].filter(Boolean);
    const author = authors.find(value => !/^(?:https?:|\/\/)/i.test(value)) || authors[0];
    const site = first("og:site_name");
    const date = first("article:published_time") || pageData.datePublished || first("datePublished") || first("pubdate") || first("citation_publication_date") || first("date");
    writeFileAtomic(postFile, JSON.stringify({
      "@context": "https://schema.org", "@type": article ? "Article" : "WebPage",
      "@id":first("og:url") || seoData.canonical || seoData.url,
      url:seoData.url, name, headline:article ? name : undefined,
      description:first("og:description") || first("description"), inLanguage:seoData.language,
      datePublished:date?.replace(/^(\d{4})\/(\d\d)\/(\d\d)/,"$1-$2-$3"),
      author:author ? {"@type":"Person",...(/^https?:/.test(author) ? {url:author} : {name:author})} : undefined,
      publisher:site ? {"@type":"Organization",name:site} : undefined,
      image:cover || imageURLs[0], relatedLink:first("og:see_also"),
      associatedMedia:embeds.map(embed=>({"@type":"MediaObject",embedUrl:embed.url,name:embed.title||undefined})),
    }));
    writeFileAtomic(outputPath, JSON.stringify(seoData, null, 2));

    for (const name of fs.readdirSync(OUTPUT_DIR)) {
      if (name !== cover?.contentUrl && /^featured-image\.[a-z0-9]+$/i.test(name)) fs.unlinkSync(path.join(OUTPUT_DIR, name));
    }
    // A recapture may change the page type. Leave only the current record.
    fs.rmSync(path.join(OUTPUT_DIR, article ? "WebPage.jsonld" : "Article.jsonld"), {force:true});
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

  let status = "failed";
  let output = null;
  let error = "";

  try {
    // Check if enabled
    if (!hookConfig.SEO_ENABLED) {
      console.error("Skipping SEO (SEO_ENABLED=False)");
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

    const result = await extractSeo();

    if (result.success) {
      status = "succeeded";
      output = result.output;
      const metaCount = Object.keys(result.seoData).length - 2; // Subtract url and title
      console.error(`SEO metadata extracted: ${metaCount} meta tags`);
    } else {
      error = result.error;
      status = "failed";
    }
  } catch (e) {
    error = `${e.name}: ${e.message}`;
    status = "failed";
  }


  if (error) console.error(`ERROR: ${error}`);

  emitArchiveResultRecord(status, output || error || "");

  process.exit(status === "succeeded" ? 0 : 1);
}

main().catch((e) => {
  console.error(`Fatal error: ${e.message}`);
  process.exit(1);
});
