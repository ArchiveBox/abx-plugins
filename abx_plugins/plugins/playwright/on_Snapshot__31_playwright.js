#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,./config.json:required_binaries node
// /// script
// ///
const path = require("node:path");
const fs = require("node:fs");
const {
  loadConfig,
  emitArchiveResultRecord,
  ensureNodeModuleResolution,
} = require("../base/utils.js");
const config = loadConfig(path.join(__dirname, "config.json"), {
  hydrateUserAgent: false,
});
const script = config.PLAYWRIGHT_SCRIPT.trim();
if (!config.PLAYWRIGHT_ENABLED || !script) {
  emitArchiveResultRecord("skipped", config.PLAYWRIGHT_ENABLED ? "No script configured" : "PLAYWRIGHT_ENABLED=False");
  process.exit(0);
}
ensureNodeModuleResolution(module);
const {
  attachSnapshot,
  confirmMainWorld,
  summaryExpression,
} = require("../chrome/snapshot.js");
const { connectToSnapshotDriver } = require("../chrome/chrome_utils.js");
const { writeDownloadsIndex } = require("../base/downloads.js");
const outputDir = path.join(path.resolve(config.SNAP_DIR || "."), "playwright");
fs.mkdirSync(outputDir, { recursive: true });
process.chdir(outputDir);
const timeoutMs = config.PLAYWRIGHT_TIMEOUT * 1000;
let connection, browser, page, evaluate, disconnect;
let timer;

async function run() {
  connection = await attachSnapshot(config, timeoutMs);
  const { chromium } = require("playwright");
  browser = await connectToSnapshotDriver({
    connection,
    connect: endpoint => chromium.connectOverCDP(endpoint, {
      noDefaults: true,
      timeout: timeoutMs,
    }),
  });
  disconnect = () => browser.close();
  contexts: for (const context of browser.contexts()) {
    for (const candidate of context.pages()) {
      const session = await context.newCDPSession(candidate);
      try {
        const { targetInfo } = await session.send("Target.getTargetInfo");
        if (targetInfo.targetId === connection.targetId) {
          page = candidate;
          break contexts;
        }
      } finally {
        await session.detach();
      }
    }
  }
  if (!page) throw new Error("Snapshot tab is no longer available");
  evaluate = (expression) => page.evaluate(expression);
  await confirmMainWorld(evaluate, connection);
  const AsyncFunction = Object.getPrototypeOf(
    async function () {},
  ).constructor;
  const scriptResult = await new AsyncFunction(
    "browser",
    "page",
    "config",
    "client",
    "outputDir",
    script,
  )(browser, page, config, undefined, outputDir);
  if (scriptResult?.status === "skipped") {
    return {
      status: "skipped",
      reason:
        typeof scriptResult.reason === "string"
          ? scriptResult.reason
          : "Script skipped",
    };
  }
  const result = await evaluate(summaryExpression);
  fs.writeFileSync(
    path.join(outputDir, "result.log"),
    JSON.stringify(
      { target_id: connection.targetId, title: result.title, url: result.url },
      null,
      2,
    ) + "\n",
  );
  return writeDownloadsIndex(outputDir)
    ? "playwright/index.html"
    : "Page prepared";
}

async function cleanup() {
  try {
    if (disconnect) await disconnect();
  } finally {
    if (connection) await connection.browser.disconnect();
  }
}
process.once("SIGTERM", () => {
  cleanup().finally(() => process.exit(143));
});

Promise.race([
  run(),
  new Promise((_, reject) => {
    timer = setTimeout(
      () => reject(new Error("playwright timed out")),
      timeoutMs,
    );
  }),
])
  .then(
    async (output) => {
      await cleanup();
      if (output?.status === "skipped") {
        emitArchiveResultRecord("skipped", output.reason);
      } else {
        emitArchiveResultRecord("succeeded", output);
      }
    },
    async (error) => {
      emitArchiveResultRecord("failed", error.message);
      try {
        await cleanup();
      } catch (cleanupError) {
        console.error(cleanupError.message);
      }
      process.exitCode = 1;
    },
  )
  .catch((error) => {
    emitArchiveResultRecord("failed", error.message);
    process.exitCode = 1;
  })
  .finally(() => {
    clearTimeout(timer);
    process.exit(process.exitCode || 0);
  });
