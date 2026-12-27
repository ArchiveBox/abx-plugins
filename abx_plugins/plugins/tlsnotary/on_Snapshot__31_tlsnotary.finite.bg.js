#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,./config.json:required_binaries node
// /// script
// ///
// A finite background hook: it starts right after navigation and proves while
// the snapshot's other ~40 hooks run, instead of adding its 5-60s of MPC to the
// end of every snapshot as a foreground hook. Snapshot cleanup sends SIGTERM as
// the polite "snapshot is done" signal before its hard SIGKILL deadline, which
// is this plugin's own timeout. Like wget, treating it as "stop now" would
// throw away a proof cleanup allows to finish; the hook's own deadline timer
// below still ends the capture and closes its windows and extension in time.
// Installed before any module loading so an early SIGTERM cannot kill it.
process.on("SIGTERM", () => {
  console.error("[tlsnotary] snapshot cleanup requested; finishing the proof within its deadline");
});
const fs = require("node:fs"),
  path = require("node:path"),
  http = require("node:http"),
  crypto = require("node:crypto");
const {
  ensureNodeModuleResolution,
  loadConfig,
  emitArchiveResultRecord,
  writeFileAtomic,
  emitProcessReady,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);
const chrome = require("../chrome/chrome_utils.js");
const {
  memoryHeadroomBytes,
  PROOF_START_HEADROOM_BYTES: PROOF_START_HEADROOM,
  PROOF_STOP_HEADROOM_BYTES: PROOF_STOP_HEADROOM,
} = require("./hub/memory.cjs");
const config = loadConfig();
let maxRecvData = config.TLSNOTARY_MAX_RECV_BYTES;
let maxSentData = config.TLSNOTARY_MAX_SENT_BYTES;
const output = path.join(path.resolve(config.SNAP_DIR), "tlsnotary");
let browser, caller, callerTargetId, server, extensionId, releaseLock;
let managedWindowUrl, existingTargets, existingWindowIds, managedTarget;
let stopped = false;
let deadlineExceeded = false;
let cleanupPromise;
let terminalRecordEmitted = false;
let memoryMonitor, verifierMonitor, resourceFailure, verifierFailure;
const GIB = 1024 ** 3;
const hookStartedAt = Date.now();
let phaseStartedAt = hookStartedAt;
// Production proofs took 51-67s against 4-5s locally. Per-phase timings on
// stderr show whether that time is lock waits for another snapshot's proof,
// extension startup, or MPC itself. Only logged once a proof is attempted, so
// early refusals keep their single explanatory stderr line.
function logPhase(name) {
  const now = Date.now();
  console.error(`[tlsnotary] phase=${name} elapsed_ms=${now - phaseStartedAt} total_ms=${now - hookStartedAt}`);
  phaseStartedAt = now;
}

function requireProofMemory(minimum, phase) {
  let available;
  try {
    // RAM only: MPC touches its whole working set continuously, so a proof
    // that spills into disk swap thrashes for minutes until the hook deadline
    // instead of finishing in seconds. Swap is not usable proof headroom.
    available = memoryHeadroomBytes({ includeSwap: false });
  } catch (error) {
    // A broken resource monitor is not evidence of an expected capacity limit.
    throw new Error("TLSNotary stopped because available memory could not be measured.", { cause: error });
  }
  if (available < minimum) {
    const amounts = `${(available / GIB).toFixed(2)} GiB available, ${(minimum / GIB).toFixed(2)} GiB required.`;
    resourceFailure = phase === "start"
      ? `Not enough memory for TLSNotary: ${amounts}`
      : `TLSNotary stopped to avoid exhausting memory: ${amounts}`;
    throw new Error(resourceFailure);
  }
}
async function checkVerifierAdmission(verifierUrl) {
  let response;
  try {
    response = await fetch(verifierUrl + "/session", {
      signal: AbortSignal.timeout(3000),
    });
  } catch (error) {
    if (error.name === "TimeoutError" ||
      ["ECONNREFUSED", "ENOTFOUND", "EAI_AGAIN", "ETIMEDOUT"].includes(error.cause?.code)) {
      resourceFailure = `TLSNotary verifier is unavailable (${error.cause?.code || "admission request timed out"}); no proof was created.`;
      throw new Error(resourceFailure, { cause: error });
    }
    // Other fetch failures may reflect an unsupported HTTP preflight. Preserve
    // the WebSocket path so legacy verifiers report their actual proof outcome.
    console.error(`[tlsnotary] verifier admission check unavailable: ${error.message}`);
    return;
  }
  // The extension and verifier must start MPC with the same transcript
  // bounds. Older gateways omit them. Never raise a user's smaller limits.
  if (response.ok && response.headers.get("content-type")?.includes("application/json")) {
    const limits = await response.json();
    if (Number.isInteger(limits?.maxRecvData) && limits.maxRecvData > 0)
      maxRecvData = Math.min(maxRecvData, limits.maxRecvData);
    if (Number.isInteger(limits?.maxSentData) && limits.maxSentData > 0)
      maxSentData = Math.min(maxSentData, limits.maxSentData);
    return;
  }
  // An explicit service refusal before MPC starts is an absent optional proof,
  // not a failed archived response. Older verifiers may not expose this route.
  if (![429, 502, 503, 504].includes(response.status)) return;
  resourceFailure = `TLSNotary verifier is unavailable (HTTP ${response.status}); no proof was created.`;
  let failure;
  try {
    failure = await response.json();
  } catch {
    throw new Error(resourceFailure);
  }
  if (typeof failure.error === "string") {
    resourceFailure = failure.error.slice(0, 240);
  }
  throw new Error(resourceFailure);
}

function emitTerminalArchiveResult(status, outputStr) {
  if (terminalRecordEmitted) return;
  terminalRecordEmitted = true;
  emitArchiveResultRecord(status, outputStr);
}
function expectedAbsenceMessage(error) {
  if (resourceFailure) return resourceFailure;
  const message = String(error.message || error);
  if (/maximum number of streams reached|TooManyStreams/i.test(message))
    return "TLSNotary cannot authenticate this response within the verifier's simultaneous-task limit; no proof was created.";
  // WHY: these exact record-layer refusals identify configured transcript caps.
  // Other protocol errors, crashes and deadlines keep their failed outcome.
  if (message === "TLSNotary response limit exceeded." ||
      message.includes("record layer error: attempted to receive more data than was configured, increase `max_recv`"))
    return `TLSNotary response exceeds the configured size limit (TLSNOTARY_MAX_RECV_BYTES=${maxRecvData}); no proof was created.`;
  if (message === "TLSNotary request limit exceeded." ||
      message.includes("record layer error: attempted to send more data than was configured, increase `max_sent`"))
    return `TLSNotary request exceeds the configured size limit (TLSNOTARY_MAX_SENT_BYTES=${maxSentData}); no proof was created.`;
  return null;
}
async function windowIdFor(target) {
  const targetId = chrome.getTargetIdFromTarget(target);
  if (!targetId) return null;
  const window = await chrome.sendBrowserCommand(browser, "Browser.getWindowForTarget", {
    targetId,
  });
  return window.windowId;
}
async function isManagedWindowTarget(target) {
  if (
    !existingTargets ||
    !existingWindowIds ||
    existingTargets.has(target) ||
    target.type() !== "page" ||
    target.url() !== managedWindowUrl
  )
    return false;
  const windowId = await windowIdFor(target).catch(() => null);
  return windowId != null && !existingWindowIds.has(windowId);
}
function cleanup() {
  if (!cleanupPromise) {
    // Deadline cleanup closes the caller, which rejects the in-flight execCode
    // and lets capture() settle through this same cleanup path.
    cleanupPromise = (async () => {
      if (caller) await caller.close().catch(() => {});
      else if (browser && callerTargetId)
        await chrome.sendBrowserCommand(browser, "Target.closeTarget", {
          targetId: callerTargetId,
        }).catch(() => {});
      if (browser && existingTargets) {
        // The extension opens a separate authenticated page. Its normal done()
        // path closes that window, but an interrupted proof leaves it behind.
        // A concurrent tab can have the same URL; only the new popup window
        // belongs to this capture.
        for (const target of browser.targets()) {
          if (target === managedTarget || (await isManagedWindowTarget(target))) {
            await target.page().then((page) => page?.close()).catch(() => {});
          }
        }
      }
      // This extension instance belongs to this hook. Unloading also cancels any
      // active WASM proof and its managed auth window on timeout; Chrome stays alive.
      if (browser && extensionId)
        await chrome
          .sendBrowserCommand(browser, "Extensions.uninstall", {
            id: extensionId,
          })
          .catch(() => {});
      if (browser) await browser.disconnect();
      server?.closeAllConnections();
      server?.close();
      if (releaseLock) await releaseLock();
    })();
  }
  return cleanupPromise;
}
function pluginCode(url, verifierUrl, receiptId, managedWindowUrl) {
  const target = new URL(url);
  const pluginConfig = {
    name: "ArchiveBox private response proof",
    description:
      "Authenticate the main response using private SHA-256 commitments. No URL, cookies or response plaintext is disclosed.",
    requests: [
      {
        method: "GET",
        host: target.hostname,
        pathname: target.pathname,
        verifierUrl,
        proxyUrl:
          verifierUrl.replace(/^http/, "ws") +
          "/proxy?token=" +
          target.hostname +
          "&capture=" +
          receiptId,
      },
    ],
    // The ephemeral loopback page is the extension-owned window's blank shell.
    urls: [target.origin + "/*", managedWindowUrl],
    timeout: config.TLSNOTARY_TIMEOUT * 1000,
  };
  const options = {
    verifierUrl,
    proxyUrl:
      verifierUrl.replace(/^http/, "ws") +
      "/proxy?token=" +
      target.hostname +
      "&capture=" +
      receiptId,
    maxRecvData,
    maxSentData,
    handlers: [
      { type: "RECV", part: "PROTOCOL", action: "REVEAL" },
      {
        type: "RECV",
        part: "ALL",
        action: { kind: "HASH", algorithm: "SHA256" },
      },
    ],
  };
  return `const config=${JSON.stringify(pluginConfig)};
const url=${JSON.stringify(url)};
function main(){
 const [request]=useHeaders(items=>items.filter(h=>h.url===url&&h.method==='GET').slice(-1));
 const running=useState('running',false);
 useEffect(()=>{openWindow(${JSON.stringify(managedWindowUrl)},{width:1024,height:768}).catch(error=>done(JSON.stringify({ok:false,error:String(error)})));},[]);
 useEffect(()=>{if(request&&!running){setState('running',true);run(request);}},[!!request,running]);
 return div({},['Authenticating the main response privately…']);
}
async function run(request){try{
 const headers={};for(const h of request.requestHeaders){if(!h.name.startsWith(':'))headers[h.name.toLowerCase()]=h.value;}
 headers.host=${JSON.stringify(
   target.hostname
 )};headers['accept-encoding']='gzip';headers.connection='close';delete headers['content-length'];
 const result=await prove({url,method:'GET',headers},${JSON.stringify(
   options
 )});
 done(JSON.stringify({ok:true,result}));
}catch(error){done(JSON.stringify({ok:false,error:String(error)}));}}
export default {config,main};`;
}
async function capture() {
  fs.mkdirSync(output, { recursive: true, mode: 0o700 });
  const prepared = JSON.parse(
    fs.readFileSync(path.join(config.CRAWL_DIR, "tlsnotary/extension.json"))
  );
  const connection = await chrome.connectToPage({
    chromeSessionDir: path.join(config.SNAP_DIR, "chrome"),
    requireTargetId: true,
    requireBrowserReady: true,
    waitForNavigationComplete: true,
    timeoutMs: config.TLSNOTARY_TIMEOUT * 1000,
  });
  browser = connection.browser;
  const url = connection.page.url();
  if (new URL(url).protocol !== "https:")
    throw new Error("TLSNotary requires an HTTPS document");
  if (new URL(url).port)
    throw new Error("TLSNotary supports HTTPS on port 443 only");
  // Capture the completed snapshot target before signaling readiness. A proof
  // may wait behind another snapshot's proof while background cleanup closes
  // its original tab. From this point it only needs the shared browser and URL.
  emitProcessReady("tlsnotary capture started");
  releaseLock = await chrome.acquireSessionLock(
    path.join(config.CRAWL_DIR, "tlsnotary/capture.lock"),
    config.TLSNOTARY_TIMEOUT * 1000
  );
  const verifierUrl = config.TLSNOTARY_VERIFIER_URL.replace(/\/$/, "");
  const endpoint = new URL(verifierUrl);
  if (
    endpoint.protocol !== "https:" &&
    !(endpoint.protocol === "http:" &&
      ["localhost", "127.0.0.1", "host.docker.internal", "gateway"].includes(
        endpoint.hostname
      ))
  )
    throw new Error("Verifier endpoint requires HTTPS");
  await checkVerifierAdmission(verifierUrl);
  logPhase("lock+connect+admission");
  // Admit only proofs that can finish above the stop reserve (see memory.cjs).
  requireProofMemory(PROOF_START_HEADROOM, "start");
  const original = chrome.findExtensionMetadataByName(
    connection.extensions || [],
    "tlsnotary"
  );
  const stateFile = path.join(config.CRAWL_DIR, "tlsnotary/browser-state.json");
  const state = fs.existsSync(stateFile)
    ? JSON.parse(fs.readFileSync(stateFile))
    : {};
  if (original?.id && state.endpoint !== browser.wsEndpoint()) {
    await chrome.sendBrowserCommand(browser, "Extensions.uninstall", {
      id: original.id,
    });
    fs.writeFileSync(
      stateFile,
      JSON.stringify({ endpoint: browser.wsEndpoint() })
    );
  }
  await chrome.loadUnpackedExtensionsIntoBrowser(browser, [prepared]);
  extensionId = prepared.id;
  if (!extensionId) throw new Error("TLSNotary extension did not load");
  server = http.createServer((req, res) => {
    res.writeHead(200, { "Content-Type": "text/html" });
    res.end(
      "<!doctype html><title>ArchiveBox TLSNotary</title><p>Private response verification</p>"
    );
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  // Chrome gives same-window tabs the active snapshot as their opener. AWP
  // inherits that recorder and reloads our caller mid-request. A separate
  // window has no opener while retaining this browser's persona and extension.
  managedWindowUrl = `http://127.0.0.1:${server.address().port}/`;
  ({ targetId: callerTargetId } = await chrome.openTabInChromeSession({
    cdpUrl: browser.wsEndpoint(),
    puppeteer: chrome.resolvePuppeteerModule(),
    initialUrl: managedWindowUrl,
    newWindow: true,
    timeoutMs: 10000,
  }));
  const callerTarget = await browser.waitForTarget(
    target => chrome.getTargetIdFromTarget(target) === callerTargetId,
    { timeout: 10000 },
  );
  caller = await callerTarget.page();
  // This private caller is outside the snapshot's consolelog target. Keep its
  // failures visible without recording page contents, request headers or queries.
  let callerFailures = 0;
  caller.on("requestfailed", (request) => {
    if (callerFailures++ < 8) console.error(`[tlsnotary] caller request failed: ${request.url().split(/[?#]/, 1)[0].slice(0, 300)} ${request.failure()?.errorText}`);
  });
  caller.on("pageerror", (error) => {
    if (callerFailures++ < 8) console.error(`[tlsnotary] caller script error: ${error.name}`);
  });
  // Interval polling, not puppeteer's default requestAnimationFrame polling:
  // in a crawl-shared browser other snapshots bring their own tabs to the
  // front, hiding this page. A hidden page runs no animation frames, so if the
  // extension's content script injects window.tlsn after the first check (it
  // runs at document_idle and loads its API script asynchronously, late on a
  // busy host) the wait never re-checks and times out after 10s.
  await caller.waitForFunction(() => !!window.tlsn, { timeout: 10000, polling: 100 });
  logPhase("extension ready");
  const receiptId = crypto.randomBytes(32).toString("hex");
  console.error(
    "[tlsnotary] capture correlation",
    crypto.createHash("sha256").update(receiptId).digest("hex").slice(0, 12)
  );
  existingTargets = new Set(browser.targets());
  existingWindowIds = new Set();
  for (const target of existingTargets) {
    if (target.type() !== "page") continue;
    const windowId = await windowIdFor(target).catch(() => null);
    if (windowId != null) existingWindowIds.add(windowId);
  }
  requireProofMemory(PROOF_STOP_HEADROOM, "proof");
  memoryMonitor = setInterval(() => {
    if (stopped || cleanupPromise) return;
    try {
      requireProofMemory(PROOF_STOP_HEADROOM, "proof");
    } catch (_) {
      stopped = true;
      // Closing this hook's caller and extension rejects the active proof;
      // the shared Chrome browser and original snapshot target remain open.
      cleanup().catch(() => {});
    }
  }, 250);
  async function checkVerifier() {
    try {
      // A remote verifier may run out of memory while this client has plenty.
      // Socket termination alone can leave the SDK's execCode unresolved.
      const response = await fetch(verifierUrl + "/receipts/" + receiptId, {
        signal: AbortSignal.timeout(3000),
      });
      if (response.status === 413) {
        const failure = await response.json();
        if (["TLSNotary request limit exceeded.", "TLSNotary response limit exceeded."].includes(failure.error)) {
          resourceFailure = expectedAbsenceMessage(new Error(failure.error));
          stopped = true;
          await cleanup();
        }
      }
      if (response.status === 422 || response.status === 502) {
        const failure = await response.json();
        if (failure.error === "TLSNotary verifier rejected this proof.") {
          verifierFailure = failure.error;
          stopped = true;
          await cleanup();
        }
      }
      if (response.status === 503) {
        const failure = await response.json();
        // Only documented service/resource failures qualify as absence. An
        // unrecognized proof error must still fail rather than hide corruption.
        if ([
          "TLSNotary verifier stopped this proof because its server is low on memory.",
          "TLSNotary could not connect to the verifier.",
        ].includes(failure.error)) {
          resourceFailure = failure.error.slice(0, 240);
          stopped = true;
          await cleanup();
        }
      }
    } catch (error) {
      // This observer does not establish success; signed receipt verification
      // below remains mandatory even when a status request cannot be read.
      console.error(`[tlsnotary] verifier status unavailable: ${error.message}`);
    }
  }
  let checkingVerifier;
  verifierMonitor = setInterval(() => {
    if (stopped || cleanupPromise || checkingVerifier) return;
    checkingVerifier = checkVerifier().finally(() => {
      checkingVerifier = null;
    });
  }, 1000);
  const targetPromise = browser.waitForTarget(
    (t) =>
      t.url().startsWith(`chrome-extension://${extensionId}/`) &&
      t.url().includes("confirm"),
    { timeout: 15000 }
  );
  const resultPromise = caller.evaluate(
    (code, receiptId) =>
      window.tlsn.execCode(code, { sessionData: { mode: "Mpc", receiptId } }),
    pluginCode(url, verifierUrl, receiptId, managedWindowUrl),
    receiptId
  );
  resultPromise.catch(() => {});
  const confirmation = await targetPromise;
  const requestId = new URL(confirmation.url()).searchParams.get("requestId");
  if (!requestId) throw new Error("Extension confirmation omitted request ID");
  // Use the pinned extension's own approval RPC, without selectors or clicks.
  // Send from its offscreen document: approval closes the popup, while this
  // execution context stays alive to receive the background worker's reply.
  // Puppeteer also exposes a tab with this URL. Only the document target
  // has a JavaScript execution context.
  const offscreen = await browser.waitForTarget(
    (target) =>
      target.type() === "background_page" &&
      target.url() === `chrome-extension://${extensionId}/offscreen.html`,
    { timeout: 10000 }
  );
  const approvalSession = await offscreen.createCDPSession();
  try {
    const result = await approvalSession.send("Runtime.evaluate", {
      expression: `chrome.runtime.sendMessage(${JSON.stringify({
        type: "PLUGIN_CONFIRM_RESPONSE",
        requestId,
        mode: "all-session",
      })})`,
      awaitPromise: true,
      returnByValue: true,
    });
    if (result.exceptionDetails)
      throw new Error("Extension approval RPC failed");
  } finally {
    await approvalSession.detach();
  }
  // The extension captures request headers only from a network request. A
  // cached managed-window navigation has no headers event, leaving prove()
  // waiting until the hook deadline. Reload only that window from the network.
  const managedDeadline = Date.now() + 10000;
  while (Date.now() < managedDeadline && !stopped && !managedTarget) {
    for (const target of browser.targets()) {
      if (await isManagedWindowTarget(target)) {
        managedTarget = target;
        break;
      }
    }
    if (!managedTarget) await new Promise((resolve) => setTimeout(resolve, 100));
  }
  if (managedTarget) {
    const managedPage = await managedTarget.page();
    const session = await managedTarget.createCDPSession();
    let substituted = false;
    let interceptionError;
    try {
      await session.send("Network.enable");
      await session.send("Network.setCacheDisabled", { cacheDisabled: true });
      await session.send("Fetch.enable", {
        patterns: [{ resourceType: "Document", requestStage: "Response" }],
      });
      session.on("Fetch.requestPaused", async (request) => {
        try {
          if (request.responseStatusCode >= 300 && request.responseStatusCode < 400) {
            await session.send("Fetch.continueRequest", { requestId: request.requestId });
          } else {
            // The real navigation exposes the browser's cookie/auth headers to
            // useHeaders(). Its body is unnecessary once the response arrives.
            await session.send("Fetch.fulfillRequest", {
              requestId: request.requestId,
              responseCode: 200,
              responseHeaders: [
                { name: "Content-Type", value: "text/html" },
                { name: "Cache-Control", value: "no-store" },
              ],
              body: Buffer.from("<!doctype html><title>TLSNotary</title>").toString("base64"),
            });
            substituted = true;
          }
        } catch (error) {
          interceptionError = error;
          await session.send("Fetch.failRequest", {
            requestId: request.requestId,
            errorReason: "Aborted",
          }).catch(() => {});
        }
      });
      await managedPage.goto(url, { waitUntil: "domcontentloaded" });
      if (interceptionError) throw interceptionError;
      if (!substituted) throw new Error("Managed window response was not intercepted");
    } finally {
      await session.send("Fetch.disable").catch(() => {});
      // The extension can close its managed page while Fetch.disable is in
      // flight. Chrome already detached that session when it closed the page.
      if (!session.detached) await session.detach();
    }
  } else throw new Error("Extension-managed window did not open");
  console.error("[tlsnotary] request headers captured; proof in progress");
  logPhase("approval+headers");
  let result;
  try {
    const raw = await resultPromise;
    logPhase("mpc proof");
    result = typeof raw === "string" ? JSON.parse(raw) : raw;
    if (!result.ok)
      throw new Error(
        "Extension proof failed: " + String(result.error).slice(0, 240)
      );
  } catch (error) {
    // A proxy refusal can close the proof socket between status polls.
    // Read the final gateway result before classifying a generic SDK error.
    if (checkingVerifier) await checkingVerifier;
    if (!stopped) await checkVerifier();
    throw error;
  }
  const local = result.result.localProof;
  if (!local || local.openings.recv.length !== 1 || local.openings.sent.length)
    throw new Error("Extension did not export one private response commitment");
  const response = Buffer.from(local.recv),
    opening = local.openings.recv[0];
  // Older gateways may sign a few extra bytes allowed by the SDK's
  // record budget. Never save an oversized response or a truncated proof.
  if (response.length > maxRecvData) throw new Error("TLSNotary response limit exceeded.");
  const receiptDeadline = Date.now() + 10000;
  let receipt;
  while (Date.now() < receiptDeadline) {
    const r = await fetch(verifierUrl + "/receipts/" + receiptId, {
      signal: AbortSignal.timeout(3000),
    });
    if (r.ok) {
      receipt = await r.json();
      break;
    }
    if (r.status === 413) {
      const failure = await r.json();
      if (failure.error === "TLSNotary request limit exceeded.") throw new Error(failure.error);
    }
    if (r.status !== 404) throw new Error("Receipt service rejected capture");
    await new Promise((r) => setTimeout(r, 200));
  }
  if (!receipt) throw new Error("Verifier did not issue a signed receipt");
  logPhase("receipt");
  receipt.blinder = Buffer.from(opening.blinder).toString("base64");
  const { verifyReceipt, TRUSTED_PUBLIC_KEY } = await import(
    "./hub/web/verify.mjs"
  );
  const trustedKey = config.TLSNOTARY_TRUSTED_KEY || TRUSTED_PUBLIC_KEY;
  const verified = await verifyReceipt(receipt, response, trustedKey);
  if (verified.server_name !== new URL(url).hostname)
    throw new Error("Signed server identity differs from Chrome document");
  if (stopped) throw new Error("Capture cancelled");
  writeFileAtomic(path.join(output, "response.http"), response);
  writeFileAtomic(path.join(output, "receipt.json"), JSON.stringify(receipt));
  writeFileAtomic(
    path.join(output, "metadata.json"),
    JSON.stringify({
      server_name: verified.server_name,
      time: verified.time,
      status: verified.status,
      bytes: response.length,
      receipt_bytes: Buffer.byteLength(JSON.stringify(receipt)),
      extension_version: prepared.version,
      verifier_url: verifierUrl,
      receipt_id: receiptId,
      mode: "Mpc",
    })
  );
  emitTerminalArchiveResult("succeeded", "tlsnotary/receipt.json");
}
(async () => {
  if (!config.TLSNOTARY_ENABLED) {
    emitArchiveResultRecord("skipped", "TLSNOTARY_ENABLED=False");
    return;
  }
  const timer = setTimeout(() => {
    deadlineExceeded = true;
    stopped = true;
    // Leave the runner time to reap the hook, even if CDP cleanup is stuck.
    const finish = () => {
      emitTerminalArchiveResult(
        "failed",
        "TLSNotary capture deadline exceeded",
      );
      process.exit(1);
    };
    const cleanupDeadline = setTimeout(finish, 1000);
    cleanup().finally(() => {
      clearTimeout(cleanupDeadline);
      finish();
    });
  }, config.TLSNOTARY_TIMEOUT * 1000 - 1500);
  try {
    await capture();
  } catch (error) {
    // The deadline handler owns the result. Closing the caller during
    // cleanup also rejects the pending CDP call with "Target closed".
    if (deadlineExceeded) return;
    const expectedMessage = expectedAbsenceMessage(error);
    const expectedAbsence = expectedMessage !== null;
    const message = expectedMessage || verifierFailure || "TLSNotary extension capture failed; see hook log";
    console.error(`[tlsnotary] ${expectedAbsence ? "WARNING: " + message : verifierFailure || error.message}`);
    if (!expectedAbsence && caller) {
      console.error(`[tlsnotary] caller state ${JSON.stringify({
        closed: caller.isClosed(),
        url: caller.url().split(/[?#]/, 1)[0].slice(0, 300),
        browserConnected: browser?.connected,
        extensionTargets: browser?.targets().filter(target =>
          target.url().startsWith(`chrome-extension://${extensionId}/`)
        ).map(target => ({type: target.type(), path: target.url().split(/[?#]/, 1)[0].slice(0, 300)})).slice(0, 8),
      })}`);
    }
    // Puppeteer and fetch keep the underlying protocol/network failure on
    // error.cause; "see hook log" must actually lead to it.
    for (let cause = error.cause; cause; cause = cause.cause) {
      console.error(`[tlsnotary] caused by ${cause.name || "Error"}: ${cause.message || cause}`);
    }
    emitTerminalArchiveResult(
      expectedAbsence ? "noresults" : "failed",
      message
    );
    process.exitCode = expectedAbsence ? 0 : 1;
  } finally {
    clearTimeout(timer);
    if (memoryMonitor) clearInterval(memoryMonitor);
    if (verifierMonitor) clearInterval(verifierMonitor);
    await cleanup();
  }
})();
