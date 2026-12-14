#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,./config.json:required_binaries node
// /// script
// ///
const fs = require("fs");
const path = require("path");
const {
  loadConfig,
  getEnvBool,
  getEnvInt,
  parseArgs,
  emitArchiveResultRecord,
} = require("../base/utils.js");
const {
  connectToPage,
  openExportPage,
  closeExportPage,
  waitForNavigationComplete,
  readNavigatedUrls,
  captureBrowserDownloads,
  resolveChromeLaunchOptions,
} = require("../chrome/chrome_utils.js");
const { saveDownloads } = require("../base/downloads.js");
const { navigation_file, scheme, domain, noresults } = require("./config.json").input_url_patterns.on_Snapshot__53_box;

async function main() {
  const config = loadConfig();
  const { url } = parseArgs();
  if (!url) throw new Error("Missing --url");
  if (!getEnvBool("BOX_ENABLED", true)) {
    console.error("BOX_ENABLED=False");
    return emitArchiveResultRecord("skipped", "BOX_ENABLED=False");
  }
  const traceEnabled = process.env.ARCHIVEBOX_PROVIDER_CAPTURE_TRACE === "1";
  const timeoutMs = getEnvInt("BOX_TIMEOUT", 120) * 1000;
  const deadline = Date.now() + timeoutMs;
  const remaining = () => {
    const ms = deadline - Date.now();
    if (ms <= 0) throw new Error("Provider download deadline exceeded");
    return ms;
  };
  const snapshotDir = path.resolve(config.SNAP_DIR || ".");
  const chromeSessionDir = path.join(snapshotDir, "chrome");
  const candidate = (value) =>
    value.protocol === scheme + ":" &&
    (value.hostname === domain || value.hostname.endsWith("." + domain)) &&
    /^\/s\/[\w-]+/.test(value.pathname);
  const navigatedUrls = readNavigatedUrls(path.dirname(path.join(snapshotDir, navigation_file)));
  if (
    navigatedUrls &&
    ![url, ...navigatedUrls].some((value) => candidate(new URL(value)))
  ) {
    console.error(noresults);
    return emitArchiveResultRecord("noresults", noresults);
  }
  const { browser, page: sourcePage } = await connectToPage({
    chromeSessionDir,
    timeoutMs,
  });
  let page = sourcePage;
  let downloads = [];
  try {
    if (!candidate(new URL(url)) && !candidate(new URL(page.url()))) {
      console.error(noresults);
      return emitArchiveResultRecord("noresults", noresults);
    }
    await waitForNavigationComplete(chromeSessionDir, remaining());
    const current = new URL(page.url());
    if (
      candidate(new URL(url)) &&
      /(^|\.)box\.com$/.test(current.hostname) &&
      /^\/login\/?$/.test(current.pathname)
    ) {
      console.error("Persona must be logged in to box.com");
      return emitArchiveResultRecord(
        "skipped",
        "Persona must be logged in to box.com",
      );
    }
    if (!candidate(current)) {
      console.error(noresults);
      return emitArchiveResultRecord("noresults", noresults);
    }
    // Export controls must never modify the shared capture tab.
    page = await openExportPage({
      page: sourcePage,
      chromeSessionDir: path.join(snapshotDir, "chrome"),
      timeoutMs: remaining(),
    });
    let pageErrorCount = 0;
    if (traceEnabled) page.on("pageerror", () => { pageErrorCount += 1; });
    await page.goto(sourcePage.url(), {
      waitUntil: "domcontentloaded",
      timeout: remaining(),
    });
    const title = await page.title();
    let folder = false;
    let triggerStarted = false;
    if (traceEnabled) {
      page.once("popup", () => {
        if (triggerStarted) console.error("Box Download opened a child tab");
      });
      let traceCount = 0;
      const log = (kind, req, detail = {}) => {
        if (!triggerStarted || traceCount >= 24) return;
        if (!["document", "xhr", "fetch", "other"].includes(req.resourceType())) return;
        traceCount += 1;
        console.error("Box download trace:", JSON.stringify({
          kind, method: req.method(), type: req.resourceType(), ...detail,
        }));
      };
      page.on("request", req => log("request", req));
      page.on("response", res => {
        const source = res.headers()["x-archivebox-proxy-cache"];
        log("response", res.request(), {
          status: res.status(),
          cache: /^(HIT|MISS|STALE|ERROR|BYPASS)$/i.test(source || "") ? source.toUpperCase() : undefined,
          browserCache: res.fromCache(),
          serviceWorker: res.fromServiceWorker(),
        });
      });
      page.on("requestfailed", req => {
        const error = req.failure()?.errorText || "";
        log("failed", req, { error: /^net::ERR_[A-Z0-9_]+$/.test(error) ? error : undefined });
      });
    }
    downloads = await captureBrowserDownloads({
      browser,
      page,
      timeoutMs: remaining(),
      downloadPath: resolveChromeLaunchOptions(config).CHROME_DOWNLOADS_DIR,
      trigger: async () => {
        console.error("Waiting for Box Download control");
        const button = await page.waitForSelector(
          'button[aria-label="Download"]',
          { visible: true, timeout: remaining() },
        );
        console.error("Box Download control ready:", JSON.stringify(await button.evaluate(
          element => ({ disabled: element.disabled, connected: element.isConnected }),
        )));
        folder = await page.evaluate(
          () =>
            window.Box?.postStreamData?.["/app-api/enduserapp/shared-item"]
              ?.itemType === "folder",
        );
        // A successful CDP click can still land on an overlay. Record only
        // booleans before checking for the provider's network/download events.
        const prepared = traceEnabled ? await button.evaluate(element => {
          const rect = element.getBoundingClientRect();
          const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
          const state = { hit: element.contains(hit), clicked: false, trusted: false };
          globalThis.__archiveBoxBoxDownloadClick = state;
          document.addEventListener("click", event => {
            state.clicked = event.composedPath().includes(element);
            state.trusted = event.isTrusted;
          }, { capture: true, once: true });
          return state.hit;
        }).catch(() => null) : null;
        triggerStarted = traceEnabled;
        await button.click();
        if (traceEnabled) {
          const delivery = await page.evaluate(() => {
            const state = globalThis.__archiveBoxBoxDownloadClick;
            return state ? { target: state.clicked === true, trusted: state.trusted === true } : null;
          }).catch(() => null);
          console.error("Box click delivery:", JSON.stringify({ hit: prepared, delivery, pageErrorCount }));
        }
        console.error("Box Download control clicked; waiting for browser download");
      },
    });
    await saveDownloads(path.join(snapshotDir, "box"), title, downloads, {
      requireZip: folder,
      timeoutMs: remaining(),
    });
    emitArchiveResultRecord("succeeded", "box/downloads.json");
  } finally {
    if (page !== sourcePage)
      await closeExportPage({
        page,
        chromeSessionDir: path.join(snapshotDir, "chrome"),
      });
    for (const { filePath } of downloads)
      await fs.promises.unlink(filePath).catch((error) => {
        if (error.code !== "ENOENT") console.error(error.message);
      });
    await browser.disconnect();
  }
}
main().catch((error) => {
  console.error(error.stack || error.message);
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
