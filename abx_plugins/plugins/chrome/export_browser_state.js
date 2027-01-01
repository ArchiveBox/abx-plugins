/**
 * Export cookies and open-tab storage from a Chromium profile or live CDP URL.
 *
 * Environment variables:
 *   CHROME_USER_DATA_DIR        Local Chromium user-data directory to launch
 *   CHROME_PROFILE_DIRECTORY   Profile directory within the user-data directory
 *   CHROME_CDP_URL              Existing browser CDP URL to attach to
 *   COOKIES_OUTPUT_FILE         Optional output path for Netscape cookies.txt
 *   AUTH_STORAGE_OUTPUT_FILE    Optional output path for auth.json
 *   CHROME_BINARY               Absolute browser path resolved by abxpkg
 *   CHROME_SANDBOX              Set to false when the Linux sandbox is unavailable
 *   NODE_MODULES_DIR            node_modules path resolved by abxpkg
 */

const fs = require('fs');
const path = require('path');

const pluginsDir = path.dirname(__dirname);

const baseUtils = require(path.join(pluginsDir, 'base', 'utils.js'));
baseUtils.ensureNodeModuleResolution(module);

const chromeUtils = require(path.join(pluginsDir, 'chrome', 'chrome_utils.js'));
const puppeteer = require('puppeteer');

async function collectStorage(browser) {
    const { captureOriginStorage } = require(path.join(pluginsDir, 'chrome', 'persona_storage.js'));
    const origins = new Map();
    const tabs = [];
    for (const page of await browser.pages()) {
        if (!/^https?:\/\//.test(page.url())) continue;
        const state = await captureOriginStorage(page);
        origins.set(state.origin, {
            origin: state.origin, localStorage: state.localStorage, indexedDB: state.indexedDB,
        });
        tabs.push({url: state.url, sessionStorage: state.sessionStorage});
    }
    return {origins: [...origins.values()], tabs};
}

async function openBrowser({reuseProfileSession = false} = {}) {
    const cdpUrl = process.env.CHROME_CDP_URL || '';
    if (cdpUrl) {
        const browser = await chromeUtils.connectToBrowserEndpoint(puppeteer, cdpUrl, { defaultViewport: null });
        return {
            browser,
            async cleanup() {
                try {
                    await browser.disconnect();
                } catch (error) {}
            },
            sourceDescription: cdpUrl,
        };
    }

    const userDataDir = process.env.CHROME_USER_DATA_DIR;
    if (!userDataDir) {
        throw new Error('Either CHROME_USER_DATA_DIR or CHROME_CDP_URL is required');
    }
    if (!fs.existsSync(userDataDir)) {
        throw new Error(`User data directory does not exist: ${userDataDir}`);
    }

    if (reuseProfileSession) {
        const endpoints = [];
        const personaEndpoint = path.join(path.dirname(userDataDir), '.browser', 'cdp_url.txt');
        if (fs.existsSync(personaEndpoint)) endpoints.push(fs.readFileSync(personaEndpoint, 'utf8').trim());
        const activePort = path.join(userDataDir, 'DevToolsActivePort');
        if (fs.existsSync(activePort)) {
            const [port, browserPath] = fs.readFileSync(activePort, 'utf8').trim().split('\n');
            if (/^\d+$/.test(port) && browserPath?.startsWith('/devtools/browser/')) {
                endpoints.push(`ws://127.0.0.1:${port}${browserPath}`);
            }
        }
        for (const endpoint of endpoints) {
            try {
                const browser = await chromeUtils.connectToBrowserEndpoint(puppeteer, endpoint, {defaultViewport: null});
                return {browser, cleanup: () => browser.disconnect(), sourceDescription: userDataDir};
            } catch (error) {
                // An exited browser leaves its endpoint file behind. Launching
                // below still respects Chrome's native profile lock.
            }
        }
    }

    const binary = process.env.CHROME_BINARY;
    if (!binary || !path.isAbsolute(binary) || !fs.existsSync(binary)) {
        throw new Error('CHROME_BINARY must be an absolute executable path resolved by abxpkg');
    }

    // The ordinary archiving launcher uses a mock keychain. An import must
    // instead let the original signed browser decrypt its own profile cookies.
    const { CHROME_SANDBOX } = chromeUtils.resolveChromeLaunchOptions();
    const browser = await puppeteer.launch({
        executablePath: binary,
        userDataDir,
        headless: true,
        ignoreDefaultArgs: reuseProfileSession ? [] : ['--use-mock-keychain', '--password-store=basic'],
        args: [...(reuseProfileSession ? [
                   ...chromeUtils.getEnvArray('CHROME_ARGS', []),
                   ...chromeUtils.getEnvArray('CHROME_ARGS_EXTRA', []),
               ] : []),
               '--no-first-run', '--disable-sync', '--disable-background-networking',
               `--profile-directory=${process.env.CHROME_PROFILE_DIRECTORY || 'Default'}`, ...(process.platform === 'linux' && !CHROME_SANDBOX ? ['--no-sandbox'] : [])],
    });
    return {
        browser,
        async cleanup() {
            await browser.close();
        },
        sourceDescription: userDataDir,
    };
}

async function main() {
    const cookiesOutput = process.env.COOKIES_OUTPUT_FILE || '';
    const authOutput = process.env.AUTH_STORAGE_OUTPUT_FILE || '';
    if (!cookiesOutput && !authOutput) {
        throw new Error('COOKIES_OUTPUT_FILE or AUTH_STORAGE_OUTPUT_FILE is required');
    }

    const { browser, cleanup, sourceDescription } = await openBrowser({reuseProfileSession: process.argv.includes('--managed-profile')});

    try {
        const session = await browser.target().createCDPSession();
        const browserVersion = await session.send('Browser.getVersion');
        const cookieResult = await session.send('Storage.getCookies');
        const cookies = cookieResult?.cookies || [];
        const { origins, tabs } = await collectStorage(browser);
        const userAgent = browserVersion?.userAgent || '';

        if (cookiesOutput) {
            chromeUtils.writeCookiesFile(cookies, cookiesOutput);
        }

        if (authOutput) {
            fs.mkdirSync(path.dirname(authOutput), { recursive: true });
            fs.writeFileSync(
                authOutput,
                JSON.stringify(
                    {
                        TYPE: 'auth',
                        SOURCE: sourceDescription,
                        captured_at: new Date().toISOString(),
                        user_agent: userAgent,
                        cookies,
                        origins,
                        tabs,
                    },
                    null,
                    2,
                ) + '\n',
            );
        }

        console.error(
            `[+] Exported ${cookies.length} cookies` +
            `${authOutput ? ` and ${origins.length} storage origins` : ''}` +
            `${userAgent ? ' with browser USER_AGENT' : ''}` +
            ` from ${sourceDescription}`,
        );
    } finally {
        await cleanup();
    }
}

module.exports = {openBrowser};

if (require.main === module) main().catch((error) => {
    console.error(`ERROR: ${error.message}`);
    process.exit(1);
});
