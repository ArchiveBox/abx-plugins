#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
/**
 * 2Captcha Extension Configuration
 *
 * Configures the 2captcha extension with API key and settings after Crawl-level Chrome session starts.
 * Runs once per crawl through the extension's login and configuration APIs.
 *
 * Priority: 95 (after chrome_launch at 90, before snapshots start)
 * Hook: on_Crawl (runs once per crawl, not per snapshot)
 *
 * Config Options (from config.json / environment):
 * - TWOCAPTCHA_API_KEY: API key for 2captcha service
 * - TWOCAPTCHA_ENABLED: Enable/disable the extension
 * - TWOCAPTCHA_RETRY_COUNT: Number of retries on error
 * - TWOCAPTCHA_RETRY_DELAY: Delay between retries (seconds)
 * - TWOCAPTCHA_AUTO_SUBMIT: Auto-submit forms after solving
 *
 * Requirements:
 * - TWOCAPTCHA_API_KEY environment variable must be set
 * - chrome plugin must have loaded browser metadata (browser.json must exist)
 */

const path = require("path");
const fs = require("fs");
const {
  PROCESS_EXIT_SKIPPED,
  ensureNodeModuleResolution,
  parseArgs,
  getEnv,
  getEnvBool,
  getEnvInt,
  loadConfig,
} = require("../base/utils.js");

const PLUGIN_DIR = path.basename(__dirname);
const hookConfig = loadConfig();
const CRAWL_DIR = path.resolve((hookConfig.CRAWL_DIR || ".").trim());
const CHROME_ISOLATION =
  String(getEnv("CHROME_ISOLATION", "crawl")).toLowerCase() === "snapshot"
    ? "snapshot"
    : "crawl";
const OUTPUT_DIR = path.join(CRAWL_DIR, PLUGIN_DIR);
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);

function getCrawlChromeSessionDir() {
  const crawlDir = hookConfig.CRAWL_DIR || ".";
  return path.join(path.resolve(crawlDir), "chrome");
}

const CHROME_SESSION_DIR = getCrawlChromeSessionDir();
const CONFIG_MARKER = path.join(CHROME_SESSION_DIR, ".twocaptcha_configured");

function chromeExtensionReadyTimeoutMs() {
  return (
    Math.max(
      getEnvInt(
        "TWOCAPTCHA_TIMEOUT",
        getEnvInt("CHROME_TIMEOUT", getEnvInt("TIMEOUT", 60))
      ),
      getEnvInt("CHROME_EXTENSION_LOAD_TIMEOUT", 30)
    ) * 1000
  );
}

function twoCaptchaLoginTimeoutMs() {
  return getEnvInt("TWOCAPTCHA_LOGIN_TIMEOUT", 20) * 1000;
}

function hasConfiguredApiKey() {
  const apiKey = (hookConfig.TWOCAPTCHA_API_KEY || "").trim();
  return !!apiKey && apiKey !== "YOUR_API_KEY_HERE";
}

/**
 * Get 2captcha configuration from environment variables.
 * Supports both TWOCAPTCHA_* and legacy API_KEY_2CAPTCHA naming.
 */
function getTwoCaptchaConfig() {
  const apiKey = (hookConfig.TWOCAPTCHA_API_KEY || "").trim();
  const isEnabled = getEnvBool("TWOCAPTCHA_ENABLED", true);
  const retryCount = getEnvInt("TWOCAPTCHA_RETRY_COUNT", 3);
  const retryDelay = getEnvInt("TWOCAPTCHA_RETRY_DELAY", 5);
  const autoSubmit = getEnvBool("TWOCAPTCHA_AUTO_SUBMIT", false);

  // Build the full config object matching the extension's storage structure
  // Structure: chrome.storage.local.set({config: {...}})
  return {
    // API key - both variants for compatibility
    apiKey: apiKey,
    api_key: apiKey,

    // Plugin enabled state
    isPluginEnabled: isEnabled,

    // Retry settings
    repeatOnErrorTimes: retryCount,
    repeatOnErrorDelay: retryDelay,

    // Auto-submit setting
    autoSubmitForms: autoSubmit,
    submitFormsDelay: 0,

    // Enable all CAPTCHA types
    enabledForNormal: true,
    enabledForRecaptchaV2: true,
    enabledForInvisibleRecaptchaV2: true,
    enabledForRecaptchaV3: true,
    enabledForRecaptchaAudio: false,
    enabledForGeetest: true,
    enabledForGeetest_v4: true,
    enabledForKeycaptcha: true,
    enabledForArkoselabs: true,
    enabledForLemin: true,
    enabledForYandex: true,
    enabledForCapyPuzzle: true,
    enabledForTurnstile: true,
    enabledForAmazonWaf: true,
    enabledForMTCaptcha: true,

    // Auto-solve all CAPTCHA types
    autoSolveNormal: true,
    autoSolveRecaptchaV2: true,
    autoSolveInvisibleRecaptchaV2: true,
    autoSolveRecaptchaV3: true,
    autoSolveRecaptchaAudio: false,
    autoSolveGeetest: true,
    autoSolveGeetest_v4: true,
    autoSolveKeycaptcha: true,
    autoSolveArkoselabs: true,
    autoSolveLemin: true,
    autoSolveYandex: true,
    autoSolveCapyPuzzle: true,
    autoSolveTurnstile: true,
    autoSolveAmazonWaf: true,
    autoSolveMTCaptcha: true,

    // Other settings with sensible defaults
    recaptchaV2Type: "token",
    recaptchaV3MinScore: 0.3,
    buttonPosition: "inner",
    useProxy: false,
    proxy: "",
    proxytype: "HTTP",
    blackListDomain: "",
    autoSubmitRules: [],
    normalSources: [],
  };
}

async function configure2Captcha() {
  if (CHROME_ISOLATION === "snapshot") {
    console.error(
      "[*] CHROME_ISOLATION=snapshot, skipping crawl-scoped 2captcha setup"
    );
    return { success: true, skipped: true };
  }

  if (!hasConfiguredApiKey()) {
    console.error(
      "[*] TWOCAPTCHA_API_KEY not configured, skipping 2captcha setup"
    );
    return { success: true, skipped: true };
  }

  ensureNodeModuleResolution(module);
  const {
    waitForChromeSessionState,
    findExtensionMetadataByName,
    connectToBrowserEndpoint,
    closeExtensionPage,
    withTimeout,
    resolvePuppeteerModule,
  } = require("../chrome/chrome_utils.js");
  const puppeteer = resolvePuppeteerModule();

  // Get configuration
  const config = getTwoCaptchaConfig();

  // Check if API key is set
  if (!config.apiKey || config.apiKey === "YOUR_API_KEY_HERE") {
    console.warn(
      "[!] 2captcha extension loaded but TWOCAPTCHA_API_KEY not configured"
    );
    console.warn(
      "[!] Set TWOCAPTCHA_API_KEY environment variable to enable automatic CAPTCHA solving"
    );
    return { success: false, error: "TWOCAPTCHA_API_KEY not configured" };
  }

  console.error("Configuring 2captcha...");

  try {
    const chromeSession = await waitForChromeSessionState(CHROME_SESSION_DIR, {
      timeoutMs: chromeExtensionReadyTimeoutMs(),
      requireBrowserReady: true,
    });
    if (!chromeSession?.cdpUrl) {
      throw new Error("No Chrome session found (chrome plugin must run first)");
    }
    const { cdpUrl } = chromeSession;
    const browser = await connectToBrowserEndpoint(puppeteer, cdpUrl, {
      defaultViewport: null,
    });

    try {
      // Get 2captcha extension info from browser.json
      const extensions = chromeSession.extensions || [];
      const captchaExt = findExtensionMetadataByName(extensions, "twocaptcha");

      if (!captchaExt) {
        console.error(
          "[*] 2captcha extension not installed, skipping configuration"
        );
        return { success: true, skipped: true };
      }

      if (!captchaExt.id) {
        return {
          success: false,
          error: "2captcha extension ID not found in browser.json",
        };
      }

      const extensionId = captchaExt.id;
      console.error(`Extension ID: ${extensionId}`);

      // Configure through the extension's real popup login path. That path
      // initializes the service worker's in-memory API client, validates the
      // account with 2Captcha, and persists the key. Writing storage directly
      // leaves the already-running service worker unable to solve anything.
      const optionsUrl = `chrome-extension://${extensionId}/options/options.html`;

      let configPage = await browser.newPage();

      try {
        // Navigate to options page - catch error but continue since page may still load
        try {
          await configPage.goto(optionsUrl, {
            waitUntil: "networkidle0",
            timeout: 10000,
          });
        } catch (navError) {
          // Navigation may throw ERR_BLOCKED_BY_CLIENT but page still loads
          console.error(
            `[*] Navigation threw error (may still work): ${navError.message}`
          );
        }

        // Check all pages for the extension page (Chrome may open it in a different tab)
        const pages = await browser.pages();
        for (const page of pages) {
          const url = page.url();
          if (url.startsWith(`chrome-extension://${extensionId}`)) {
            configPage = page;
            break;
          }
        }

        const currentUrl = configPage.url();

        if (!currentUrl.startsWith(`chrome-extension://${extensionId}`)) {
          return {
            success: false,
            error: `Failed to navigate to options page, got: ${currentUrl}`,
          };
        }

        // Wait for the extension's options-page init to finish constructing the
        // ``Config`` global. ``waitForFunction`` polls the page's runtime
        // ~every 100ms, so it resolves as soon as the script is parsed — no
        // explicit sleep needed. The prior 3s ``setTimeout`` was a pessimistic
        // fixed delay; with ``Config`` reachable, we know the page is ready.
        await configPage.waitForFunction(() => typeof Config !== "undefined", {
          timeout: 10000,
        });

        // Login contacts 2Captcha. Preserve its own timeout, but guard it
        // from Node too in case the options renderer stops running timers.
        const loginMs = twoCaptchaLoginTimeoutMs();
        const result = await withTimeout(() => configPage.evaluate((cfg, loginTimeoutMs) => {
          return new Promise((resolve) => {
            const popup = chrome.runtime.connect({ name: "popup" });
            const timeout = setTimeout(() => {
              popup.disconnect();
              resolve({
                success: false,
                error: `2captcha login did not respond within ${loginTimeoutMs}ms`,
              });
            }, loginTimeoutMs);
            popup.onDisconnect.addListener(() => {
              clearTimeout(timeout);
              resolve({ success: false, error: "2captcha login port disconnected" });
            });
            popup.onMessage.addListener(async (message) => {
              if (message.action !== "login") return;
              clearTimeout(timeout);
              if (message.error) {
                popup.disconnect();
                resolve({ success: false, error: message.error });
                return;
              }
              try {
                await Config.set(cfg);
              } catch {
                popup.disconnect();
                resolve({ success: false, error: "2captcha configuration failed" });
                return;
              }
              popup.disconnect();
              resolve({ success: true, method: "popup_login" });
            });
            popup.postMessage({ action: "login", apiKey: cfg.apiKey });
          });
        }, config, loginMs), loginMs + 1000, "2captcha login timed out");

        if (result.success) {
          console.log(`Configured via ${result.method}`);

          // Read settings through the same native options page, before its
          // connection is closed. Check the actual stored key as well, since
          // Config.getAll() may supply defaults. Never send the key or the
          // unfiltered configuration back over CDP.
          const observed = await withTimeout(() => configPage.evaluate(async (expectedKey) => {
            const stored = await new Promise((resolve) => {
              if (typeof chrome === "undefined" || !chrome.storage) return resolve(null);
              chrome.storage.local.get("config", (data) => resolve(data?.config || null));
            });
            if (!stored) return null;
            let settings;
            try {
              settings = await Config.getAll();
            } catch {
              // Do not propagate an extension error that might contain config.
              return null;
            }
            if (!settings) return null;
            const apiKeySet = (stored.apiKey || stored.api_key) === expectedKey &&
              (settings.apiKey === expectedKey || settings.api_key === expectedKey);
            return {
              apiKeySet,
              isPluginEnabled: settings.isPluginEnabled === true,
              repeatOnErrorTimes: Number.isInteger(settings.repeatOnErrorTimes) ? settings.repeatOnErrorTimes : null,
              repeatOnErrorDelay: Number.isInteger(settings.repeatOnErrorDelay) ? settings.repeatOnErrorDelay : null,
              autoSubmitForms: settings.autoSubmitForms === true,
              autoSolveEnabled: settings.autoSolveRecaptchaV2 === true &&
                settings.autoSolveRecaptchaV3 === true && settings.autoSolveTurnstile === true,
              autoSolveRecaptchaV2: settings.autoSolveRecaptchaV2 === true,
              autoSolveRecaptchaV3: settings.autoSolveRecaptchaV3 === true,
              autoSolveTurnstile: settings.autoSolveTurnstile === true,
              enabledForRecaptchaV2: settings.enabledForRecaptchaV2 === true,
              recaptchaV2Type: settings.recaptchaV2Type === "token" ? "token" : null,
            };
          }, config.apiKey), 10000, "2captcha settings verification timed out");

          if (!observed) {
            return {
              success: false,
              error: "Could not verify config - extension configuration unavailable after set",
            };
          }
          if (!observed.apiKeySet) {
            console.error("[!] Config verification FAILED - API key mismatch");
            return {
              success: false,
              error: "Config verification failed - API key not set correctly",
            };
          }

          console.log("Ready.");

          fs.writeFileSync(
            CONFIG_MARKER,
            JSON.stringify(
              {
                timestamp: new Date().toISOString(),
                method: result.method,
                extensionId: extensionId,
                verified: true,
                config: observed,
              },
              null,
              2
            )
          );
          return { success: true, method: result.method, verified: true };
        }

        return { success: false, error: result.error || "Config failed" };
      } finally {
        try {
          await closeExtensionPage(configPage);
        } catch (e) {}
        for (const page of await browser.pages()) {
          const url = page.url() || "";
          if (!url.startsWith(`chrome-extension://${extensionId}/options/`)) {
            continue;
          }
          try {
            await closeExtensionPage(page);
          } catch (e) {}
        }
      }
    } finally {
      browser.disconnect();
    }
  } catch (e) {
    return { success: false, error: `${e.name}: ${e.message}` };
  }
}

async function main() {
  const args = parseArgs();
  const url = args.url;

  if (!url) {
    console.error("Usage: on_CrawlSetup__95_twocaptcha_config.js --url=<url>");
    process.exit(1);
  }

  const startTs = new Date();
  let status = "failed";
  let error = "";

  try {
    console.log("2Captcha configuration started");
    const result = await configure2Captcha();

    if (result.skipped) {
      status = "skipped";
    } else if (result.success) {
      status = "succeeded";
    } else {
      status = "failed";
      error = result.error || "Configuration failed";
    }
  } catch (e) {
    error = `${e.name}: ${e.message}`;
    status = "failed";
  }

  const endTs = new Date();
  const duration = (endTs - startTs) / 1000;

  if (error) {
    console.error(`ERROR: ${error}`);
  }

  // Config hooks don't emit JSONL - they're utility hooks for setup
  // Exit code indicates success/failure

  process.exit(
    status === "skipped" ? PROCESS_EXIT_SKIPPED : status === "succeeded" ? 0 : 1
  );
}

main().catch((e) => {
  console.error(`Fatal error: ${e.message}`);
  process.exit(1);
});
