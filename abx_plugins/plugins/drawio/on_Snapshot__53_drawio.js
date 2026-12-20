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

// draw.io can fall back to the classic editor during startup. Its
// restart notice blocks opening the shared XML. Acknowledge only that
// notice, never access prompts or dialogs belonging to the document.
async function waitForDiagram(page, remaining) {
  // The editor can replace its startup notice with the loaded diagram
  // while Puppeteer scrolls the button into view. Only a detached notice
  // may disappear here. In either case require the actual diagram below.
  const ready = await page.waitForFunction(() => {
    const dialog = document.querySelector(".geDialog");
    if (dialog?.innerText.trim() === "Changes will take effect after a restart of the application.\nOK") {
      return [...dialog.querySelectorAll("button")].find(button => button.innerText.trim() === "OK");
    }
    const diagram = document.querySelector(".geDiagramContainer");
    return !!diagram?.checkVisibility({ checkVisibilityCSS: true });
  }, { timeout: remaining(), polling: 100 });
  try {
    const button = ready.asElement();
    if (button) {
      try {
        await button.click();
      } catch (error) {
        if (!error.message.includes("Node is detached") || await button.evaluate(el => el.isConnected)) throw error;
      }
    }
  } finally {
    await ready.dispose();
  }
  // Background tabs throttle the animation frames used by waitForSelector.
  await page.waitForFunction(() => {
    const diagram = document.querySelector(".geDiagramContainer");
    return diagram?.checkVisibility({ checkVisibilityCSS: true }) && diagram.getBoundingClientRect().width > 0;
  }, { timeout: remaining(), polling: 100 });
}

async function main() {
  const config = loadConfig();
  const { url } = parseArgs();
  if (!url) throw new Error("Missing --url");
  if (!getEnvBool("DRAWIO_ENABLED", true)) {
    console.error("DRAWIO_ENABLED=False");
    return emitArchiveResultRecord("skipped", "DRAWIO_ENABLED=False");
  }
  const timeoutMs = getEnvInt("DRAWIO_TIMEOUT", 120) * 1000;
  const deadline = Date.now() + timeoutMs;
  const remaining = () => {
    const ms = deadline - Date.now();
    if (ms <= 0) throw new Error("Document export deadline exceeded");
    return ms;
  };
  const snapshotDir = path.resolve(config.SNAP_DIR || ".");
  const isDiagram = (candidate) => {
    if (
      candidate.protocol !== "https:" ||
      !["app.diagrams.net", "app.draw.io"].includes(candidate.hostname)
    )
      return false;
    // https://www.drawio.com/docs/reference/supported-location-hash-properties/
    // Storage/document references differ from editor settings and local files.
    const reference = candidate.hash.slice(1).split("#", 1)[0];
    if (/^[GWTDAHR].+/.test(reference)) return true;
    if (!reference.startsWith("U")) return false;
    try {
      const source = new URL(decodeURIComponent(reference.slice(1)));
      return ["http:", "https:"].includes(source.protocol);
    } catch {
      return false;
    }
  };
  const navigatedUrls = readNavigatedUrls(path.join(snapshotDir, "chrome"));
  if (
    navigatedUrls &&
    ![url, ...navigatedUrls].some((value) => isDiagram(new URL(value)))
  ) {
    console.error("Not a shared draw.io diagram");
    return emitArchiveResultRecord("noresults", "Not a shared draw.io diagram");
  }
  const { browser, page: sourcePage } = await connectToPage({
    chromeSessionDir: path.join(snapshotDir, "chrome"),
    timeoutMs,
  });
  let page = sourcePage;
  let downloads = [];
  // Report before waiting: the runner's outer deadline can stop the hook
  // before catch runs, so stderr must retain the pending native UI action.
  let phase = "Checking shared diagram";
  try {
    if (!isDiagram(new URL(url)) && !isDiagram(new URL(page.url()))) {
      console.error("Not a shared draw.io diagram");
      return emitArchiveResultRecord(
        "noresults",
        "Not a shared draw.io diagram",
      );
    }
    await waitForNavigationComplete(
      path.join(snapshotDir, "chrome"),
      remaining(),
    );
    const current = new URL(page.url());
    if (!isDiagram(current)) {
      console.error("Not a shared draw.io diagram");
      return emitArchiveResultRecord(
        "noresults",
        "Not a shared draw.io diagram",
      );
    }
    // Export controls must never modify the shared capture tab.
    phase = "Opening background export page";
    console.error(`draw.io export: ${phase}`);
    page = await openExportPage({
      page: sourcePage,
      chromeSessionDir: path.join(snapshotDir, "chrome"),
      timeoutMs: remaining(),
    });
    phase = "Loading background diagram";
    console.error(`draw.io export: ${phase}`);
    await page.goto(sourcePage.url(), {
      waitUntil: "domcontentloaded",
      timeout: remaining(),
    });
    const click = async (selector) => {
      phase = `Clicking ${selector}`;
      console.error(`draw.io export: ${phase}`);
      // Selecting a download destination replaces the dialog's buttons. Let
      // the locator resolve the current element instead of keeping a detached
      // handle. Skip only the two-frame bounds check: background tabs throttle
      // requestAnimationFrame, while these controls already have static bounds.
      await page.locator(selector)
        .setTimeout(remaining())
        .setWaitForStableBoundingBox(false)
        .click();
    };
    downloads = await captureBrowserDownloads({
      browser,
      page,
      timeoutMs: remaining(),
      downloadPath: resolveChromeLaunchOptions(config).CHROME_DOWNLOADS_DIR,
      trigger: async () => {
        // EditorUi.fileLoaded calls setGraphEnabled(true) after file.open();
        // that makes the diagram container visible, even for empty diagrams.
        // The filename header is optional across editor layouts.
        phase = "Waiting for loaded diagram";
        console.error(`draw.io export: ${phase}`);
        await waitForDiagram(page, remaining);
        const fileButton = '::-p-aria([name="File"][role="button"])';
        await click((await page.$(fileButton)) ? fileButton : ".geMenubar ::-p-text(File)");
        // Current editors choose the format inside Export. Classic editors
        // choose it in the File menu before showing the SVG options.
        await page.waitForSelector('table[role="menu"]', { visible: true, timeout: remaining() });
        const formatDialog = await page.$('::-p-aria([name="Export..."][role="menuitem"])');
        if (formatDialog) {
          await formatDialog.click();
          await click('.geDialog button[data-format="svg"]');
        } else {
          phase = "Waiting for Export as menu";
          console.error(`draw.io export: ${phase}`);
          const exportMenu = await page.waitForSelector("::-p-text(Export as)", {
            visible: true,
            timeout: remaining(),
          });
          await exportMenu.hover();
          await click("::-p-text(SVG...)");
        }
        phase = "Waiting for SVG options";
        console.error(`draw.io export: ${phase}`);
        await page.waitForSelector('.geDialog input[type="checkbox"]', {
          timeout: remaining(),
        });
        const previewDialog = ".geDialog .geExportDialog.gePreviewTemplate";
        const hasPreviewDialog = Boolean(await page.$(previewDialog));
        // Both dialog layouts keep their native checkbox when the advanced
        // section is collapsed. The modern editor also mirrors it in a switch.
        // Inspect both before looking for a disclosure specific to one layout.
        const editableCopySelected = await page.$$eval(".geDialog label", (labels) => {
          const controls = labels
            .filter((label) => label.textContent.trim().startsWith("Include a copy of my diagram"))
            .map((label) => label.control)
            .filter((control) => control?.type === "checkbox");
          return controls.length > 0 && controls.every((control) => control.checked);
        });
        if (!editableCopySelected) {
          const includeSelector = '::-p-aria([name="Include a copy of my diagram"])';
          let include = await page.$(includeSelector);
          if (!include) {
            const disclosure = await page.$(".geDialog button.geSmExportMore");
            if (disclosure) {
              await disclosure.click();
              const label = await page.waitForSelector(".geSmExportSwitch label ::-p-text(Include a copy of my diagram)", {
                timeout: remaining(),
              });
              include = (await label.evaluateHandle((el) => el.closest("label").control)).asElement();
            } else if (hasPreviewDialog) {
              await click(`${previewDialog} .gePreviewOptions > .geCollapsibleTitle[aria-expanded="false"]`);
              include = await page.$(includeSelector);
            }
          }
          if (!include) throw new Error("Editable SVG export option is unavailable");
          if (!(await include.evaluate((el) => el.checked))) await include.click();
        }
        // The preview's "Export SVG" button shares the dialog with an
        // "Export" heading. Target the primary action, not the heading.
        await click(
          formatDialog ? '::-p-aria([name="Export SVG"][role="button"])' : hasPreviewDialog
            ? `${previewDialog} button.gePrimaryBtn`
            : ".geDialog ::-p-text(Export)",
        );
        phase = "Waiting for download destination";
        console.error(`draw.io export: ${phase}`);
        await page.waitForSelector(
          '.geDialog select option[value="download"]',
          { timeout: remaining() },
        );
        // Modern draw.io keeps its native select hidden behind radio buttons.
        // Use the visible control so its selected destination and Save action
        // stay in sync; changing only the hidden select can leave Device active.
        const downloadChoice = '::-p-aria([name="Download"][role="radio"])';
        if (await page.$(downloadChoice)) {
          await click(downloadChoice);
          await click('::-p-aria([name="Download"][role="button"])');
        } else {
          const selected = await page.select('.geDialog select:has(option[value="download"])', "download");
          if (!selected.includes("download")) throw new Error("Download destination unavailable");
          // Classic SaveDialog can supply its own action label instead of OK.
          // Only confirm the dialog whose destination we just selected.
          await click('.geDialog:has(select option[value="download"]:checked) button.gePrimaryBtn');
        }
      },
    });
    if (
      downloads.length !== 1 ||
      !downloads[0].suggestedFilename.endsWith(".svg")
    )
      throw new Error("draw.io did not export an SVG document");
    const svg = await fs.promises.readFile(downloads[0].filePath, "utf8");
    if (!/<svg\b/.test(svg) || !svg.includes("mxfile"))
      throw new Error("SVG export is missing editable diagram data");
    await saveDownloads(
      path.join(snapshotDir, "drawio"),
      await page.title(),
      downloads,
      { timeoutMs: remaining() },
    );
    emitArchiveResultRecord("succeeded", "drawio/downloads.json");
  } catch (error) {
    error.message = `${phase} (${timeoutMs - (deadline - Date.now())}ms elapsed): ${error.message}`;
    throw error;
  } finally {
    if (page !== sourcePage)
      await closeExportPage({
        page,
        chromeSessionDir: path.join(snapshotDir, "chrome"),
      });
    for (const { filePath } of downloads)
      await fs.promises.unlink(filePath).catch((error) => {
        if (error.code !== "ENOENT")
          console.error(error.stack || error.message);
      });
    await browser.disconnect();
  }
}
module.exports = { waitForDiagram };
if (require.main === module) main().catch((error) => {
  console.error(error.stack || error.message);
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
