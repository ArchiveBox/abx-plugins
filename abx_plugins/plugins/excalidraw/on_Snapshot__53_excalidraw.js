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
  if (!getEnvBool("EXCALIDRAW_ENABLED", true)) {
    console.error("EXCALIDRAW_ENABLED=False");
    return emitArchiveResultRecord("skipped", "EXCALIDRAW_ENABLED=False");
  }
  const timeoutMs = getEnvInt("EXCALIDRAW_TIMEOUT", 120) * 1000;
  const deadline = Date.now() + timeoutMs;
  const remaining = () => {
    const ms = deadline - Date.now();
    if (ms <= 0) throw new Error("Document export deadline exceeded");
    return ms;
  };
  const snapshotDir = path.resolve(config.SNAP_DIR || ".");
  const original = new URL(url);
  const isShare = (candidate) =>
    candidate.protocol === "https:" &&
    ["excalidraw.com", "app.excalidraw.com"].includes(candidate.hostname) &&
    /^#json=[A-Za-z0-9_-]+,[A-Za-z0-9_-]+$/.test(candidate.hash);
  const notShare = (candidates) => {
    const liveRoom = candidates.some(
      (candidate) =>
        candidate.protocol === "https:" &&
        ["excalidraw.com", "app.excalidraw.com"].includes(candidate.hostname) &&
        candidate.hash.startsWith("#room="),
    );
    const reason = liveRoom
      ? "Live rooms need a saved #json scene link"
      : "Not an Excalidraw shared scene";
    console.error(reason);
    return emitArchiveResultRecord("noresults", reason);
  };
  const navigatedUrls = readNavigatedUrls(path.join(snapshotDir, "chrome"));
  if (navigatedUrls) {
    const candidates = [original, ...navigatedUrls.map((value) => new URL(value))];
    if (!candidates.some(isShare)) return notShare(candidates);
  }
  const { browser, page: sourcePage } = await connectToPage({
    chromeSessionDir: path.join(snapshotDir, "chrome"),
    timeoutMs,
  });
  let page = sourcePage;
  const downloads = [];
  try {
    if (!isShare(original) && !isShare(new URL(page.url())))
      return notShare([original, new URL(page.url())]);
    await waitForNavigationComplete(
      path.join(snapshotDir, "chrome"),
      remaining(),
    );
    const current = new URL(page.url());
    if (
      current.protocol !== "https:" ||
      !["excalidraw.com", "app.excalidraw.com"].includes(current.hostname) ||
      !(isShare(original) || isShare(current))
    ) {
      console.error("Not an Excalidraw shared scene");
      return emitArchiveResultRecord(
        "noresults",
        "Not an Excalidraw shared scene",
      );
    }
    const share = isShare(original) ? original : current;
    // Excalidraw consumes the share fragment and stores its canvas locally.
    // Import the actual share in temporary storage, preserving the persona's
    // existing scene and any overwrite dialog in the main capture tab.
    page = await openExportPage({
      page: sourcePage,
      chromeSessionDir: path.join(snapshotDir, "chrome"),
      timeoutMs: remaining(),
      isolateStorage: true,
    });
    await page.goto(share.href, {
      waitUntil: "domcontentloaded",
      timeout: remaining(),
    });
    if (
      await page.evaluate(() => typeof window.showSaveFilePicker === "function")
    )
      throw new Error(
        "Excalidraw requires Chrome launched with --disable-blink-features=FileSystemAccessLocal for automatic browser downloads",
      );
    // Corroborate the completed import with the provider's real resource
    // timing; a cleared fragment alone does not prove the share loaded.
    const [, id] = share.hash.slice(1).split(/[=,]/);
    const readyHandle = await page.waitForFunction(
      (expectedId, expectedHash) => {
        const visible = (selector) =>
          [...document.querySelectorAll(selector)].some(
            (element) =>
              element.getBoundingClientRect().width &&
              element.getBoundingClientRect().height,
          );
        if (visible(".OverwriteConfirm")) return "overwrite";
        if (
          visible(".Modal.Dialog") &&
          /error|could not|couldn't|failed|invalid/i.test(
            document.querySelector(".Modal.Dialog").innerText,
          )
        )
          return "error";
        if (
          !document.querySelector('[data-testid="main-menu-trigger"]') ||
          visible(".LoadingMessage")
        )
          return false;
        if (location.hash === expectedHash) return false;
        if (location.hash) return "not imported";
        const navigation = performance.getEntriesByType("navigation")[0];
        const imported = performance
          .getEntriesByType("resource")
          .some(
            (resource) =>
              resource.name ===
                `https://json.excalidraw.com/api/v2/${expectedId}` &&
              resource.responseStatus === 200,
          );
        return imported &&
          navigation &&
          new URL(navigation.name).hash === expectedHash
          ? "ready"
          : "not imported";
      },
      { timeout: remaining(), polling: 100 },
      id,
      share.hash,
    );
    const ready = await readyHandle.jsonValue();
    await readyHandle.dispose();
    if (ready === "overwrite")
      throw new Error(
        "Excalidraw overwrite confirmation requires a user decision; the existing local scene was preserved",
      );
    if (ready === "error")
      throw new Error(
        "Excalidraw displayed a scene import error; the existing local scene was preserved",
      );
    if (ready !== "ready")
      throw new Error(
        "Excalidraw shared scene was not imported; refusing to export the persona's previous local scene",
      );
    // Wait for stable control layout instead of clicking a previously sampled
    // coordinate while the export dialog is still rendering its preview.
    const click = async (selector) => {
      if (process.env.ARCHIVEBOX_PROVIDER_CAPTURE_TRACE === "1")
        console.error("Excalidraw export control:", selector);
      await page.locator(selector).setTimeout(remaining()).click();
    };
    for (const format of ["excalidraw", "svg"]) {
      downloads.push(
        ...(await captureBrowserDownloads({
          browser,
          page,
          timeoutMs: remaining(),
          downloadPath: resolveChromeLaunchOptions(config).CHROME_DOWNLOADS_DIR,
          trigger: async () => {
            await click('[data-testid="main-menu-trigger"]');
            await click(
              `[data-testid="${
                format === "excalidraw" ? "json" : "image"
              }-export-button"]`,
            );
            if (format === "excalidraw")
              await click('button[aria-label="Save to file"]');
            else {
              // Some dialogs expose separate PNG and SVG download buttons.
              // Others default to PNG and render only the selected format's
              // button. Wait for the dialog before deciding which is present.
              const svgButton = 'button[aria-label="Export to SVG"]';
              const svgChoice =
                'input[name="exportFileType"][aria-label="SVG"]';
              const embed = await page.waitForSelector("#exportEmbedSwitch", {
                timeout: remaining(),
              });
              const readyToExport = Boolean(await page.$(svgButton));
              if (process.env.ARCHIVEBOX_PROVIDER_CAPTURE_TRACE === "1")
                console.error("Excalidraw SVG button present:", readyToExport);
              if (!readyToExport) await click(svgChoice);
              if (!(await embed.evaluate((el) => el.checked)))
                await click("#exportEmbedSwitch");
              await page.waitForFunction(
                () => {
                  const input = document.querySelector("#exportEmbedSwitch");
                  return (
                    input?.checked === true &&
                    input.closest(".Switch")?.classList.contains("toggled")
                  );
                },
                { timeout: remaining() },
              );
              await click(svgButton);
            }
          },
        })),
      );
      await page.keyboard.press("Escape");
      // The native download can complete before the dialog releases its
      // backdrop. The menu button behind it still has a visible bounding box.
      if (format === "excalidraw")
        await page.waitForSelector(".Modal.Dialog", {
          hidden: true,
          timeout: remaining(),
        });
    }
    for (const download of downloads) {
      const data = await fs.promises.readFile(download.filePath, "utf8");
      if (download.suggestedFilename.endsWith(".excalidraw")) {
        const scene = JSON.parse(data);
        if (
          scene.type !== "excalidraw" ||
          !Array.isArray(scene.elements) ||
          !scene.elements.some((element) => !element.isDeleted)
        )
          throw new Error("Excalidraw export contains no editable elements");
      } else if (
        !download.suggestedFilename.endsWith(".svg") ||
        !/<svg\b/.test(data) ||
        !data.includes("payload-type:application/vnd.excalidraw+json") ||
        !data.includes("payload-start")
      )
        throw new Error(
          `Invalid Excalidraw SVG export: ${
            download.suggestedFilename
          }, SVG=${/<svg\b/.test(data)}, embedded scene=${data.includes(
            "payload-start",
          )}`,
        );
    }
    for (const format of ["excalidraw", "svg"]) {
      if (!downloads.some(item => path.extname(item.suggestedFilename).toLowerCase() === "." + format.toLowerCase()))
        throw new Error(`Missing ${format} export`);
    }
    await saveDownloads(
      path.join(snapshotDir, "excalidraw"),
      await page.title(),
      downloads,
      { timeoutMs: remaining() },
    );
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
  emitArchiveResultRecord("succeeded", "excalidraw/downloads.json");
}
main().catch((error) => {
  console.error(error.stack);
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
