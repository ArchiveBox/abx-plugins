#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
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

async function main() {
  const config = loadConfig();
  const { url } = parseArgs();
  if (!url) throw new Error("Missing --url");
  if (!getEnvBool("IWORK_ENABLED", true)) {
    console.error("IWORK_ENABLED=False");
    return emitArchiveResultRecord("skipped", "IWORK_ENABLED=False");
  }
  const timeoutMs = getEnvInt("IWORK_TIMEOUT", 120) * 1000;
  const deadline = Date.now() + timeoutMs;
  const remaining = () => {
    const ms = deadline - Date.now();
    if (ms <= 0) throw new Error("Document export deadline exceeded");
    return ms;
  };
  const snapshotDir = path.resolve(config.SNAP_DIR || ".");
  const chromeSessionDir = path.join(snapshotDir, "chrome");
  const candidate = (value) =>
    value.protocol === "https:" &&
    value.hostname === "www.icloud.com" &&
    /^\/(keynote|pages|numbers)\/[\w-]+\/?$/.test(value.pathname);
  const navigatedUrls = readNavigatedUrls(chromeSessionDir);
  if (
    navigatedUrls &&
    ![url, ...navigatedUrls].some((value) => candidate(new URL(value)))
  ) {
    console.error("Not a public iWork document");
    return emitArchiveResultRecord("noresults", "Not a public iWork document");
  }
  const { browser, page: sourcePage } = await connectToPage({
    chromeSessionDir,
    timeoutMs,
  });
  let page = sourcePage;
  let downloads = [];
  try {
    if (!candidate(new URL(url)) && !candidate(new URL(page.url()))) {
      console.error("Not a public iWork document");
      return emitArchiveResultRecord(
        "noresults",
        "Not a public iWork document",
      );
    }
    await waitForNavigationComplete(chromeSessionDir, remaining());
    const current = new URL(page.url());
    const documentMatch = current.pathname.match(
      /^\/(keynote|pages|numbers)\/[\w-]+\/?$/,
    );
    if (
      current.protocol !== "https:" ||
      current.hostname !== "www.icloud.com" ||
      !documentMatch
    ) {
      console.error("Not a public iWork document");
      return emitArchiveResultRecord(
        "noresults",
        "Not a public iWork document",
      );
    }
    // Export controls must never modify the shared capture tab.
    page = await openExportPage({
      page: sourcePage,
      chromeSessionDir: path.join(snapshotDir, "chrome"),
      timeoutMs: remaining(),
    });
    // Distinguish Apple's export queue from a missing download event. Never
    // log full request URLs or response bodies: they contain share credentials.
    page.on("response", async (response) => {
      const action = new URL(response.url()).pathname.split("/").pop();
      if (
        ![
          "export_shared_document",
          "check_shared_export_status",
          "download_shared_exported_document",
        ].includes(action)
      )
        return;
      // These booleans distinguish repeated cached polls from an upstream job
      // that stayed queued, without recording URLs, headers, or share metadata.
      const cache =
        process.env.CI === "true"
          ? ` proxy_hit=${response.headers()["x-archivebox-proxy-cache"] === "HIT"} browser_cache=${response.fromCache()} service_worker=${response.fromServiceWorker()}`
          : "";
      console.error(
        `iWork export response: ${action} HTTP ${response.status()} (${
          Date.now() - (deadline - timeoutMs)
        }ms)${cache}`,
      );
      if (action === "check_shared_export_status") {
        try {
          const body = await response.json();
          if (
            typeof body.job_status === "string" &&
            /^[A-Z_]+$/.test(body.job_status)
          )
            console.error("iWork export status:", body.job_status);
        } catch (error) {
          console.error("iWork export status unreadable:", error.name);
        }
      }
    });
    await page.goto(sourcePage.url(), {
      waitUntil: "domcontentloaded",
      timeout: remaining(),
    });
    const title = await page.title();
    const application =
      documentMatch[1][0].toUpperCase() + documentMatch[1].slice(1);
    const tools = `ui-button[title="View ${application} tools."]`;
    downloads = await captureBrowserDownloads({
      browser,
      page,
      timeoutMs: remaining(),
      downloadPath: resolveChromeLaunchOptions(config).CHROME_DOWNLOADS_DIR,
      trigger: async () => {
        // Observe before clicking: a rejected export never starts a download.
        const exportResponse = page.waitForResponse(
          (response) =>
            new URL(response.url()).pathname.endsWith(
              "/export_shared_document",
            ) && response.request().method() === "POST",
          { timeout: remaining() },
        );
        exportResponse.catch(() => {}); // UI failure closes the page below.
        let previous = "";
        const completed = [];
        while (true) {
          // Apple layers onboarding, participant panes, and export controls.
          // Wait for the actual topmost clickable control, not a hidden or
          // covered copy of a label left behind during a dialog transition.
          const handle = await page.waitForFunction(
            ({ previous, completed, tools }) => {
              const hit = (element) => {
                if (!element) return false;
                const rect = element.getBoundingClientRect();
                if (!rect.width || !rect.height) return false;
                const top = document.elementFromPoint(
                  rect.x + rect.width / 2,
                  rect.y + rect.height / 2,
                );
                return top && element.contains(top);
              };
              const candidates = [
                [
                  "intro",
                  document.querySelector(".iw-first-launch-continue-button"),
                ],
                ["guest", document.querySelector("#participant-name")],
                ...Array.from(
                  document.querySelectorAll("ui-alert-actions ui-button"),
                ).map((el) => [
                  el.textContent.trim() === "Continue" ? "collaboration" : "",
                  el,
                ]),
                ...Array.from(
                  document.querySelectorAll(
                    'ui-pane-backdrop[role="button"][aria-label="Close pane"]',
                  ),
                ).map((el) => [
                  document.body.innerText.includes("Current Participants")
                    ? "participants"
                    : "",
                  el,
                ]),
                ...Array.from(
                  document.querySelectorAll('ui-popup[role="dialog"] button'),
                ).map((el) => [
                  el.textContent.trim() === "PDF" ? "pdf" : "",
                  el,
                ]),
                ...Array.from(
                  document.querySelectorAll('ui-menu-item[role="menuitem"]'),
                ).map((el) => [
                  el.textContent.trim() === "Download a Copy…" ? "menu" : "",
                  el,
                ]),
                ["tools", document.querySelector(tools)],
              ];
              for (const [state, element] of candidates)
                if (
                  state &&
                  state !== previous &&
                  !completed.includes(state) &&
                  hit(element)
                )
                  return { state, element };
              return false;
            },
            // Background export tabs can paint at 1 Hz under Xvfb even when
            // focus/visibility are emulated. Hit testing needs no animation frame.
            { polling: 100, timeout: remaining() },
            { previous, completed, tools },
          );
          const state = await (await handle.getProperty("state")).jsonValue();
          const element = (await handle.getProperty("element")).asElement();
          // The shared deadline covers UI interaction and Apple's export queue.
          // Log before awaiting a click so a timeout identifies which was pending.
          console.error(
            `iWork export control: ${state} (${
              Date.now() - (deadline - timeoutMs)
            }ms)`,
          );
          if (state === "guest") {
            // The state gate already proved this input is visible and topmost.
            await element.type("ArchiveBox");
            const join = await page.waitForFunction(
              () => {
                const button = document.querySelector(
                  'ui-alert-actions ui-button[aria-disabled="false"]',
                );
                if (!button) return false;
                const bounds = button.getBoundingClientRect();
                const visibility = getComputedStyle(button).visibility;
                return visibility !== "hidden" &&
                  visibility !== "collapse" &&
                  bounds.width > 0 &&
                  bounds.height > 0
                  ? button
                  : false;
              },
              { polling: 100, timeout: remaining() },
            );
            try {
              await join.asElement().click();
            } finally {
              await join.dispose();
            }
          } else if (state === "intro") {
            await element.focus();
            await page.keyboard.press("Enter");
          } else {
            // Onboarding can cover a control between hit testing and native
            // input. A completed mouse command does not prove that PDF was
            // selected: observe which element received the trusted click.
            const activation = await element.evaluateHandle((element) => {
              const result = { clicked: false, listener: null };
              result.listener = (event) => {
                if (event.isTrusted)
                  result.clicked = element.contains(event.target);
              };
              document.addEventListener("click", result.listener, true);
              return result;
            });
            let clicked;
            try {
              // The state gate already proved a topmost visible point. Avoid
              // ElementHandle.click's IntersectionObserver wait: background
              // export tabs can deliver those observations only once a second.
              const { x, y } = await element.clickablePoint();
              await page.mouse.click(x, y);
            } finally {
              clicked = await activation.evaluate((result) => {
                document.removeEventListener("click", result.listener, true);
                return result.clicked;
              });
              await activation.dispose();
            }
            if (!clicked) {
              console.error(
                `iWork export control covered during click: ${state}`,
              );
              await handle.dispose();
              previous = "";
              continue;
            }
          }
          await handle.dispose();
          if (state === "pdf") {
            console.error(
              `iWork PDF export requested (${
                Date.now() - (deadline - timeoutMs)
              }ms)`,
            );
            const response = await exportResponse;
            if (!response.ok()) {
              // Share credentials may occur elsewhere in the error body.
              // Retain only symbolic/numeric error codes, never raw payloads.
              const body = await response.json().catch(() => ({}));
              const codes = Object.entries(body || {}).filter(
                ([key, value]) =>
                  /^(error_?code|code|reason|status)$/i.test(key) &&
                  /^(?:[A-Z][A-Z0-9_]{0,79}|\d{1,8})$/.test(String(value)),
              );
              throw new Error(
                `iWork export request failed: HTTP ${response.status()} ${JSON.stringify(Object.fromEntries(codes))}`,
              );
            }
            return;
          }
          if (
            ["intro", "guest", "collaboration", "participants"].includes(state)
          )
            completed.push(state);
          previous = state;
        }
      },
    });
    // A successful browser download can still contain an error page.
    for (const download of downloads) {
      const file = await fs.promises.open(download.filePath, "r");
      const { buffer, bytesRead } = await file
        .read(Buffer.alloc(5), 0, 5, 0)
        .finally(() => file.close());
      if (!buffer.subarray(0, bytesRead).equals(Buffer.from("%PDF-")))
        throw new Error("Invalid iWork PDF export");
    }
    await saveDownloads(path.join(snapshotDir, "iwork"), title, downloads, {
      timeoutMs: remaining(),
    });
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
  emitArchiveResultRecord("succeeded", "iwork/downloads.json");
}
main().catch((error) => {
  console.error(error.message);
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
