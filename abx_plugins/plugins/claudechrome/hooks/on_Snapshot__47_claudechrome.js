#!/usr/bin/env -S abxpkg run --script --deps-from=../../chrome/config.json:binaries,../config.json:binaries node
// /// script
// ///
/**
 * Claude for Chrome - Snapshot Hook
 *
 * Uses the Anthropic API with CDP to let Claude interact with the current page.
 * Takes screenshots, sends them to Claude with the user's prompt, and executes
 * the actions Claude requests (click, type, scroll, etc.) via CDP.
 *
 * This replicates what the Claude for Chrome extension does internally, but
 * works reliably in headless/automated mode without requiring OAuth login.
 *
 * Priority: 47 - After twocaptcha (crawl-level) and infiniscroll (45), before
 *               singlefile (50), screenshot (51), and other extractors.
 *
 * Usage: on_Snapshot__47_claudechrome.js --url=<url>
 * Output: Creates claudechrome/ directory with conversation log and any downloads
 *
 * Environment variables:
 *     CLAUDECHROME_ENABLED: Enable/disable (default: false)
 *     CLAUDECHROME_PROMPT: Prompt for Claude to execute on the page
 *     CLAUDECHROME_TIMEOUT: Timeout in seconds (default: 120)
 *     CLAUDECHROME_MODEL: Claude model to use (default: claude-sonnet-5-5)
 *     CLAUDECHROME_MAX_ACTIONS: Max agentic loop iterations (default: 15)
 *     ANTHROPIC_API_KEY: API key for Anthropic
 */

const fs = require("fs");
const path = require("path");
const {
  ensureNodeModuleResolution,
  emitArchiveResultRecord,
  getEnv,
  getEnvBool,
  getEnvInt,
  loadConfig,
  parseArgs,
} = require("../../base/utils.js");
ensureNodeModuleResolution(module);
const {
  connectToPage,
  moveBrowserDownload,
  resolvePuppeteerModule,
  resolveChromeLaunchOptions,
} = require("../../chrome/chrome_utils.js");

// Check if enabled BEFORE requiring puppeteer
if (!getEnvBool("CLAUDECHROME_ENABLED", false)) {
  console.error("Skipping Claude for Chrome (CLAUDECHROME_ENABLED=False)");
  emitArchiveResultRecord("skipped", "CLAUDECHROME_ENABLED=False");
  process.exit(0);
}

// Check for API key BEFORE requiring puppeteer (so tests can run without node deps)
if (!getEnv("ANTHROPIC_API_KEY")) {
  console.error("ERROR: ANTHROPIC_API_KEY not set");
  emitArchiveResultRecord("failed", "ANTHROPIC_API_KEY not set");
  process.exit(1);
}

const puppeteer = resolvePuppeteerModule();
const { spawnSync } = require("child_process");

const PLUGIN_DIR = path.basename(path.dirname(__dirname));
const hookConfig = loadConfig();
const chromeLaunchOptions = resolveChromeLaunchOptions(hookConfig);
const SNAP_DIR = path.resolve((hookConfig.SNAP_DIR || ".").trim());
const OUTPUT_DIR = path.join(SNAP_DIR, PLUGIN_DIR);
if (!fs.existsSync(OUTPUT_DIR)) {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
}
process.chdir(OUTPUT_DIR);

const CHROME_SESSION_DIR = "../chrome";
const DOWNLOADS_DIR = chromeLaunchOptions.CHROME_DOWNLOADS_DIR;

const DEFAULT_PROMPT =
  'Look at the current page. If there are any "expand", "show more", ' +
  '"load more", or similar buttons/links, click them all to reveal hidden content. ' +
  "Report what you did.";
const PLACEHOLDER_SCREENSHOT_BASE64 =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wn8m0sAAAAASUVORK5CYII=";

const {
  appendComputerResults,
  captureViewportScreenshot,
  computerAction,
  computerProtocol,
  modelID,
  pngDimensions,
  screenshotOptions,
  toolResult,
} = require("../computer_use.js");

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function snapshotDirFiles(dir) {
  const files = new Set();
  if (fs.existsSync(dir)) {
    for (const entry of fs.readdirSync(dir)) {
      files.add(entry);
    }
  }
  return files;
}

async function moveNewDownloads(downloadsDir, outputDir, previousFiles) {
  const moved = [];
  if (!fs.existsSync(downloadsDir)) return moved;

  for (const entry of fs.readdirSync(downloadsDir)) {
    if (previousFiles.has(entry)) continue;
    if (entry.endsWith(".crdownload") || entry.endsWith(".tmp")) continue;

    const src = path.join(downloadsDir, entry);
    const dst = path.join(outputDir, entry);

    try {
      await moveBrowserDownload(src, dst);
      moved.push(entry);
      console.error(`[+] Moved download: ${entry}`);
    } catch (e) {
      console.error(`[!] Failed to move ${entry}: ${e.message}`);
    }
  }
  return moved;
}

/**
 * Take a screenshot of the page via CDP and return as base64 PNG.
 */
async function takeScreenshot(page, options = {}) {
  return captureViewportScreenshot(
    page,
    options.captureOptions,
    options.timeoutMs ?? 30_000,
    options.attempts ?? 2
  );
}

/**
 * Execute a computer-use action on the page.
 *
 * The computer_20250124 tool returns actions in `input.action` format:
 *   left_click, right_click, middle_click, double_click, triple_click,
 *   type, key, scroll, screenshot, wait, mouse_move, left_click_drag
 *
 * Coordinates are in `input.coordinate` as [x, y].
 * Text input is in `input.text`. Key presses are in `input.key`.
 * Scroll direction is in `input.scroll_direction` and amount in `input.scroll_amount`.
 */
async function executeAction(page, cdpClient, action, viewport) {
  const actionType = action.action || action.type;

  switch (actionType) {
    case "left_click":
    case "click": {
      const { coordinate } = action;
      if (!coordinate || coordinate.length !== 2) {
        console.error(
          `[!] Invalid click coordinate: ${JSON.stringify(coordinate)}`
        );
        return;
      }
      const [x, y] = coordinate;
      console.error(`[*] Click at (${x}, ${y})`);
      await page.mouse.click(x, y);
      await sleep(500);
      break;
    }

    case "right_click": {
      const { coordinate } = action;
      if (coordinate && coordinate.length === 2) {
        const [x, y] = coordinate;
        console.error(`[*] Right-click at (${x}, ${y})`);
        await page.mouse.click(x, y, { button: "right" });
        await sleep(500);
      }
      break;
    }

    case "middle_click": {
      const { coordinate } = action;
      if (coordinate && coordinate.length === 2) {
        const [x, y] = coordinate;
        console.error(`[*] Middle-click at (${x}, ${y})`);
        await page.mouse.click(x, y, { button: "middle" });
        await sleep(500);
      }
      break;
    }

    case "double_click": {
      const { coordinate } = action;
      if (coordinate && coordinate.length === 2) {
        const [x, y] = coordinate;
        console.error(`[*] Double-click at (${x}, ${y})`);
        await page.mouse.click(x, y, { clickCount: 2 });
        await sleep(500);
      }
      break;
    }

    case "triple_click": {
      const { coordinate } = action;
      if (coordinate && coordinate.length === 2) {
        const [x, y] = coordinate;
        console.error(`[*] Triple-click at (${x}, ${y})`);
        await page.mouse.click(x, y, { clickCount: 3 });
        await sleep(500);
      }
      break;
    }

    case "type": {
      const { text } = action;
      if (!text) {
        console.error("[!] No text to type");
        return;
      }
      console.error(
        `[*] Type: "${text.slice(0, 50)}${text.length > 50 ? "..." : ""}"`
      );
      await page.keyboard.type(text, { delay: 30 });
      await sleep(300);
      break;
    }

    case "key": {
      const keyVal = action.key || action.text;
      if (!keyVal) {
        console.error("[!] No key specified");
        return;
      }
      console.error(`[*] Key: ${keyVal}`);
      // Map computer_use key names to puppeteer equivalents
      const keyMap = {
        Return: "Enter",
        enter: "Enter",
        space: "Space",
        tab: "Tab",
        Tab: "Tab",
        escape: "Escape",
        Escape: "Escape",
        backspace: "Backspace",
        BackSpace: "Backspace",
        delete: "Delete",
        Delete: "Delete",
        up: "ArrowUp",
        Up: "ArrowUp",
        down: "ArrowDown",
        Down: "ArrowDown",
        left: "ArrowLeft",
        Left: "ArrowLeft",
        right: "ArrowRight",
        Right: "ArrowRight",
        page_up: "PageUp",
        Page_Up: "PageUp",
        page_down: "PageDown",
        Page_Down: "PageDown",
        home: "Home",
        Home: "Home",
        end: "End",
        End: "End",
        F1: "F1",
        F2: "F2",
        F3: "F3",
        F4: "F4",
        F5: "F5",
        F6: "F6",
        F7: "F7",
        F8: "F8",
        F9: "F9",
        F10: "F10",
        F11: "F11",
        F12: "F12",
      };
      const mappedKey = keyMap[keyVal] || keyVal;
      const repeat = action.repeat ?? 1;
      if (!Number.isInteger(repeat) || repeat < 1 || repeat > 100) {
        throw new Error("Key repeat must be an integer from 1 to 100");
      }
      for (let i = 0; i < repeat; i++) await page.keyboard.press(mappedKey);
      await sleep(300);
      break;
    }

    case "scroll": {
      const { coordinate, scroll_direction, scroll_amount } = action;
      const direction = scroll_direction || action.direction || "down";
      const amount = (scroll_amount || 3) * 120; // scroll_amount is in "clicks"
      const [x, y] = coordinate || [viewport.width / 2, viewport.height / 2];
      const isVertical = direction === "up" || direction === "down";
      const scrollPx =
        direction === "up" || direction === "left" ? -amount : amount;

      console.error(`[*] Scroll ${direction} ${amount}px at (${x}, ${y})`);
      await page.mouse.move(x, y);
      await page.evaluate(
        ({ sx, sy, vert }) => {
          window.scrollBy(vert ? 0 : sx, vert ? sy : 0);
        },
        { sx: scrollPx, sy: scrollPx, vert: isVertical }
      );
      await sleep(500);
      break;
    }

    case "mouse_move": {
      const { coordinate } = action;
      if (coordinate && coordinate.length === 2) {
        const [x, y] = coordinate;
        console.error(`[*] Mouse move to (${x}, ${y})`);
        await page.mouse.move(x, y);
        await sleep(200);
      }
      break;
    }

    case "left_click_drag": {
      const { start_coordinate, coordinate } = action;
      if (start_coordinate && coordinate) {
        const [sx, sy] = start_coordinate;
        const [ex, ey] = coordinate;
        console.error(`[*] Drag from (${sx}, ${sy}) to (${ex}, ${ey})`);
        await page.mouse.move(sx, sy);
        await page.mouse.down();
        await page.mouse.move(ex, ey, { steps: 10 });
        await page.mouse.up();
        await sleep(500);
      }
      break;
    }

    case "wait": {
      const waitMs = (action.duration || 2) * 1000;
      console.error(`[*] Wait ${waitMs}ms`);
      await sleep(waitMs);
      break;
    }

    case "screenshot": {
      console.error("[*] Screenshot requested (will be taken on next loop)");
      break;
    }

    default:
      throw new Error("Unknown computer action");
  }
}

/**
 * Call the Anthropic Messages API.
 *
 * Uses curl as a subprocess for reliable proxy support. The Anthropic Node SDK
 * doesn't handle all proxy configurations (e.g. corporate JWT-auth proxies),
 * while curl respects HTTP_PROXY/HTTPS_PROXY environment variables universally.
 */
function callAnthropicAPI(body, options = {}) {
  const apiKey = getEnv("ANTHROPIC_API_KEY");
  const bodyJson = JSON.stringify(body);
  const maxTimeSeconds = Math.max(
    5,
    Math.min(options.maxTimeSeconds || 120, 120)
  );
  const connectTimeoutSeconds = Math.max(
    5,
    Math.min(options.connectTimeoutSeconds || 30, maxTimeSeconds)
  );

  // Write body to temp file to avoid shell escaping issues with large payloads
  const tmpFile = path.join(OUTPUT_DIR, ".api_request.tmp.json");
  fs.writeFileSync(tmpFile, bodyJson);

  try {
    const result = spawnSync(
      "curl",
      [
        "-s",
        "--connect-timeout",
        String(connectTimeoutSeconds),
        "--max-time",
        String(maxTimeSeconds),
        "-X",
        "POST",
        "https://api.anthropic.com/v1/messages",
        "-H",
        "Content-Type: application/json",
        "-H",
        `x-api-key: ${apiKey}`,
        "-H",
        "anthropic-version: 2023-06-01",
        ...(options.beta ? ["-H", "anthropic-beta: " + options.beta] : []),
        "-d",
        `@${tmpFile}`,
      ],
      {
        encoding: "utf-8",
        timeout: (maxTimeSeconds + 10) * 1000,
        maxBuffer: 50 * 1024 * 1024,
      }
    );

    if (result.error || result.status !== 0) {
      // execFileSync errors include the full command, including the API key.
      const reason = result.error?.code || result.signal || `exit ${result.status}`;
      throw new Error(`curl request failed (${reason})`);
    }
    const response = JSON.parse(result.stdout);
    if (response.type === "error") {
      throw new Error(`${response.error.type}: ${response.error.message}`);
    }
    return response;
  } finally {
    try {
      fs.unlinkSync(tmpFile);
    } catch (e) {}
  }
}

/**
 * Run the agentic computer-use loop.
 *
 * 1. Take screenshot
 * 2. Send to Claude with prompt
 * 3. Execute any actions Claude returns
 * 4. Repeat until Claude returns text-only (no more actions) or max iterations
 */
async function runComputerUseLoop(page, cdpClient, prompt, options) {
  const { model, timeout, maxActions, viewport, deviceScaleFactor } = options;
  const protocol = computerProtocol(model, viewport);
  const captureOptions = protocol.toolset
    ? screenshotOptions(viewport, deviceScaleFactor)
    : undefined;

  const conversation = [];
  const startTime = Date.now();

  // Take initial screenshot
  console.error("[*] Taking initial screenshot...");
  let initialScreenshot = PLACEHOLDER_SCREENSHOT_BASE64;
  let screenshotAvailable = false;
  let lastScreenshot;
  try {
    // A slow first frame must leave time for both a retry and the API call.
    initialScreenshot = await takeScreenshot(page, {
      captureOptions,
      timeoutMs: Math.min(30_000, Math.floor(timeout * 1000 / 3)),
    });
    lastScreenshot = initialScreenshot;
    screenshotAvailable = true;
  } catch (error) {
    console.error(
      `[!] Screenshot unavailable, falling back to text-only mode: ${error.message}`
    );
  }

  // Save initial screenshot to output
  fs.writeFileSync(
    path.join(OUTPUT_DIR, "screenshot_initial.png"),
    Buffer.from(initialScreenshot, "base64")
  );

  if (!screenshotAvailable) {
    const visibleText = await page
      .evaluate(() => document.body?.innerText || "")
      .catch(() => "");
    let response;
    try {
      response = callAnthropicAPI(
        {
          model,
          max_tokens: 2048,
          system:
            "You are analyzing a web page based on extracted visible text because screenshot capture is unavailable. " +
            'Describe the page and explain whether you see an obvious "show more", "expand", or similar interaction the user should take.',
          messages: [
            {
              role: "user",
              content: [
                {
                  type: "text",
                  text: `${prompt}\n\nVisible page text:\n${visibleText.slice(
                    0,
                    12000
                  )}`,
                },
              ],
            },
          ],
        },
        {
          maxTimeSeconds: Math.max(5, Math.floor(timeout / 2)),
          connectTimeoutSeconds: 15,
        }
      );
    } catch (e) {
      const error = `API error: ${e.message}`;
      console.error(`[!] ${error}`);
      conversation.push({ role: "error", text: error });
      return { success: false, error, conversation, actionCount: 0, iterations: 1 };
    }
    const textBlocks = (response.content || []).filter(
      (block) => block.type === "text"
    );
    const text =
      textBlocks
        .map((block) => block.text)
        .join("\n")
        .trim() ||
      "Screenshot capture unavailable; no model response returned.";
    fs.writeFileSync(
      path.join(OUTPUT_DIR, "screenshot_final.png"),
      Buffer.from(PLACEHOLDER_SCREENSHOT_BASE64, "base64")
    );
    conversation.push({ role: "assistant", text });
    return {
      success: true,
      conversation,
      actionCount: 0,
      iterations: 1,
    };
  }

  // Build initial messages
  const messages = [
    {
      role: "user",
      content: [
        {
          type: "image",
          source: {
            type: "base64",
            media_type: "image/png",
            data: initialScreenshot,
          },
        },
        {
          type: "text",
          text: prompt,
        },
      ],
    },
  ];

  conversation.push({ role: "user", text: prompt });

  let actionCount = 0;
  let error = null;

  for (let iteration = 0; iteration < maxActions; iteration++) {
    if (Date.now() - startTime > timeout * 1000) {
      error = `Timeout after ${iteration} iterations`;
      console.error(`[!] ${error}`);
      conversation.push({ role: "error", text: error });
      break;
    }

    console.error(`[*] API call ${iteration + 1}/${maxActions}...`);

    let response;
    try {
      const remainingSeconds = Math.max(
        5,
        Math.floor((timeout * 1000 - (Date.now() - startTime)) / 1000)
      );
      response = callAnthropicAPI(
        {
          model,
          max_tokens: 4096,
          system:
            "You are controlling a web browser via computer use. " +
            "You can see the current page screenshot and interact with it. " +
            "Execute the user's request by clicking, typing, scrolling, etc. " +
            "When you have completed the task (or determined it cannot be done), " +
            "respond with only a text message explaining what you did. " +
            "Do NOT use the computer tool once you are done.",
          ...protocol.fields,
          messages,
        },
        {
          beta: protocol.beta,
          maxTimeSeconds: remainingSeconds,
          connectTimeoutSeconds: Math.min(30, remainingSeconds),
        }
      );
    } catch (e) {
      error = `API error: ${e.message}`;
      console.error(`[!] ${error}`);
      conversation.push({ role: "error", text: error });
      break;
    }

    const assistantContent = response.content;
    const textParts = assistantContent
      .filter((block) => block.type === "text")
      .map((block) => block.text);
    const actions = assistantContent.filter((block) => block.type === "tool_use");
    const turnImage = protocol.toolset ? pngDimensions(lastScreenshot) : null;
    const results = [];
    let halted = false;

    for (const block of actions) {
      let rejection;
      if (halted) {
        rejection = "halted";
      } else if (results.length) {
        rejection = "one-action";
      } else if (actionCount >= maxActions || Date.now() - startTime > timeout * 1000) {
        rejection = "budget";
      }
      if (rejection) {
        results.push(toolResult(block, protocol.toolset, null, rejection));
        continue;
      }

      try {
        actionCount++;
        const action = computerAction(
          block,
          protocol.toolset,
          turnImage,
          viewport
        );
        console.error(`[*] Action ${actionCount}: ${action.action || "unknown"}`);
        await executeAction(page, cdpClient, action, viewport);
        await sleep(1000);
        lastScreenshot = await takeScreenshot(page, { captureOptions });

        fs.writeFileSync(
          path.join(
            OUTPUT_DIR,
            `screenshot_${String(actionCount).padStart(3, "0")}.png`
          ),
          Buffer.from(lastScreenshot, "base64")
        );
        results.push(toolResult(block, protocol.toolset, lastScreenshot));
      } catch (e) {
        halted = true;
        console.error(`[!] Action failed: ${e.message}`);
        // Browser and filesystem errors may include local paths or page data.
        results.push(
          toolResult(block, protocol.toolset, null, "failed")
        );
      }
    }
    appendComputerResults(messages, assistantContent, results);

    if (textParts.length > 0) {
      const text = textParts.join("\n");
      conversation.push({ role: "assistant", text });
      console.error(
        `[*] Claude: ${text.slice(0, 200)}${text.length > 200 ? "..." : ""}`
      );
    }

    // If no tool use, Claude is done
    if (!actions.length) {
      console.error("[+] Claude finished (no more actions requested)");
      break;
    }

  }

  // Keep the last real screenshot if the optional final capture runs out of time.
  const finalCaptureMs = Math.min(30_000, timeout * 1000 - (Date.now() - startTime));
  let finalScreenshot = lastScreenshot;
  if (finalCaptureMs > 0) {
    try {
      finalScreenshot = await takeScreenshot(page, { timeoutMs: finalCaptureMs, attempts: 1 });
    } catch (captureError) {
      console.error(`[!] Final screenshot unavailable: ${captureError.message}`);
    }
  }
  fs.writeFileSync(
    path.join(OUTPUT_DIR, "screenshot_final.png"),
    Buffer.from(finalScreenshot, "base64")
  );

  return {
    success: error === null,
    error,
    conversation,
    actionCount,
    iterations: Math.min(actionCount + 1, maxActions),
  };
}

async function main() {
  const args = parseArgs();
  const url = args.url;

  if (!url) {
    console.error("Usage: on_Snapshot__47_claudechrome.js --url=<url>");
    process.exit(1);
  }

  const prompt =
    hookConfig.CLAUDECHROME_PROMPT ||
    getEnv("CLAUDECHROME_PROMPT", DEFAULT_PROMPT);
  const timeout =
    parseInt(hookConfig.CLAUDECHROME_TIMEOUT, 10) ||
    getEnvInt("CLAUDECHROME_TIMEOUT", 120);
  const maxActions =
    parseInt(hookConfig.CLAUDECHROME_MAX_ACTIONS, 10) ||
    getEnvInt("CLAUDECHROME_MAX_ACTIONS", 15);
  const modelInput =
    hookConfig.CLAUDECHROME_MODEL ||
    getEnv("CLAUDECHROME_MODEL", "claude-sonnet-5-5");
  const model = modelID(modelInput);

  let browser = null;

  try {
    // Snapshot pre-existing downloads before we start
    const previousDownloads = snapshotDirFiles(DOWNLOADS_DIR);

    // Connect to the page
    const connectTimeoutMs = Math.min(
      timeout * 1000,
      getEnvInt("TIMEOUT", 30) * 1000
    );
    const connection = await connectToPage({
      chromeSessionDir: CHROME_SESSION_DIR,
      timeoutMs: connectTimeoutMs,
      waitForNavigationComplete: true,
      postLoadDelayMs: 200,
      puppeteer,
    });
    browser = connection.browser;
    const page = connection.page;
    const cdpClient = connection.cdpSession;
    console.log("Claude for Chrome extraction started");

    // Get viewport dimensions
    const viewport = await page.evaluate(() => ({
      width: window.innerWidth || 1280,
      height: window.innerHeight || 720,
    }));

    console.error(`[*] Viewport: ${viewport.width}x${viewport.height}`);
    console.error(`[*] Model: ${model}`);
    console.error(`[*] Running Claude on ${url}`);
    console.error(`[*] Prompt: ${prompt.slice(0, 150)}...`);

    // Run the computer-use agentic loop
    const result = await runComputerUseLoop(page, cdpClient, prompt, {
      model,
      timeout,
      maxActions,
      viewport,
      deviceScaleFactor: await page.evaluate(() => window.devicePixelRatio || 1),
    });

    browser.disconnect();
    browser = null;

    // Save conversation log
    const logPath = path.join(OUTPUT_DIR, "conversation.json");
    fs.writeFileSync(
      logPath,
      JSON.stringify(
        {
          url,
          prompt,
          model,
          timestamp: new Date().toISOString(),
          success: result.success,
          actionCount: result.actionCount,
          conversation: result.conversation,
        },
        null,
        2
      )
    );
    console.error(`[+] Conversation saved to ${logPath}`);

    // Save human-readable version
    const readablePath = path.join(OUTPUT_DIR, "conversation.txt");
    let readableText = `URL: ${url}\nModel: ${model}\nPrompt: ${prompt}\n`;
    readableText += `Timestamp: ${new Date().toISOString()}\n`;
    readableText += `Actions taken: ${result.actionCount}\n\n`;
    for (const msg of result.conversation) {
      readableText += `--- ${msg.role || "unknown"} ---\n${msg.text}\n\n`;
    }
    fs.writeFileSync(readablePath, readableText);

    // Move any new downloads
    await sleep(2000);
    const movedFiles = await moveNewDownloads(
      DOWNLOADS_DIR,
      OUTPUT_DIR,
      previousDownloads
    );
    if (movedFiles.length > 0) {
      console.error(
        `[+] Moved ${movedFiles.length} download(s): ${movedFiles.join(", ")}`
      );
    }

    // Emit result
    const outputFiles = ["conversation.json"];
    outputFiles.push(...movedFiles);

    const outputStr = [
      result.error,
      `${result.actionCount} actions, ${outputFiles.join(", ")}`,
    ].filter(Boolean).join("; ");

    emitArchiveResultRecord(result.success ? "succeeded" : "failed", outputStr);

    process.exit(result.success ? 0 : 1);
  } catch (e) {
    if (browser) browser.disconnect();
    console.error(`ERROR: ${e.name}: ${e.message}`);
    emitArchiveResultRecord("failed", `${e.name}: ${e.message}`);
    process.exit(1);
  }
}

main().catch((e) => {
  console.error(`Fatal error: ${e.message}`);
  process.exit(1);
});
