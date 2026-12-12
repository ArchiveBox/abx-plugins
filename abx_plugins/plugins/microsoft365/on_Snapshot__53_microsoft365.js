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
  downloadBrowserResource,
  captureBrowserDownloads,
  resolveChromeLaunchOptions,
} = require("../chrome/chrome_utils.js");
const { saveDownloads } = require("../base/downloads.js");

// Keep enough post-click events to distinguish provider delivery from the
// native download collector without logging URLs, headers, or page data.
function traceSharePointDownload(page, exportOrigin, sharepointHost, trace) {
  const tracked = new WeakMap();
  const seenResponses = new WeakSet(), seenFailures = new WeakSet();
  const exportFrame = page.mainFrame();
  const usefulTypes = new Set(["document", "fetch", "xhr", "other"]);
  let sequence = 0;
  let reportedNavigation = false, reportedPopup = false, reportedPageError = false;
  const request = (event) => {
    const resource = event.resourceType();
    if (sequence >= 8 || !usefulTypes.has(resource) || tracked.has(event)) return;
    let url;
    try {
      url = new URL(event.url());
    } catch {
      return;
    }
    if (url.protocol !== "https:" && url.protocol !== "http:") return;
    const target = url.origin === exportOrigin ? "same-origin" :
      sharepointHost(url.hostname) ? "sharepoint" : "other";
    const frame = event.frame() === exportFrame ? "main" : "other";
    const id = ++sequence;
    tracked.set(event, id);
    trace("download-request", { id, resource, target, frame });
  };
  const response = (event) => {
    const source = event.request();
    const id = tracked.get(source);
    if (id !== undefined && !seenResponses.has(source)) {
      seenResponses.add(source);
      trace("download-response", { id, status: event.status() });
    }
    if (!reportedNavigation && source.isNavigationRequest() &&
        source.frame() === exportFrame && URL.canParse(event.url()) &&
        new URL(event.url()).origin === exportOrigin) {
      reportedNavigation = true;
      trace("download-navigation-response", { status: event.status() });
    }
  };
  const failed = (event) => {
    const id = tracked.get(event);
    if (id === undefined || seenFailures.has(event)) return;
    seenFailures.add(event);
    const error = event.failure()?.errorText;
    trace("download-request-failed", {
      id, error: /^net::ERR_[A-Z0-9_]{1,60}$/.test(error) ? error : "other",
    });
  };
  const popup = () => {
    if (reportedPopup) return;
    reportedPopup = true;
    trace("download-popup");
  };
  const pageError = () => {
    if (reportedPageError) return;
    reportedPageError = true;
    trace("download-page-error");
  };
  const listeners = { request, response, requestfailed: failed, popup, pageerror: pageError };
  for (const [name, callback] of Object.entries(listeners)) page.on(name, callback);
  return () => {
    for (const [name, callback] of Object.entries(listeners)) page.off(name, callback);
  };
}

async function main() {
  const config = loadConfig();
  const { url } = parseArgs();
  if (!url) throw new Error("Missing --url");
  if (!getEnvBool("MICROSOFT365_ENABLED", true)) {
    console.error("MICROSOFT365_ENABLED=False");
    return emitArchiveResultRecord("skipped", "MICROSOFT365_ENABLED=False");
  }
  const traceEnabled = process.env.ARCHIVEBOX_PROVIDER_CAPTURE_TRACE === "1";
  const timeoutMs = getEnvInt("MICROSOFT365_TIMEOUT", 120) * 1000;
  const startedAt = Date.now();
  const deadline = startedAt + timeoutMs;
  // The hook supervisor can stop us at the deadline before JS reports an
  // error, so leave the last started phase in the existing stderr log.
  const trace = (phase, extra = {}) => {
    if (traceEnabled) console.error("Microsoft365 export:", JSON.stringify({
      phase, elapsedMs: Date.now() - startedAt, ...extra,
    }));
  };
  const remaining = () => {
    const ms = deadline - Date.now();
    if (ms <= 0) throw new Error("Document download deadline exceeded");
    return ms;
  };
  const snapshotDir = path.resolve(config.SNAP_DIR || ".");
  const chromeSessionDir = path.join(snapshotDir, "chrome");
  const original = new URL(url);
  const sharepointHost = (host) => /(^|\.)sharepoint\.com$/.test(host);
  const sharepointCandidate = (value) =>
    value.protocol === "https:" &&
    sharepointHost(value.hostname) &&
    (/\/:([bwpx]):\//.test(value.pathname) ||
      (value.searchParams.get("p") === "true" &&
        /\.[a-z0-9]{1,12}$/i.test(value.searchParams.get("id") || "")));
  const officeSource = (value) => {
    const sourceURL = value.searchParams.get("src");
    if (
      value.protocol !== "https:" ||
      value.hostname !== "view.officeapps.live.com" ||
      !/^\/op\/(view|embed)\.aspx$/.test(value.pathname) ||
      !sourceURL ||
      !URL.canParse(sourceURL)
    )
      return null;
    const source = new URL(sourceURL);
    return /^https?:$/.test(source.protocol) &&
      !source.username &&
      !source.password &&
      /\.(docx?|xlsx?|pptx?)$/i.test(source.pathname)
      ? source
      : null;
  };
  const navigatedUrls = readNavigatedUrls(chromeSessionDir);
  if (
    navigatedUrls &&
    ![url, ...navigatedUrls].some((value) => {
      const candidate = new URL(value);
      return sharepointCandidate(candidate) || officeSource(candidate);
    })
  ) {
    console.error("Not a Microsoft365 document URL");
    return emitArchiveResultRecord(
      "noresults",
      "Not a Microsoft365 document URL",
    );
  }
  trace("connect");
  const { browser, page: sourcePage, cdpSession } = await connectToPage({
    chromeSessionDir,
    timeoutMs,
  });
  let page = sourcePage;
  let temporary;
  let downloads = [];
  let removeDownloadTrace;
  try {
    const attached = new URL(page.url());
    const initialDocument =
      sharepointCandidate(original) ||
      sharepointCandidate(attached) ||
      Boolean(officeSource(original) || officeSource(attached));
    if (!initialDocument) {
      console.error("Not a Microsoft365 document URL");
      return emitArchiveResultRecord(
        "noresults",
        "Not a Microsoft365 document URL",
      );
    }
    trace("source-navigation");
    await waitForNavigationComplete(chromeSessionDir, remaining());
    const current = new URL(page.url());
    const originalDocument =
      sharepointHost(original.hostname) &&
      /\/:([bwpx]):\//.test(original.pathname);
    const previewPath = current.searchParams.get("id") || "";
    const sharepoint =
      current.protocol === "https:" &&
      sharepointHost(current.hostname) &&
      (originalDocument ||
        /\/:([bwpx]):\//.test(current.pathname) ||
        (current.searchParams.get("p") === "true" &&
          /\.[a-z0-9]{1,12}$/i.test(previewPath)));
    if (sharepoint) {
      // Export controls must never modify the shared capture tab.
      trace("export-tab");
      page = await openExportPage({
        page: sourcePage,
        chromeSessionDir: path.join(snapshotDir, "chrome"),
        timeoutMs: remaining(),
      });
      trace("export-navigation");
      // SharePoint's preview URL drops the share token that the export tab needs.
      const response = await page.goto(originalDocument ? original.href : sourcePage.url(), {
        waitUntil: "domcontentloaded",
        timeout: remaining(),
      });
      if (traceEnabled) {
        const exportHost = new URL(page.url()).hostname;
        trace("download-collector", {
          status: response?.status() ?? null,
          destination: sharepointHost(exportHost) ? "sharepoint" :
            ["login.microsoftonline.com", "login.live.com"].includes(exportHost) ? "login" : "other",
        });
      }
      downloads = await captureBrowserDownloads({
        browser,
        page,
        timeoutMs: remaining(),
        downloadPath: resolveChromeLaunchOptions(config).CHROME_DOWNLOADS_DIR,
        trigger: async () => {
          trace("download-control");
          const button = await page.waitForSelector("#downloadCommand", {
            visible: true,
            timeout: remaining(),
          });
          // The input command can return even if another control received the click.
          const observedClick = traceEnabled
            ? await button.evaluateHandle((control) => {
              let target = "no-trusted-click";
              const record = (event) => {
                if (event.isTrusted && target === "no-trusted-click")
                  target = event.composedPath().includes(control) ? "download-control" : "other";
              };
              document.addEventListener("click", record, true);
              return () => {
                document.removeEventListener("click", record, true);
                return target;
              };
            }).catch(() => null)
            : null;
          if (traceEnabled) {
            removeDownloadTrace = traceSharePointDownload(
              page, new URL(page.url()).origin, sharepointHost, trace,
            );
          }
          trace("download-click");
          let clickTarget = "unavailable";
          try {
            await button.click();
          } finally {
            if (observedClick) {
              clickTarget = await observedClick.evaluate((read) => read()).catch(() => "unavailable");
              await observedClick.dispose().catch(() => {});
            }
          }
          trace("browser-download", { clickTarget });
        },
      });
      trace("save-download");
      await saveDownloads(
        path.join(snapshotDir, "microsoft365"),
        await page.title(),
        downloads,
        { timeoutMs: remaining() },
      );
      return emitArchiveResultRecord(
        "succeeded",
        "microsoft365/downloads.json",
      );
    }
    if (
      initialDocument &&
      ["login.microsoftonline.com", "login.live.com"].includes(current.hostname)
    ) {
      console.error("Persona must be logged in to microsoft.com");
      return emitArchiveResultRecord(
        "skipped",
        "Persona must be logged in to microsoft.com",
      );
    }
    if (originalDocument)
      throw new Error(
        "Microsoft365 document requires an authorized browser session or a supported native Download control",
      );
    if (
      current.protocol !== "https:" ||
      current.hostname !== "view.officeapps.live.com" ||
      !/^\/op\/(view|embed)\.aspx$/.test(current.pathname)
    ) {
      console.error("Not an Office web viewer document");
      return emitArchiveResultRecord(
        "noresults",
        "Not an Office web viewer document",
      );
    }
    const source = officeSource(current);
    if (!source) {
      console.error("Office viewer has no valid document source URL");
      return emitArchiveResultRecord(
        "noresults",
        "Office viewer has no valid document source URL",
      );
    }
    const filename = decodeURIComponent(source.pathname.split("/").pop());
    const extension = path.extname(filename).toLowerCase();
    if (
      ![".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt"].includes(extension)
    ) {
      console.error("Unsupported Office document format");
      return emitArchiveResultRecord(
        "noresults",
        "Unsupported Office document format",
      );
    }
    const output = path.join(snapshotDir, "microsoft365");
    await fs.promises.mkdir(output, { recursive: true });
    temporary = path.join(output, `.download-${process.pid}.tmp`);
    trace("office-source-download");
    const response = await downloadBrowserResource({
      cdpSession,
      url: source.href,
      outputPath: temporary,
      timeoutMs: remaining(),
    });
    const type =
      Object.entries(response.headers).find(
        ([key]) => key.toLowerCase() === "content-type",
      )?.[1] || "";
    const file = await fs.promises.open(temporary, "r");
    let header;
    try {
      header = Buffer.alloc(8);
      await file.read(header, 0, 8, 0);
    } finally {
      await file.close();
    }
    const modern = extension.endsWith("x");
    const signature = modern
      ? Buffer.from([0x50, 0x4b, 0x03, 0x04])
      : Buffer.from([0xd0, 0xcf, 0x11, 0xe0, 0xa1, 0xb1, 0x1a, 0xe1]);
    if (
      /html|json/i.test(type) ||
      !header.subarray(0, signature.length).equals(signature)
    )
      throw new Error("Office viewer source did not return an Office document");
    await saveDownloads(
      output,
      filename,
      [{ filePath: temporary, suggestedFilename: filename }],
      { timeoutMs: remaining() },
    );
    emitArchiveResultRecord("succeeded", "microsoft365/downloads.json");
  } finally {
    removeDownloadTrace?.();
    if (page !== sourcePage)
      await closeExportPage({
        page,
        chromeSessionDir: path.join(snapshotDir, "chrome"),
      });
    for (const { filePath } of downloads)
      await fs.promises.unlink(filePath).catch((error) => {
        if (error.code !== "ENOENT") console.error(error.message);
      });
    if (temporary)
      await fs.promises.unlink(temporary).catch((error) => {
        if (error.code !== "ENOENT") console.error(error.message);
      });
    await browser.disconnect();
  }
}
main().catch((error) => {
  console.error(error.message);
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
