const {
  closeExtensionPage,
  connectToBrowserEndpoint,
  openExtensionPage,
  withTimeout,
  findExtensionMetadataByName,
  resolvePuppeteerModule,
  waitForChromeSessionState,
} = require("../chrome/chrome_utils.js");

async function disableStrictBlocking(chromeSessionDir, timeoutMs = 30000) {
  const chromeSession = await waitForChromeSessionState(chromeSessionDir, {
    timeoutMs,
    requireBrowserReady: true,
  });
  if (!chromeSession?.cdpUrl) {
    throw new Error(`Chrome session is not ready in ${chromeSessionDir}`);
  }

  const extension = findExtensionMetadataByName(
    chromeSession.extensions || [],
    "ublock",
  );
  if (!extension?.id) {
    throw new Error("uBlock extension ID is missing from browser.json");
  }

  const browser = await connectToBrowserEndpoint(
    resolvePuppeteerModule(),
    chromeSession.cdpUrl,
    { defaultViewport: null },
  );
  let settingsPage = null;
  try {
    settingsPage = await openExtensionPage(
      browser,
      `chrome-extension://${extension.id}/dashboard.html`,
      timeoutMs,
    );

    const configured = await withTimeout(() => settingsPage.evaluate(async () => {
      // Use the same public message consumed by uBlock's settings checkbox.
      // This updates both the live DNR session rules and persisted config;
      // writing chrome.storage alone would leave the running worker unchanged.
      await chrome.runtime.sendMessage({
        what: "setStrictBlockMode",
        state: false,
      });
      const { rulesetConfig } = await chrome.storage.local.get("rulesetConfig");
      return rulesetConfig?.strictBlockMode === false;
    }), Math.min(timeoutMs, 10000), "uBlock settings update timed out");
    if (!configured) {
      throw new Error("uBlock did not persist strictBlockMode=false");
    }
  } finally {
    if (settingsPage) {
      await closeExtensionPage(settingsPage).catch(() => {});
    }
    await browser.disconnect();
  }
}

module.exports = { disableStrictBlocking };
