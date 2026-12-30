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
const {
  PROCESS_EXIT_SKIPPED,
  getEnv,
  getEnvBool,
  loadConfig,
  parseArgs,
} = require("../base/utils.js");

async function main() {
  if (!getEnvBool("TWOCAPTCHA_ENABLED", true)) {
    process.exitCode = PROCESS_EXIT_SKIPPED;
    return;
  }
  if (getEnv("CHROME_ISOLATION", "crawl").toLowerCase() === "snapshot") {
    console.error("CHROME_ISOLATION=snapshot, skipping crawl-scoped 2Captcha setup");
    process.exitCode = PROCESS_EXIT_SKIPPED;
    return;
  }
  if (!parseArgs().url) throw new Error("Missing --url");

  const { configure2Captcha } = require("./twocaptcha_internal.js");
  const result = await configure2Captcha(path.resolve(loadConfig().CRAWL_DIR || ".", "chrome"));
  if (result.skipped) process.exitCode = PROCESS_EXIT_SKIPPED;
  else if (!result.success) {
    console.error(result.error);
    process.exitCode = 1;
  }
}

main().catch(() => {
  console.error("Fatal error: 2Captcha setup failed");
  process.exit(1);
});
