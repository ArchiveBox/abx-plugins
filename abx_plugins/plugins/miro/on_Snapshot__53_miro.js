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

async function main() {
  const config = loadConfig();
  const { url } = parseArgs();
  if (!url) throw new Error("Missing --url");
  if (!getEnvBool("MIRO_ENABLED", true)) {
    console.error("MIRO_ENABLED=False");
    return emitArchiveResultRecord("skipped", "MIRO_ENABLED=False");
  }
  const timeoutMs = getEnvInt("MIRO_TIMEOUT", 120) * 1000;
  const deadline = Date.now() + timeoutMs;
  const remaining = () => {
    const ms = deadline - Date.now();
    if (ms <= 0) throw new Error("Document export deadline exceeded");
    return ms;
  };
  const snapshotDir = path.resolve(config.SNAP_DIR || ".");
  const chromeSessionDir = path.join(snapshotDir, "chrome");
  const isBoard = (value) => {
    try {
      const candidate = new URL(value);
      return (
        candidate.protocol === "https:" &&
        candidate.hostname === "miro.com" &&
        /^\/app\/board\/[^/]+/.test(candidate.pathname)
      );
    } catch {
      return false;
    }
  };
  const loginRequired = () => {
    const message = "Persona must be logged in to miro.com";
    console.error(message);
    return emitArchiveResultRecord("noresults", message);
  };
  const navigatedUrls = readNavigatedUrls(chromeSessionDir);
  if (navigatedUrls && ![url, ...navigatedUrls].some(isBoard)) {
    console.error("Not a Miro board");
    return emitArchiveResultRecord("noresults", "Not a Miro board");
  }
  const { browser, page: sourcePage } = await connectToPage({
    chromeSessionDir,
    timeoutMs,
  });
  let page = sourcePage;
  const downloads = [];
  try {
    if (!isBoard(url) && !isBoard(page.url())) {
      console.error("Not a Miro board");
      return emitArchiveResultRecord("noresults", "Not a Miro board");
    }
    await waitForNavigationComplete(chromeSessionDir, remaining());
    if (!isBoard(page.url())) {
      if (isBoard(url) && /^https:\/\/miro\.com\/login\/?(?:[?#]|$)/.test(page.url())) {
        return loginRequired();
      }
      console.error("Not a Miro board");
      return emitArchiveResultRecord("noresults", "Not a Miro board");
    }
    // Export controls must never modify the shared capture tab.
    page = await openExportPage({
      page: sourcePage,
      chromeSessionDir: path.join(snapshotDir, "chrome"),
      timeoutMs: remaining(),
    });
    const response = await page.goto(sourcePage.url(), {
      waitUntil: "domcontentloaded",
      timeout: remaining(),
    });
    const waitForControl = async (selector, acceptLogin = false) => {
      const ready = await page
        .waitForFunction(
          (selector, acceptLogin) => {
            if (acceptLogin && location.origin === "https://miro.com") {
              // Miro can require sign-in inside the board without redirecting.
              // Only a visible provider dialog proves that prerequisite; missing
              // export controls alone must still fail rather than hide errors.
              const login = document.querySelector('[data-testid="signin-popup-container"]');
              const loginBox = login?.getBoundingClientRect();
              if (/^\/login\/?$/.test(location.pathname) || (loginBox?.width > 0 && loginBox?.height > 0 && getComputedStyle(login).visibility !== "hidden")) {
                return "login";
              }
            }
            const el = document.querySelector(selector);
            if (!el) return false;
            const box = el.getBoundingClientRect();
            return box.width > 0 && box.height > 0 ? "control" : false;
          },
          { polling: 100, timeout: remaining() },
          selector,
          acceptLogin,
        )
        .catch(() => {
          throw new Error(`Miro export control unavailable: ${selector}`);
        });
      if (acceptLogin && (await ready.jsonValue()) === "login") return null;
      return page.$(selector);
    };
    const settings = '[data-testid="board-settings__toggle-icon"]';
    const settingsControl = await waitForControl(settings, response?.ok() === true);
    if (!settingsControl && response?.ok()) {
      return loginRequired();
    }
    await waitForControl("#main-canvas");
    await waitForControl('[data-testid="canvas-controls-zoom-display"]');
    if (await page.$('[data-testid="signup-bar-button"]')) {
      return loginRequired();
    }
    const click = async (selector) => {
      const element = await waitForControl(selector);
      await page.waitForFunction(
        (selector) => {
          const el = document.querySelector(selector);
          if (!el) return false;
          const r = el.getBoundingClientRect();
          return el.contains(
            document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2),
          );
        },
        { polling: 100, timeout: remaining() },
        selector,
      );
      const box = await element.boundingBox();
      if (!box) throw new Error("Miro export control is not visible");
      // Miro's fixed board toolbar does not need scrolling. Clicking its
      // visible bounds avoids Puppeteer's scroll-into-view step, which stalls
      // on this board's renderer while the actual mouse click works.
      await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
    };
    const openExportMenu = async () => {
      console.error("Opening Miro export menu");
      await click('[data-testid="board-settings__toggle-icon"]');
      for (const [selector, submenu] of [
        [
          '[data-testid="board-settings__item_board_menu"]',
          '[data-testid="settings-board__submenu"]',
        ],
        [
          '[data-testid="settings__export_subMenu"]',
          '[data-testid="settings-apps__submenu"]',
        ],
      ]) {
        const element = await waitForControl(selector);
        const box = await element.boundingBox();
        if (!box) throw new Error("Miro export submenu is not visible");
        await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
        await waitForControl(submenu);
      }
      await waitForControl('[data-testid="settings-apps__submenu"]');
    };
    await openExportMenu();
    const backup = await page.$(
      '[data-testid="settings-apps__submenu"] ::-p-text(Download board backup)',
    );
    if (
      backup &&
      !(await backup.evaluate((el) =>
        Boolean(el.closest('[aria-disabled="true"], [disabled]')),
      ))
    ) {
      downloads.push(
        ...(await captureBrowserDownloads({
          browser,
          page,
          timeoutMs: remaining(),
          downloadPath: resolveChromeLaunchOptions(config).CHROME_DOWNLOADS_DIR,
          trigger: async () => {
            console.error("Miro backup control ready");
            const box = await backup.boundingBox();
            if (!box) throw new Error("Miro backup control is not visible");
            await page.mouse.click(
              box.x + box.width / 2,
              box.y + box.height / 2,
            );
            console.error("Miro backup control clicked; waiting for browser download");
          },
        })),
      );
      for (const download of downloads) {
        const file = await fs.promises.open(download.filePath, "r");
        const { buffer, bytesRead } = await file
          .read(Buffer.alloc(200), 0, 200, 0)
          .finally(() => file.close());
        const data = buffer.subarray(0, bytesRead);
        if (
          !download.suggestedFilename.endsWith(".rtb") ||
          !data.length ||
          /^\s*(?:<!doctype|<html)/i.test(data.subarray(0, 200).toString())
        )
          throw new Error("Miro did not return a native board backup");
      }
      await openExportMenu();
    }
    const pdf = await waitForControl(
      '[data-testid="board-settings__app_BOARD_EXPORT_PDF"]',
    );
    const pdfDisabled = await pdf.evaluate((el) =>
      Boolean(el.closest('[aria-disabled="true"], [disabled]')),
    );
    if (pdfDisabled && !downloads.length) {
      console.error("Owner disabled PDF export");
      return emitArchiveResultRecord("noresults", "Owner disabled PDF export");
    }
    const pdfDownloads = pdfDisabled
      ? []
      : await captureBrowserDownloads({
          browser,
          page,
          timeoutMs: remaining(),
          downloadPath: resolveChromeLaunchOptions(config).CHROME_DOWNLOADS_DIR,
          trigger: async () => {
            console.error("Miro PDF export control ready");
            await click('[data-testid="board-settings__app_BOARD_EXPORT_PDF"]');
            // The provider's default PDF size is available on every export-enabled
            // plan; premium quality is never selected automatically.
            await click(
              '[data-testid="export-quality-settings-dialog__export-button"]:not([disabled])',
            );
            console.error("Miro PDF export confirmed; waiting for browser download");
          },
        });
    downloads.push(...pdfDownloads);
    for (const download of pdfDownloads) {
      const file = await fs.promises.open(download.filePath, "r");
      const { buffer, bytesRead } = await file
        .read(Buffer.alloc(5), 0, 5, 0)
        .finally(() => file.close());
      const signature = buffer.subarray(0, bytesRead);
      if (
        !download.suggestedFilename.endsWith(".pdf") ||
        !signature.equals(Buffer.from("%PDF-"))
      )
        throw new Error("Invalid Miro PDF export");
    }
    await saveDownloads(
      path.join(snapshotDir, "miro"),
      await page.title(),
      downloads,
      { timeoutMs: remaining() },
    );
    emitArchiveResultRecord("succeeded", "miro/downloads.json");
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
