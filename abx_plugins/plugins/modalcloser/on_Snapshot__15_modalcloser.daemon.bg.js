#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
/**
 * Auto-close browser dialogs and CSS modals.
 *
 * Runs as a background script that sets up listeners BEFORE navigation,
 * so it catches modals that appear on page load.
 *
 * Handles:
 * - Browser dialogs (alert, confirm, prompt, beforeunload)
 * - Framework modals (Bootstrap, Tailwind, shadcn, Angular Material, jQuery UI, SweetAlert)
 * - Cookie consent banners, newsletter popups, age gates
 *
 * Usage: on_Snapshot__15_modalcloser.daemon.bg.js --url=<url>
 * Output: JSONL with modal close stats (no files created)
 * Termination: Send SIGTERM to exit cleanly
 *
 * Environment variables:
 *     MODALCLOSER_ENABLED: Enable/disable (default: true)
 *     MODALCLOSER_DIALOG_DELAY: Delay before auto-closing dialogs in seconds (default: 1.25)
 *     MODALCLOSER_POLL_INTERVAL: How often to check for CSS modals in ms (default: 500)
 */


const installShutdownHandler = require("../base/daemon_lifecycle.js").captureShutdownSignals();

const fs = require("fs");
const path = require("path");
const { loadConfig, emitProcessReady } = require("../base/utils.js");

const PLUGIN_DIR = path.basename(__dirname);
const hookConfig = loadConfig();
const SNAP_DIR = path.resolve((hookConfig.SNAP_DIR || ".").trim());
const OUTPUT_DIR = path.join(SNAP_DIR, PLUGIN_DIR);
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);

// Import generic helpers from base/utils.js
const {
  ensureNodeModuleResolution,
  getEnvBool,
  getEnv,
  getEnvInt,
  parseArgs,
  emitArchiveResultRecord,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);

// Import chrome-specific utilities from chrome_utils.js
const { connectToPage } = require("../chrome/chrome_utils.js");

if (!getEnvBool("MODALCLOSER_ENABLED", true)) {
  console.error("Skipping modalcloser (MODALCLOSER_ENABLED=False)");
  emitArchiveResultRecord("skipped", "MODALCLOSER_ENABLED=False");
  process.exit(0);
}

const CHROME_SESSION_DIR = path.join(SNAP_DIR, "chrome");

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function formatClosedCount(count) {
  return `${count} modal${count === 1 ? "" : "s"} closed`;
}

let lastProgressLine = "";

function emitProgress(line) {
  if (line && line !== lastProgressLine) {
    lastProgressLine = line;
    console.error(line);
  }
}

/**
 * Close CSS modals using framework-specific dismiss methods.
 * Returns the number of modals closed.
 */
async function closeModals(page) {
  return page.evaluate(() => {
    // Provider download hooks temporarily own their CSS confirmation modals.
    if (document.documentElement.dataset.abxDownloadActive === "true") return 0;
    let closed = 0;
    const visible = el => el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});

    // Bootstrap 4/5 - use Bootstrap's modal API
    if (typeof bootstrap !== "undefined" && bootstrap.Modal) {
      document.querySelectorAll(".modal.show").forEach((el) => {
        try {
          const modal = bootstrap.Modal.getInstance(el);
          if (modal && visible(el)) {
            modal.hide();
            if (!visible(el)) closed++;
          }
        } catch (e) {}
      });
    }

    // Bootstrap 3 / jQuery - use jQuery modal API
    if (typeof jQuery !== "undefined" && jQuery.fn && jQuery.fn.modal) {
      try {
        const $modals = jQuery(".modal.in, .modal.show").filter((_, el) => visible(el));
        if ($modals.length > 0) {
          $modals.modal("hide");
          closed += $modals.filter((_, el) => !visible(el)).length;
        }
      } catch (e) {}
    }

    // shadcn/Radix UI - fire escape key to dismiss
    document
      .querySelectorAll(
        '[data-radix-dialog-overlay], [data-state="open"][role="dialog"]'
      )
      .forEach((el) => {
        if (!el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return;
        try {
          el.dispatchEvent(
            new KeyboardEvent("keydown", {
              key: "Escape",
              bubbles: true,
              cancelable: true,
            })
          );
          if (!el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) closed++;
        } catch (e) {}
      });

    // Angular Material - click backdrop to dismiss
    document.querySelectorAll(".cdk-overlay-backdrop").forEach((el) => {
      if (!el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return;
      try {
        el.click();
        if (!visible(el)) closed++;
      } catch (e) {}
    });

    // Tailwind / Headless UI - dispatch escape key
    document
      .querySelectorAll('[role="dialog"][aria-modal="true"]')
      .forEach((el) => {
        // Closed dialogs often retain their role/aria-modal attributes. Do not
        // send Escape every polling cycle or report those as new dismissals.
        if (!el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return;
        try {
          el.dispatchEvent(
            new KeyboardEvent("keydown", {
              key: "Escape",
              bubbles: true,
              cancelable: true,
            })
          );
          // Escape is only a request: generic ARIA dialogs need not handle it.
          // Count the dismissal only if it actually became hidden; otherwise
          // the existing CSS dismissal below handles the remaining overlay.
          if (!el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) closed++;
        } catch (e) {}
      });

    // jQuery UI Dialog
    if (typeof jQuery !== "undefined" && jQuery.ui && jQuery.ui.dialog) {
      try {
        const $dialogs = jQuery(".ui-dialog-content").filter((_, el) => visible(el));
        if ($dialogs.length > 0) {
          $dialogs.dialog("close");
          closed += $dialogs.filter((_, el) => !visible(el)).length;
        }
      } catch (e) {}
    }

    // SweetAlert2
    if (typeof Swal !== "undefined" && Swal.close) {
      try {
        const popup = document.querySelector(".swal2-popup");
        if (popup && visible(popup)) {
          Swal.close();
          if (!visible(popup)) closed++;
        }
      } catch (e) {}
    }

    // SweetAlert 1
    if (typeof swal !== "undefined" && swal.close) {
      try {
        const popup = document.querySelector(".swal-modal, .sweet-alert");
        if (popup && visible(popup)) {
          swal.close();
          if (!visible(popup)) closed++;
        }
      } catch (e) {}
    }

    // Generic fallback - hide unrecognized modals with CSS
    const genericSelectors = [
      // CookieYes (cky)
      ".cky-consent-container",
      ".cky-popup-center",
      ".cky-overlay",
      ".cky-modal",
      "#ckyPreferenceCenter",
      // OneTrust
      "#onetrust-consent-sdk",
      "#onetrust-banner-sdk",
      ".onetrust-pc-dark-filter",
      "#onetrust-pc-sdk",
      // CookieBot
      "#CybotCookiebotDialog",
      "#CybotCookiebotDialogBodyUnderlay",
      "#CookiebotWidget",
      // Quantcast / CMP
      ".qc-cmp-ui-container",
      "#qc-cmp2-container",
      ".qc-cmp2-summary-buttons",
      // TrustArc / TrustE
      "#truste-consent-track",
      ".truste-banner",
      "#truste-consent-content",
      // Osano
      ".osano-cm-window",
      ".osano-cm-dialog",
      // Klaro
      ".klaro .cookie-modal",
      ".klaro .cookie-notice",
      // Tarteaucitron
      "#tarteaucitronRoot",
      "#tarteaucitronAlertBig",
      // Complianz (WordPress)
      ".cmplz-cookiebanner",
      "#cmplz-cookiebanner-container",
      // GDPR Cookie Consent (WordPress)
      "#gdpr-cookie-consent-bar",
      ".gdpr-cookie-consent-popup",
      // Cookie Notice (WordPress)
      "#cookie-notice",
      ".cookie-notice-container",
      // EU Cookie Law
      ".eupopup",
      "#eu-cookie-law",
      // Didomi
      "#didomi-popup",
      "#didomi-host",
      ".didomi-popup-container",
      // Usercentrics
      "#usercentrics-root",
      ".uc-banner",
      // Axeptio
      "#axeptio_overlay",
      "#axeptio_btn",
      // iubenda
      "#iubenda-cs-banner",
      ".iubenda-cs-container",
      // Termly
      ".termly-consent-banner",
      "#termly-code-snippet-support",
      // Borlabs Cookie (WordPress)
      "#BorlabsCookieBox",
      ".BorlabsCookie",
      // CookieFirst
      ".cookiefirst-root",
      "#cookiefirst-root",
      // CookieScript
      "#cookiescript_injected",
      ".cookiescript_injected_wrapper",
      // Civic Cookie Control
      "#ccc",
      "#ccc-overlay",
      // Generic patterns
      "#cookie-consent",
      ".cookie-banner",
      ".cookie-notice",
      "#cookieConsent",
      ".cookie-consent",
      ".cookies-banner",
      '[class*="cookie"][class*="banner"]',
      '[class*="cookie"][class*="notice"]',
      '[class*="cookie"][class*="popup"]',
      '[class*="cookie"][class*="modal"]',
      '[class*="consent"][class*="banner"]',
      '[class*="consent"][class*="popup"]',
      '[class*="gdpr"]',
      '[class*="privacy"][class*="banner"]',
      // ARIA modal dialogs that did not respond to Escape above.
      '[role="dialog"][aria-modal="true"]',
      // Modal overlays and backdrops
      '.modal-overlay:not([style*="display: none"])',
      '.modal-backdrop:not([style*="display: none"])',
      ".overlay-visible",
      // Popup overlays
      ".popup-overlay",
      ".newsletter-popup",
      ".age-gate",
      ".subscribe-popup",
      ".subscription-modal",
      // Generic modal patterns
      '[class*="modal"][class*="open"]:not(.modal-open)',
      '[class*="modal"][class*="show"][class*="overlay"]',
      '[class*="modal"][class*="visible"]',
      '[class*="dialog"][class*="open"]',
      '[class*="overlay"][class*="visible"]',
      // Interstitials
      ".interstitial",
      ".interstitial-wrapper",
      '[class*="interstitial"]',
    ];

    genericSelectors.forEach((selector) => {
      try {
        document.querySelectorAll(selector).forEach((el) => {
          // Page roots carry modal state classes too; hiding them erases the page.
          if (el.matches("html, body, main, [role=main]") || el.querySelector("main, [role=main]")) return;
          // Utility classes can reference a banner's height in a CSS variable
          // on unrelated controls. Match the remaining classes without
          // mutating the page or discarding genuine banner classes.
          if (selector.startsWith("[class*=") && el.getAttribute("class").includes("var(")) {
            const probe = document.createElement("div");
            probe.className = [...el.classList].filter(name => !name.includes("var(")).join(" ");
            if (!probe.matches(selector)) return;
          }
          // Skip if already hidden
          if (!el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return;

          el.style.display = "none";
          el.style.visibility = "hidden";
          el.style.opacity = "0";
          el.style.pointerEvents = "none";
          if (!el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) closed++;
        });
      } catch (e) {}
    });

    // This observer polls throughout navigation. Clearing layout styles on
    // every pass moves positioned children and breaks scroll containers even
    // on pages that never opened a modal. Only release locks after dismissal.
    if (!closed) return 0;
    try {
      if (document.body.style.overflow === "hidden") document.body.style.overflow = "";
      if (document.body.style.position === "fixed") document.body.style.position = "";
      document.body.classList.remove(
        "modal-open",
        "overflow-hidden",
        "no-scroll",
        "scroll-locked"
      );
      if (document.documentElement.style.overflow === "hidden") document.documentElement.style.overflow = "";
      document.documentElement.classList.remove("overflow-hidden", "no-scroll");
    } catch (e) {}

    return closed;
  });
}

async function main() {
  const args = parseArgs();
  const url = args.url;

  if (!url) {
    console.error(
      "Usage: on_Snapshot__15_modalcloser.daemon.bg.js --url=<url>"
    );
    process.exit(1);
  }

  const dialogDelay = Number(getEnv("MODALCLOSER_DIALOG_DELAY", "1.25"));
  const pollInterval = getEnvInt("MODALCLOSER_POLL_INTERVAL", 500);

  let browser = null;
  let dialogsClosed = 0;
  let cssModalsClosed = 0;
  let running = true;
  let exiting = false;
  const connectTimeoutMs =
    getEnvInt("CHROME_TIMEOUT", getEnvInt("TIMEOUT", 15)) * 1000;

  // Handle SIGTERM/SIGINT for clean exit
  installShutdownHandler(() => {
    if (exiting) {
      return;
    }
    exiting = true;
    running = false;
    const total = dialogsClosed + cssModalsClosed;
    console.error(
      `Modalcloser exiting: closed ${dialogsClosed} dialogs, ${cssModalsClosed} CSS modals`
    );

    const outputStr = `${total} modals closed`;
    const status = total > 0 ? "succeeded" : "noresults";

    emitArchiveResultRecord(status, outputStr);

    if (browser) browser.disconnect();
    setImmediate(() => process.exit(0));
  });

  try {
    const connection = await connectToPage({
      networkEnabled: false,
      chromeSessionDir: CHROME_SESSION_DIR,
      timeoutMs: connectTimeoutMs,
      requireTargetId: true,
    });
    browser = connection.browser;
    const page = connection.page;

    // console.error(`Modalcloser listening on ${url}`);

    // Set up dialog handler (for JS alert/confirm/prompt/beforeunload)
    page.on("dialog", async (dialog) => {
      const type = dialog.type();
      const message = dialog.message().substring(0, 100);
      console.error(`Auto-closing dialog: ${type} - "${message}"`);

      // Dismissal must never submit a confirmation or fill a prompt.
      await sleep(dialogDelay * 1000);
      try {
        await dialog.dismiss();
        dialogsClosed++;
        emitProgress(formatClosedCount(dialogsClosed + cssModalsClosed));
      } catch (e) {
        // Dialog may have been dismissed by page
      }
    });
    emitProcessReady("modal observer attached");
    emitProgress(formatClosedCount(0));

    // Poll for CSS modals
    while (running) {
      try {
        const closed = await closeModals(page);
        if (closed > 0) {
          console.error(`Closed ${closed} CSS modals`);
          cssModalsClosed += closed;
          emitProgress(formatClosedCount(dialogsClosed + cssModalsClosed));
        }
      } catch (e) {
        // Page may have navigated or been closed
        if (!running) break;
      }
      await sleep(pollInterval);
    }
  } catch (e) {
    if (browser) browser.disconnect();
    console.error(`ERROR: ${e.name}: ${e.message}`);
    process.exit(1);
  }
}

main().catch((e) => {
  console.error(`Fatal error: ${e.message}`);
  process.exit(1);
});
