const path = require("node:path");
const [session, root, ...files] = process.argv.slice(2);
const chrome = require("./chrome_utils.js");

async function refresh() {
    // Require the running crawl's local PID marker, never an archived endpoint alone.
    const {state, stale} = await chrome.inspectChromeSessionArtifacts(session, {processIsLocal: true});
    if (stale || !state.pid || !state.ready || new URL(state.cdpUrl).hostname !== "127.0.0.1") {
        throw new Error("Expected a local crawl browser");
    }
    await chrome.withConnectedBrowser({puppeteer: chrome.resolvePuppeteerModule(), cdpUrl: state.cdpUrl},
        browser => chrome.importCookiesFromFile(browser, files, path.join(root, "chrome_profile")));
}
refresh().catch(() => { process.exitCode = 1; });
