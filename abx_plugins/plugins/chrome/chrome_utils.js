#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries node
/**
 * Chrome Browser Session Utilities
 *
 * Handles launching browser sessions and loading already-installed extensions via CDP.
 * Ported from the TypeScript implementation in archivebox.ts
 */

const { startupValidationError } = require("./startup_diagnostic.js");
const fs = require("fs");
const path = require("path");
const os = require("os");
const crypto = require("crypto");
const { pipeline } = require("node:stream/promises");
const http = require("http");
const net = require("net");
const { spawn, execFileSync } = require("child_process");

// Import generic helpers from base plugin
const {
  getEnv,
  getEnvBool,
  getEnvInt,
  getEnvArray,
  getSnapDir,
  getCrawlDir,
  getLibDir,
  getPersonasDir,
  getNodeModulesDir,
  ensureNodeModuleResolution,
  parseArgs,
  writeFileAtomic,
  loadConfig,
} = require("../base/utils.js");
const {
  isAutomaticUserAgent,
  chromeRuntimeRoot,
  getChromeUserAgentCachePath,
  parseChromiumUserAgentVersion,
  replaceChromeUserAgentVersion,
} = require("./user_agent.js");

ensureNodeModuleResolution(module);

const exportFocusSessions = new WeakMap();

async function captureOriginalResponseBodies(page, {
  resourceTypes = null,
  session: suppliedSession = null,
  directory: sharedDirectory = null,
  documents = true,
  durableCollector: sharedCollector = null,
  pdfUrls: sharedPdfUrls = null,
  cachedBodies: sharedCachedBodies = null,
  errorPageRequests = new Set(),
} = {}) {
  // Renderer response buffers apply MIME-driven decoding, corrupting binary
  // downloads mislabeled as text. Inline PDFs become viewer HTML too.
  // Preserve raw bytes from the original request without refetching resources.
  // Ordinary documents retain Network's text handling: Fetch body reads hold
  // navigation until EOF, preventing streamed HTML from rendering as it arrives.
  const session = suppliedSession || page.mainFrame().client;
  // Durable mode redirects body reads to Chrome's network-service collector,
  // which does not contain ServiceWorker/CacheStorage responses. Keep it on a
  // separate session so the ordinary renderer can still supply those bytes;
  // share the collector for network bodies even after their renderer detaches.
  const durableCollector = resourceTypes
    ? sharedCollector || await page.createCDPSession()
    : null;
  const whileAttached = async (client, work) => {
    // Chrome reports a detached parent without necessarily reporting every
    // nested session. Puppeteer's child setup callbacks can then remain pending
    // forever. Bound setup/teardown to the lifetime of its actual owners, not
    // a timeout or private Puppeteer callback mutation. Response body reads and
    // saved-file writes are deliberately outside this cancellation boundary.
    const owners = new Set();
    let owner = client;
    while (owner && !owners.has(owner)) {
      owners.add(owner);
      owner = owner.parentSession();
    }
    const connection = client.connection();
    let onDetached;
    const closed = new Promise((resolve) => {
      onDetached = (detached) => {
        if (!detached || owners.has(detached)) resolve(false);
      };
      connection.on("sessiondetached", onDetached);
      page.browser().once("disconnected", onDetached);
      if ([...owners].some((item) => item.detached)) onDetached();
    });
    try {
      return await Promise.race([closed, work.then(() => true)]);
    } finally {
      connection.off("sessiondetached", onDetached);
      page.browser().off("disconnected", onDetached);
    }
  };
  const listeners = [];
  const listen = (event, callback) => {
    session.on(event, callback);
    listeners.push([event, callback]);
  };
  let observedHttp = false;
  listen("Network.requestWillBeSent", ({ request, requestId, documentURL }) => {
    // Chromium reports its error page assets as successful responses, even
    // for a failed navigation. Use the document URL at request time because
    // data URLs also occur in real pages and the frame can navigate again.
    if (documentURL.startsWith("chrome-error:") || request.url.startsWith("chrome-error:")) {
      errorPageRequests.add(requestId);
      return;
    }
    if (/^https?:\/\//i.test(request.url)) observedHttp = true;
  });
  const bodies = new Map();
  const streams = new Map();
  // Blink can reuse a resource in another frame after discarding its CDP body.
  // All readers for this page share exact response identities and local files;
  // a URL alone cannot distinguish authenticated or Vary-selected responses.
  const cachedBodies = sharedCachedBodies || new Map();
  const readCachedServiceWorkerBody = async (stream) => {
    if (!stream.fromServiceWorker || stream.method !== "GET" || !stream.frameId ||
        !stream.cacheStorageCacheName ||
        stream.serviceWorkerResponseSource !== "cache-storage") return null;
    const { storageKey } = await session.send("Storage.getStorageKey", {
      frameId: stream.frameId,
    });
    const { caches } = await session.send("CacheStorage.requestCacheNames", {
      storageKey,
    });
    const matchingCaches = caches.filter(
      (cache) => cache.cacheName === stream.cacheStorageCacheName,
    );
    if (matchingCaches.length !== 1) return null;
    // requestCachedResponse performs CacheStorage's normal Vary-aware match.
    const requestHeaders = Object.entries(stream.requestHeaders || {}).map(
      ([name, value]) => ({ name, value: String(value) }),
    );
    const { response } = await session.send("CacheStorage.requestCachedResponse", {
      cacheId: matchingCaches[0].cacheId,
      requestURL: stream.url,
      requestHeaders,
    });
    if (typeof response?.body !== "string") return null;
    return Buffer.from(response.body, "base64");
  };
  const headerIdentity = (headers) => Object.entries(headers || {})
    .map(([name, value]) => [name.toLowerCase(), value]).sort(([a], [b]) => a.localeCompare(b));
  listen("Network.requestServedFromCache", ({ requestId }) => {
    const stream = streams.get(requestId);
    if (stream) stream.cached = true;
  });
  listen("Network.responseReceived", (event) => {
    const stream = streams.get(event.requestId);
    if (!stream) return;
    stream.fromServiceWorker = Boolean(event.response.fromServiceWorker);
    stream.frameId = event.frameId || stream.frameId;
    stream.cacheStorageCacheName = event.response.cacheStorageCacheName;
    stream.serviceWorkerResponseSource = event.response.serviceWorkerResponseSource;
    const responseHeaders = headerIdentity(event.response.headers);
    const headers = new Map(responseHeaders);
    // Chrome can deliver fetch().blob() straight to the blob store without
    // sending any Network.dataReceived events. Only an unencoded response
    // has a Content-Length that measures the bytes we archive.
    if (event.response.status === 200 && stream.method === "GET" &&
        (stream.resourceType === "Fetch" || stream.resourceType === "XHR") &&
        !headers.has("content-encoding") && !headers.has("transfer-encoding")) {
      stream.contentLength = Number(headers.get("content-length"));
    }
    const requestHeaders = new Map(headerIdentity(stream.requestHeaders));
    // CDP omits transport-added Accept-Encoding, including on the original
    // request. These bodies are decoded; the selected Content-Encoding still
    // must match as part of the complete response-header identity below.
    const vary = (headers.get("vary") || "").toLowerCase().split(",").map((name) => name.trim()).filter((name) => name && name !== "accept-encoding");
    if (vary.includes("*")) return;
    const observableVary = vary.every((name) => requestHeaders.has(name));
    // MHTML serialization's EmulateLoadStartedForInspector creates a URL-only
    // request for an existing FontResource. It retains that resource's original
    // network timing, connection and response headers, but omits Origin etc.
    // Identify the observed response itself; never infer missing request headers.
    const { responseTime, connectionId, timing, fromServiceWorker } = event.response;
    const transportIdentity = !fromServiceWorker &&
      [responseTime, connectionId, timing?.requestTime].every((value) => Number.isFinite(value) && value > 0)
      ? JSON.stringify(["response", stream.url, stream.method, event.response.status,
        responseHeaders, responseTime, connectionId, timing]) : null;
    if (!stream.cached && transportIdentity) cachedBodies.set(transportIdentity, stream);
    if (!observableVary) {
      const previous = stream.cached && transportIdentity && cachedBodies.get(transportIdentity);
      const previousHeaders = previous && new Map(headerIdentity(previous.requestHeaders));
      if (previous && vary.every((name) => !requestHeaders.has(name) || requestHeaders.get(name) === previousHeaders.get(name))) {
        stream.previousResponse = previous;
      }
      return;
    }
    const identity = JSON.stringify([stream.url, stream.method, event.response.status,
      vary.map((name) => [name, requestHeaders.get(name)]), responseHeaders]);
    if (stream.cached) stream.previousResponse = cachedBodies.get(identity);
    if (!stream.previousResponse) cachedBodies.set(identity, stream);
  });
  // Spool raw chunks to local scratch instead of retaining concurrent bodies
  // or decoding them according to potentially incorrect server MIME headers.
  listen("Network.dataReceived", (event) => {
    const stream = streams.get(event.requestId);
    if (!stream || stream.error) return;
    stream.receivedBytes += event.dataLength;
    if (!event.data) return;
    try {
      fs.appendFileSync(stream.filename, Buffer.from(event.data, "base64"));
    } catch (error) {
      stream.error = error;
    }
  });
  listen("Network.loadingFinished", ({ requestId }) => streams.get(requestId)?.finish());
  listen("Network.loadingFailed", ({ requestId, errorText }) => {
    errorPageRequests.delete(requestId);
    const stream = streams.get(requestId);
    if (stream) {
      stream.error = new Error(errorText);
      stream.finish();
    }
  });
  const onClosed = () => {
    for (const stream of streams.values()) {
      if (stream.complete) continue;
      stream.error ||= new Error("Chrome disconnected before response capture completed");
      stream.finish();
    }
  };
  page.once("close", onClosed);
  page.browser().once("disconnected", onClosed);
  // Chrome moves inline PDF viewing into a child target. Its synthetic viewer
  // navigation has no wire response, even when observed by a different reader.
  const pdfUrls = sharedPdfUrls || new Set();
  const wireDocuments = new Set();
  const pending = new Set();
  let directory = sharedDirectory;
  if (resourceTypes) {
    directory ||= await fs.promises.mkdtemp(path.join(getEnv("TMP_DIR", os.tmpdir()), "response-bodies-"));
    // The browser's bounded raw-byte cache covers synchronous XHRs, which
    // finish before their blocked renderer can enable a stream. Ordinary and
    // large responses stream to disk instead of accumulating body buffers.
    listen("Network.requestWillBeSent", (event) => {
      if (errorPageRequests.has(event.requestId) || !/^https?:\/\//i.test(event.request.url) ||
          !event.type || event.type === "Document" ||
          (resourceTypes.length && !resourceTypes.includes(event.type.toLowerCase()))) return;
      const filename = path.join(directory, crypto.randomUUID());
      const stream = {
        filename,
        receivedBytes: 0,
        resourceType: event.type,
        url: event.request.url,
        method: event.request.method,
        requestHeaders: event.request.headers,
        frameId: event.frameId,
      };
      stream.done = new Promise((resolve) => { stream.finish = () => { stream.complete = true; resolve(); }; });
      streams.set(event.requestId, stream);
      fs.writeFileSync(filename, "");
      // Never pause a response while waiting for the renderer: synchronous
      // XHR blocks that renderer until the very response we paused arrives.
      stream.ready = session.send("Network.streamResourceContent", { requestId: event.requestId }).then(
        ({ bufferedData }) => {
          fs.appendFileSync(filename, Buffer.from(bufferedData, "base64"));
        },
        (error) => {
          if (!stream.complete) throw error;
        },
      );
      stream.ready.catch((error) => { stream.error = error; stream.finish(); });
      stream.saved = Promise.all([stream.ready, stream.done]).then(async () => {
        if (stream.error) throw stream.error;
        // Use the existing raw body reader and its length check when Chrome
        // reported no chunks for a known nonempty response.
        if (!stream.receivedBytes && Number.isSafeInteger(stream.contentLength) && stream.contentLength > 0) {
          stream.receivedBytes = stream.contentLength;
        }
        if (fs.statSync(filename).size === stream.receivedBytes) return;
        // Chrome drops raw bytes for resources reused from its memory cache. Reuse
        // only this page's identical earlier response, never refetch it.
        if (stream.previousResponse) {
          await stream.previousResponse.saved;
          if (fs.statSync(stream.previousResponse.filename).size !== stream.receivedBytes) {
            throw new Error("Cached response byte count differs from its captured response");
          }
          stream.filename = stream.previousResponse.filename;
          return;
        }
        // Network.getResponseBody can re-encode CacheStorage text responses.
        // Read the exact cached body through CDP when Chrome has no streamed
        // bytes, using the frame's storage partition and the original headers.
        let cachedBody;
        try {
          cachedBody = await readCachedServiceWorkerBody(stream);
        } catch (error) {
          stream.cacheStorageError = error;
        }
        if (cachedBody && cachedBody.length === stream.receivedBytes) {
          await fs.promises.writeFile(filename, cachedBody);
          return;
        }
        if (cachedBody) {
          stream.cacheStorageError = new Error(
            `CacheStorage body length differs from the response: expected ${stream.receivedBytes}, received ${cachedBody.length}`,
          );
        }
        // Spool completed bodies before the remote output queue can delay them
        // and let newer responses evict their raw bytes from Chrome's cache.
        // Durable bodies belong to the root session's collector. The owning
        // renderer can detach immediately after receiving the complete body.
        const result = await (stream.fromServiceWorker ? session : durableCollector).send("Network.getResponseBody", { requestId: event.requestId });
        const body = Buffer.from(result.body, result.base64Encoded ? "base64" : "utf8");
        if (body.length !== stream.receivedBytes) {
          const cacheError = stream.cacheStorageError
            ? `; CacheStorage lookup failed: ${stream.cacheStorageError.message}`
            : "";
          throw new Error(`Original response bytes unavailable: expected ${stream.receivedBytes}, received ${body.length}${cacheError}`);
        }
        await fs.promises.writeFile(filename, body);
      });
      stream.saved.catch((error) => { stream.error = error; });
    });
  }
  listen("Fetch.requestPaused", (event) => {
    if (event.resourceType === "Document") wireDocuments.add(event.networkId);
    const work = (async () => {
      const header = (name) => event.responseHeaders?.find(
        (item) => item.name.toLowerCase() === name
      )?.value || "";
      try {
        const isPdf = header("content-type").split(";")[0].trim() === "application/pdf";
        if (event.resourceType === "Document" && isPdf &&
            !/\battachment\b/i.test(header("content-disposition")) &&
            event.responseStatusCode >= 200 && event.responseStatusCode < 300) {
          if (isPdf) pdfUrls.add(event.request.url);
          // Inline PDFs become synthetic viewer documents after commit, so
          // preserve the original body before Chrome substitutes that viewer.
          const result = await session.send("Fetch.getResponseBody", { requestId: event.requestId });
          // Keep only paths while the ordinary response writer drains its queue.
          directory ||= fs.promises.mkdtemp(path.join(getEnv("TMP_DIR", os.tmpdir()), "pdf-responses-"));
          const filename = path.join(await directory, crypto.randomUUID());
          await fs.promises.writeFile(filename, Buffer.from(result.body, result.base64Encoded ? "base64" : "utf8"));
          bodies.set(event.networkId, filename);
        }
      } catch (error) {
        const stream = streams.get(event.networkId);
        if (stream) {
          stream.error = error;
          stream.finish();
        }
        bodies.set(event.networkId, error);
      } finally {
        await session.send("Fetch.continueResponse", { requestId: event.requestId });
      }
    })();
    pending.add(work);
    work.catch((error) => bodies.set(event.networkId, error)).finally(() => pending.delete(work));
  });
  // Puppeteer attaches isolated child-frame sessions before resuming them.
  // Register all listeners and send setup commands synchronously in that event,
  // so the child's first response is captured by its owning session too.
  const setup = [];
  if (resourceTypes) {
    setup.push(session.send("Network.enable"));
  }
  if (documents) setup.push(session.send("Fetch.enable", { patterns: [{ resourceType: "Document", requestStage: "Response" }] }));
  const children = new Map();
  const watched = new Map();
  const ownedCollectors = new Set();
  let closing = false;
  let setupError;
  const mainClient = page.mainFrame().client;
  const attach = (child, documents = true) => {
    if (children.has(child)) return;
    watch(child);
    const reader = captureOriginalResponseBodies(page, {
      resourceTypes, session: child, directory, documents, durableCollector,
      pdfUrls, cachedBodies, errorPageRequests,
    });
    children.set(child, reader);
    reader.catch(() => {}); // The owning request or close() reports setup errors.
  };
  const watch = (client) => {
    if (watched.has(client)) return;
    const onAttached = ({ sessionId, targetInfo }) => {
      // Workers have Network responses but no document Fetch domain.
      if (!["iframe", "worker", "shared_worker"].includes(targetInfo.type)) return;
      const child = client.connection()?.session(sessionId);
      if (child) attach(child, targetInfo.type === "iframe");
    };
    watched.set(client, onAttached);
    client.on("Target.attachedToTarget", onAttached);
  };
  const configureCollector = (client) => {
    ownedCollectors.add(client);
    const onAttached = ({ sessionId }) => {
      const child = client.connection()?.session(sessionId);
      if (!child) return;
      // Register each child's network profile under this collector's root
      // before it runs: synchronous XHR/short-lived workers can finish before
      // their renderer can stream bytes. Always release our debugger pause.
      const commandSession = closing ? client : child;
      const work = closing ? whileAttached(child, client.send("Target.detachFromTarget", { sessionId })) : (async () => {
        let attached = true;
        try {
          attached = await configureCollector(child);
        } finally {
          // A live setup failure must release its debugger pause. Ownership
          // loss needs no command: its vanished ancestry cannot be rediscovered.
          if (attached && !child.detached) await whileAttached(child, child.send("Runtime.runIfWaitingForDebugger"));
        }
      })();
      pending.add(work);
      work.catch((error) => {
        // Detach runs on the parent, while setup runs on the child. Chrome can
        // dispose the parent before acknowledging a detach; its child object
        // need not receive a separate disconnected event in Puppeteer.
        if (error.name !== "TargetCloseError" || !commandSession.detached) setupError ||= error;
      }).finally(() => pending.delete(work));
    };
    watched.set(client, onAttached);
    client.on("Target.attachedToTarget", onAttached);
    return whileAttached(client, Promise.all([
      client.send("Network.enable"),
      client.send("Network.configureDurableMessages", { maxTotalBufferSize: 100 * 1024 * 1024 }),
      client.send("Target.setAutoAttach", {
        autoAttach: true, waitForDebuggerOnStart: true, flatten: true,
        filter: [{ type: "iframe" }, { type: "worker" }, { type: "shared_worker" }],
      }),
    ]));
  };
  if (durableCollector && !sharedCollector) setup.push(configureCollector(durableCollector));
  if (!suppliedSession) {
    watch(mainClient);
    for (const frame of page.frames()) {
      if (frame.client !== mainClient) attach(frame.client);
    }
  }
  try {
    await whileAttached(session, Promise.all(setup));
  } catch (error) {
    if (!suppliedSession) {
      if (durableCollector && !durableCollector.detached) await durableCollector.detach();
      throw error;
    }
    // A short-lived child can close during setup. Retain its error for the
    // owning response, but still return its reader so cleanup can drain it.
    setupError = error;
  }
  return {
    async read(response, { fileBacked = false } = {}) {
      if (errorPageRequests.has(response.request().id)) return null;
      // Synthetic data/blob responses have no HTTP wire-body cache. Keep
      // Puppeteer's existing body handling for these browser-owned resources.
      if (!/^https?:\/\//i.test(response.url())) return undefined;
      observedHttp = true;
      if (setupError) throw setupError;
      if (!suppliedSession && response.request().client !== mainClient) {
        const reader = children.get(response.request().client);
        if (!reader) throw new Error("Response belongs to an unobserved Chrome child session");
        return (await reader).read(response, { fileBacked });
      }
      const id = response.request().id;
      let stream = streams.get(id);
      const resourceType = response.request().resourceType();
      if (!stream && resourceTypes && resourceType !== "document" &&
          (!resourceTypes.length || resourceTypes.includes(resourceType))) {
        // Puppeteer's requestfinished can precede this CDP session's queued
        // request events. Read its owning body store before deciding it was untracked.
        let result;
        let error;
        try {
          result = await (response.fromServiceWorker() ? session : durableCollector).send("Network.getResponseBody", { requestId: id });
        } catch (caught) {
          error = caught;
        }
        stream = streams.get(id);
        if (!stream) {
          if (error) throw error;
          return Buffer.from(result.body, result.base64Encoded ? "base64" : "utf8");
        }
      }
      if (stream) {
        await stream.saved;
        streams.delete(id);
        if (stream.error) throw stream.error;
        // Another frame may reuse these bytes after this response is saved.
        // Keep disk-backed bodies until the owning page collector closes.
        if (fileBacked) return { filename: stream.filename, size: stream.receivedBytes };
        return fs.promises.readFile(stream.filename);
      }
      if (bodies.get(id) instanceof Error) throw bodies.get(id);
      if (response.request().isNavigationRequest() && pdfUrls.has(response.url()) &&
          !wireDocuments.has(id)) return null;
      const filename = bodies.get(id);
      bodies.delete(id);
      if (filename instanceof Error) throw filename;
      // A genuine later HTML response at a previously PDF URL still has a
      // wire request above; preserve its normal renderer body handling.
      if (!filename) return undefined;
      const body = await fs.promises.readFile(filename);
      await fs.promises.unlink(filename);
      return body;
    },
    async close() {
      closing = true;
      // Detaching a parent does not dispose its nested Puppeteer sessions.
      // Release owned descendants first, otherwise their pending commands can
      // outlive the parent forever. Late attachments are detached above without
      // configuring more descendants. Detach through the owning parent: the
      // browser-level detach API cannot find nested auto-attached sessions.
      // Borrowed renderer sessions stay intact.
      for (const client of [...ownedCollectors].reverse()) {
        if (client === durableCollector || client.detached) continue;
        const parent = client.parentSession();
        if (!parent || parent.detached) continue;
        try {
          await whileAttached(client, parent.send("Target.detachFromTarget", { sessionId: client.id() }));
        } catch (error) {
          // The command belongs to the parent. Closing that owner already
          // releases its capture session, even if the child's local flag is stale.
          if (error.name !== "TargetCloseError" || !parent?.detached) setupError ||= error;
        }
      }
      if (durableCollector && !sharedCollector && !durableCollector.detached) {
        // Stop pausing new targets before removing their setup listeners.
        // Existing durable bodies remain owned by the root until readers drain.
        await durableCollector.send("Target.setAutoAttach", {
          autoAttach: false, waitForDebuggerOnStart: false, flatten: true,
        });
      }
      for (const [client, onAttached] of watched) client.off("Target.attachedToTarget", onAttached);
      const closed = await Promise.allSettled([...children.values()].map(async (reader) => (await reader).close()));
      page.off("close", onClosed);
      page.browser().off("disconnected", onClosed);
      await Promise.allSettled(pending);
      try {
        if (documents && !session.detached) await session.send("Fetch.disable");
      } catch (error) {
        if (!session.detached) throw error;
      }
      for (const [event, callback] of listeners) session.off(event, callback);
      onClosed();
      await Promise.allSettled([...streams.values()].map((stream) => stream.saved));
      if (durableCollector && !sharedCollector && !durableCollector.detached) await durableCollector.detach();
      if (directory && !sharedDirectory) await fs.promises.rm(await directory, { recursive: true, force: true });
      // An unused worker can exit during Network setup. Its destruction is
      // not a failed response; any owned HTTP work still reports the error.
      if (setupError && (setupError.name !== "TargetCloseError" || !session.detached || observedHttp)) throw setupError;
      const failed = closed.find((result) => result.status === "rejected");
      if (failed) throw failed.reason;
    },
  };
}

const CHROME_SESSION_REQUIRED_ERROR =
  "No Chrome session found (chrome plugin must run first)";
const CHROME_PROFILE_LOCK_FILES = [
  "SingletonLock",
  "SingletonSocket",
  "SingletonCookie",
  "DevToolsActivePort",
];

function parseChromiumVersion(output) {
  const match = String(output || "").match(/(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?/);
  if (!match) return null;
  return match.slice(1, 5).map((part) => parseInt(part || "0", 10));
}

function configuredChromeUserAgent(userAgent, version = "") {
  // Generic HTTP identities are not browser fingerprints.
  if (isAutomaticUserAgent(userAgent)) return "";
  return replaceChromeUserAgentVersion(userAgent, version);
}

// OS named by a UA string, as Chrome reports it in client hints and
// navigator.platform. Order matters: Android and ChromeOS UAs also say Linux.
const USER_AGENT_PLATFORMS = [
  [/Android/, "Android", "Linux armv81"],
  [/CrOS/, "Chrome OS", "Linux x86_64"],
  [/Windows/, "Windows", "Win32"],
  [/Mac OS X|Macintosh/, "macOS", "MacIntel"],
  [/Linux|X11/, "Linux", "Linux x86_64"],
];

function userAgentPlatform(userAgent) {
  const match = USER_AGENT_PLATFORMS.find(([pattern]) => pattern.test(userAgent || ""));
  return match ? { platform: match[1], navigatorPlatform: match[2] } : null;
}

function getOption(options, key, fallback) {
  return Object.prototype.hasOwnProperty.call(options, key) &&
    options[key] !== undefined
    ? options[key]
    : fallback;
}

function resolveChromeLaunchOptions(options = {}) {
  // Launchers pass a fresh identity. An eagerly evaluated fallback would
  // still start the previous session's identity reader during startup.
  const userAgent = getOption(options, "CHROME_USER_AGENT");
  const activePersona = getOption(options, "ACTIVE_PERSONA", getEnv("ACTIVE_PERSONA", "Default")) || "Default";
  const personaDir = path.join(getOption(options, "PERSONAS_DIR", getPersonasDir()), activePersona);
  return {
    CRAWL_DIR: path.resolve(getOption(options, "CRAWL_DIR", getCrawlDir())),
    CHROME_USER_DATA_DIR: path.resolve(getOption(options, "CHROME_USER_DATA_DIR", path.join(personaDir, "chrome_profile"))),
    CHROME_DOWNLOADS_DIR: path.resolve(getOption(options, "CHROME_DOWNLOADS_DIR", path.join(personaDir, "chrome_downloads"))),
    CHROMEWEBSTORE_EXTENSIONS_DIR: getOption(options, "CHROMEWEBSTORE_EXTENSIONS_DIR", "") || getExtensionsDir(),
    CHROME_RESOLUTION: getOption(
      options,
      "CHROME_RESOLUTION",
      getEnv("CHROME_RESOLUTION") || getEnv("RESOLUTION", "1440,2000")
    ),
    CHROME_USER_AGENT: userAgent === undefined
      ? getEnv("CHROME_USER_AGENT") || getEnv("USER_AGENT", "")
      : userAgent,
    CHROME_HEADLESS: getOption(
      options,
      "CHROME_HEADLESS",
      getEnvBool("CHROME_HEADLESS", getEnvBool("IN_DOCKER", false))
    ),
    CHROME_SANDBOX: getOption(
      options,
      "CHROME_SANDBOX",
      getEnvBool("CHROME_SANDBOX", !getEnvBool("IN_DOCKER", false))
    ),
    CHROME_CHECK_SSL_VALIDITY: getOption(
      options,
      "CHROME_CHECK_SSL_VALIDITY",
      getEnvBool(
        "CHROME_CHECK_SSL_VALIDITY",
        getEnvBool("CHECK_SSL_VALIDITY", true)
      )
    ),
    CHROME_ARGS: getOption(
      options,
      "CHROME_ARGS",
      getEnvArray("CHROME_ARGS", [])
    ),
    CHROME_ARGS_EXTRA: getOption(
      options,
      "CHROME_ARGS_EXTRA",
      getEnvArray("CHROME_ARGS_EXTRA", [])
    ),
  };
}

function getChromeSessionOptionsFromConfig(hookConfig = {}) {
  const CHROME_CDP_URL = String(hookConfig.CHROME_CDP_URL || "").trim();
  return {
    ...resolveChromeLaunchOptions(hookConfig),
    CHROME_CDP_URL,
    CHROME_IS_LOCAL: CHROME_CDP_URL
      ? false
      : hookConfig.CHROME_IS_LOCAL !== false,
    cookiesFile: hookConfig.COOKIES_FILE || "",
    personaConfig: hookConfig,
    timeoutMs: (Number(hookConfig.CHROME_TIMEOUT) || 60) * 1000,
  };
}

function getExtensionsDir() {
  const configured = getEnv("CHROMEWEBSTORE_EXTENSIONS_DIR");
  if (configured) return path.resolve(configured);
  // Unlike runtime Chrome profile paths derived from PERSONAS_DIR/ACTIVE_PERSONA,
  // this is the abxpkg-managed extension download/cache dir Chrome reads from.
  return path.resolve(path.join(getLibDir(), "chromewebstore", "extensions"));
}

function chromiumVersionAtLeast(output, minimum) {
  const version = parseChromiumVersion(output);
  if (!version) return false;
  for (let idx = 0; idx < minimum.length; idx++) {
    if (version[idx] > minimum[idx]) return true;
    if (version[idx] < minimum[idx]) return false;
  }
  return true;
}

const minimumChromiumVersion = parseChromiumVersion(
  require("./config.json").required_binaries.find(item => item.name === "{CHROME_BINARY}").min_version
);

function isSupportedChromiumVersionOutput(output) {
  return chromiumVersionAtLeast(output, minimumChromiumVersion);
}

function chromiumBinaryVersion(binaryPath) {
  if (!binaryPath) return "";
  try {
    return execFileSync(binaryPath, ["--version"], {
      encoding: "utf8", timeout: 10000, stdio: ["ignore", "pipe", "ignore"],
    }).trim();
  } catch {
    return "";
  }
}

function isSupportedChromiumBinary(binaryPath) {
  return isSupportedChromiumVersionOutput(chromiumBinaryVersion(binaryPath));
}

/**
 * Parse resolution string into width/height.
 * @param {string} resolution - Resolution string like "1440,2000"
 * @returns {{width: number, height: number}} - Parsed dimensions
 */
function parseResolution(resolution) {
  const [width, height] = resolution
    .split(",")
    .map((x) => parseInt(x.trim(), 10));
  return { width: width || 1440, height: height || 2000 };
}

function cleanupChromeProfileLockFiles(userDataDir, options = {}) {
  const { quiet = false } = options;
  if (!userDataDir) return [];

  const cleaned = [];
  for (const fileName of CHROME_PROFILE_LOCK_FILES) {
    const filePath = path.join(userDataDir, fileName);
    try {
      fs.lstatSync(filePath);
    } catch (error) {
      if (error && error.code === "ENOENT") continue;
      if (!quiet)
        console.error(
          `[!] Failed to inspect Chrome profile file ${filePath}: ${error.message}`
        );
      continue;
    }
    try {
      fs.unlinkSync(filePath);
      cleaned.push(filePath);
      if (!quiet)
        console.error(`[+] Removed stale Chrome profile file: ${filePath}`);
    } catch (error) {
      if (!quiet)
        console.error(
          `[!] Failed to remove Chrome profile file ${filePath}: ${error.message}`
        );
    }
  }
  return cleaned;
}

// ============================================================================
// PID file management
// ============================================================================

/**
 * Write PID file with specific mtime for process validation.
 * @param {string} filePath - Path to PID file
 * @param {number} pid - Process ID
 * @param {number} startTimeSeconds - Process start time in seconds
 */
function writePidWithMtime(filePath, pid, startTimeSeconds) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, String(pid));
  const startTimeMs = startTimeSeconds * 1000;
  fs.utimesSync(filePath, new Date(startTimeMs), new Date(startTimeMs));
}

/**
 * Write a shell script that can re-run the Chrome command.
 * @param {string} filePath - Path to script file
 * @param {string} binary - Chrome binary path
 * @param {string[]} args - Chrome arguments
 */
function writeCmdScript(filePath, binary, args) {
  const shellQuote = (arg) => `'${String(arg).replace(/'/g, "'\\''")}'`;
  fs.writeFileSync(
    filePath,
    `#!/bin/bash\n${[binary, ...args].map(shellQuote).join(" ")}\n`
  );
  fs.chmodSync(filePath, 0o755);
}

// ============================================================================
// Port management
// ============================================================================

/**
 * Find a free port on localhost.
 * @returns {Promise<number>} - Available port number
 */
function findFreePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on("error", reject);
    server.listen(0, () => {
      const port = server.address().port;
      server.close(() => resolve(port));
    });
  });
}

/**
 * Wait for Chrome's DevTools port to be ready.
 * @param {number} port - Debug port number
 * @param {number} [timeout=30000] - Timeout in milliseconds
 * @returns {Promise<Object>} - Chrome version info
 */
function waitForDebugPort(port, timeout = 30000) {
  const startTime = Date.now();
  let lastFailure = "no response yet";
  const hosts = ["127.0.0.1", "::1", "localhost"];

  const normalizeWsUrl = (rawWsUrl) => {
    try {
      const parsed = new URL(rawWsUrl);
      if (!parsed.port) parsed.port = String(port);
      return parsed.toString();
    } catch (e) {
      return rawWsUrl;
    }
  };

  const probeDebugPort = (host) =>
    new Promise((resolve, reject) => {
      const req = http.request(
        {
          host,
          port,
          path: "/json/version",
          method: "GET",
          headers: {
            Host: `${host}:${port}`,
            Connection: "close",
          },
          timeout: 5000,
        },
        (res) => {
          let data = "";
          res.on("data", (chunk) => (data += chunk));
          res.on("end", () => {
            if ((res.statusCode || 0) >= 400) {
              reject(new Error(`HTTP ${res.statusCode}`));
              return;
            }
            try {
              const info = JSON.parse(data);
              if (!info?.webSocketDebuggerUrl) {
                reject(
                  new Error(
                    "missing webSocketDebuggerUrl in /json/version response"
                  )
                );
                return;
              }
              info.webSocketDebuggerUrl = normalizeWsUrl(
                info.webSocketDebuggerUrl
              );
              resolve(info);
            } catch (error) {
              reject(
                new Error(`invalid /json/version payload: ${error.message}`)
              );
            }
          });
        }
      );
      req.on("error", reject);
      req.on("timeout", () => {
        req.destroy(new Error("request timeout"));
      });
      req.end();
    });

  return new Promise((resolve, reject) => {
    const tryConnect = async () => {
      if (Date.now() - startTime > timeout) {
        reject(
          new Error(
            `Timeout waiting for Chrome debug port ${port} (${lastFailure})`
          )
        );
        return;
      }

      for (const host of hosts) {
        try {
          const info = await probeDebugPort(host);
          resolve(info);
          return;
        } catch (error) {
          lastFailure = `${host}: ${error.message}`;
        }
      }

      setTimeout(tryConnect, 100);
    };

    tryConnect();
  });
}

// ============================================================================
// Zombie process cleanup
// ============================================================================

/**
 * Kill zombie Chrome processes from stale crawls.
 * Looks up local PID files for Chrome sessions under SNAP_DIR whose owning
 * crawl no longer has a live Chrome hook.
 * @param {string} [snapDir] - Snapshot directory (defaults to SNAP_DIR env or cwd)
 * @param {Object} [options={}] - Cleanup options
 * @param {string[]} [options.excludeCrawlDirs=[]] - Crawl directories to never treat as stale
 * @param {boolean} [options.excludeCurrentRuntimeDirs=true] - Whether to auto-skip the current CRAWL_DIR/SNAP_DIR
 * @param {string|null} [options.CHROME_USER_DATA_DIR=null] - Active Chrome profile dir whose stale lock files may be cleared
 * @returns {number} - Number of zombies killed
 */
async function killZombieChrome(snapDir = null, options = {}) {
  snapDir = snapDir || getSnapDir();
  let killed = 0;
  const currentPid = process.pid;
  const quiet = Boolean(options.quiet);
  const activeUserDataDir = options.CHROME_USER_DATA_DIR
    ? String(options.CHROME_USER_DATA_DIR).trim()
    : "";
  const excludeCurrentRuntimeDirs = options.excludeCurrentRuntimeDirs !== false;
  const excludeCrawlDirs = new Set(
    (options.excludeCrawlDirs || []).map((dir) => path.resolve(dir))
  );
  const excludeSessionDirs = new Set(
    (options.excludeSessionDirs || []).map((dir) => path.resolve(dir))
  );
  const resolvedSnapRoot = path.resolve(snapDir);
  if (excludeCurrentRuntimeDirs) {
    excludeSessionDirs.add(path.resolve(getSnapDir()));
    excludeSessionDirs.add(path.resolve(getCrawlDir()));
  }

  if (!quiet) console.error("[*] Checking for zombie Chrome processes...");

  if (!fs.existsSync(snapDir)) {
    if (!quiet) console.error("[+] No snapshot directory found");
    return 0;
  }

  function pathIsWithinSnapRoot(dir) {
    const relativePath = path.relative(resolvedSnapRoot, path.resolve(dir));
    return (
      relativePath === "" ||
      (relativePath &&
        !relativePath.startsWith("..") &&
        !path.isAbsolute(relativePath))
    );
  }

  function findOwningCrawlDir(sessionDir) {
    let currentDir = path.resolve(sessionDir);
    while (pathIsWithinSnapRoot(currentDir)) {
      if (
        excludeCrawlDirs.has(currentDir) ||
        excludeSessionDirs.has(currentDir)
      ) {
        return currentDir;
      }
      const parentDir = path.dirname(currentDir);
      if (parentDir === currentDir) {
        break;
      }
      currentDir = parentDir;
    }
    return path.resolve(sessionDir);
  }

  function findChromeRuntimeFiles(dir, depth = 0, results = null) {
    if (depth > 10) return results || { chromePids: [], hookPids: [], personaDirs: [] };

    const found = results || { chromePids: [], hookPids: [], personaDirs: [] };
    const resolvedDir = path.resolve(dir);
    const isRuntimeDir =
      excludeSessionDirs.has(resolvedDir) || excludeCrawlDirs.has(resolvedDir);
    const normalizeHookPidFileName = (fileName) =>
      fileName.slice(0, -4).replace(/\.[0-9a-f]{32}$/i, "");

    try {
      const entries = fs.readdirSync(dir, { withFileTypes: true });
      for (const entry of entries) {
        if (!entry.isDirectory()) continue;
        const fullPath = path.join(dir, entry.name);

        if (entry.name === "chrome") {
          const crawlDir = dir;
          const chromePidFile = getChromeSessionPaths(fullPath).chromePidFile;
          try {
            if (fs.existsSync(chromePidFile)) {
              found.chromePids.push({
                pidFile: chromePidFile,
                chromeDir: fullPath,
                sessionDir: crawlDir,
              });
            }
            for (const chromeEntry of fs.readdirSync(fullPath, {
              withFileTypes: true,
            })) {
              if (!chromeEntry.isFile()) continue;
              if (!chromeEntry.name.endsWith(".pid")) continue;
              if (chromeEntry.name === "chrome.pid") continue;
              if (!chromeEntry.name.startsWith("on_")) continue;
              if (!chromeEntry.name.includes("chrome_")) continue;
              found.hookPids.push({
                pidFile: path.join(fullPath, chromeEntry.name),
                hookName: normalizeHookPidFileName(chromeEntry.name),
                chromeDir: fullPath,
                sessionDir: crawlDir,
              });
            }
          } catch (error) {
            // Skip unreadable chrome directories.
          }
          continue;
        }

        if (entry.name === ".persona") {
          found.personaDirs.push({
            personaDir: fullPath,
            sessionDir: path.dirname(fullPath),
          });
          continue;
        }

        // SNAP_DIR/CRAWL_DIR already identify a runtime root. Its other
        // children are archived plugin outputs, not more Chrome sessions.
        // Walking them hits remote storage and can mistake captured .pid
        // files for our own bookkeeping. Collection-level sweeps can still
        // descend until they reach a known runtime root.
        if (
          !isRuntimeDir &&
          !entry.name.startsWith(".") &&
          entry.name !== "node_modules"
        ) {
          findChromeRuntimeFiles(fullPath, depth + 1, found);
        }
      }
    } catch (error) {
      // Skip unreadable directories.
    }

    return found;
  }

  function getProcessWorkingDir(pid) {
    const procCwdPath = `/proc/${pid}/cwd`;
    try {
      // readlink reads procfs metadata; existsSync follows cwd into potentially
      // remote archive storage before we have even checked ownership.
      return path.resolve(fs.readlinkSync(procCwdPath));
    } catch (error) {
      // Fall back to lsof on platforms without /proc, e.g. macOS.
    }

    try {
      const output = execFileSync(
        "lsof",
        ["-a", "-p", String(pid), "-d", "cwd", "-Fn"],
        {
          encoding: "utf8",
          timeout: 500,
          stdio: ["ignore", "pipe", "ignore"],
        }
      );
      for (const line of output.split("\n")) {
        if (line.startsWith("n")) {
          return path.resolve(line.slice(1).trim());
        }
      }
    } catch (error) {
      return null;
    }
    return null;
  }

  function findChromeHookProcesses() {
    try {
      // Hook identity is at the end of a potentially long executable path.
      // Terminal width must not truncate it and make a live browser look orphaned.
      const output = execFileSync("ps", ["-axww", "-o", "pid=,command="], {
        encoding: "utf8",
        timeout: 5000,
      });
      const hookMatches = [];
      for (const line of output.split("\n")) {
        const trimmed = line.trim();
        if (!trimmed) continue;
        const match = trimmed.match(/^(\d+)\s+(.*)$/);
        if (!match) continue;
        const pid = parseInt(match[1], 10);
        const command = match[2];
        if (Number.isNaN(pid) || pid <= 0) continue;
        if (command.includes("on_CrawlSetup__90_chrome_launch.daemon.bg.js")) {
          hookMatches.push({
            pid,
            hookName: "on_CrawlSetup__90_chrome_launch.daemon.bg",
          });
          continue;
        }
        if (command.includes("on_Snapshot__00_chrome_launch.daemon.bg.js")) {
          hookMatches.push({
            pid,
            hookName: "on_Snapshot__00_chrome_launch.daemon.bg",
          });
          continue;
        }
        if (command.includes("on_Snapshot__01_chrome_tab.daemon.bg.js")) {
          hookMatches.push({
            pid,
            hookName: "on_Snapshot__01_chrome_tab.daemon.bg",
          });
        }
      }
      return hookMatches;
    } catch (error) {
      return [];
    }
  }

  function processHasAncestorPid(pid, ancestorPid) {
    const seen = new Set();
    let currentPid = pid;
    while (currentPid && !seen.has(currentPid)) {
      if (currentPid === ancestorPid) return true;
      seen.add(currentPid);
      try {
        const output = execFileSync("ps", ["-o", "ppid=", "-p", String(currentPid)], {
          encoding: "utf8",
          timeout: 5000,
          stdio: ["ignore", "pipe", "ignore"],
        }).trim();
        currentPid = parseInt(output, 10);
        if (Number.isNaN(currentPid) || currentPid <= 0) return false;
      } catch (error) {
        return false;
      }
    }
    return false;
  }

  let chromeHookProcesses = null;
  const hookWorkingDirCache = new Map();

  function getChromeHookProcesses() {
    if (chromeHookProcesses === null) {
      chromeHookProcesses = findChromeHookProcesses();
    }
    return chromeHookProcesses;
  }

  function getChromeHookWorkingDir(pid) {
    if (!hookWorkingDirCache.has(pid)) {
      hookWorkingDirCache.set(pid, getProcessWorkingDir(pid));
    }
    return hookWorkingDirCache.get(pid);
  }

  function crawlHasLiveChromeHook(crawlDir, chromePid = null) {
    // A live hook is the passive ownership signal. Cleanup must never infer
    // abandonment from a missed timer and kill work that is still progressing;
    // explicit cancellation remains the orchestrator's responsibility.
    const resolvedCrawlDir = path.resolve(crawlDir);
    for (const { pid } of getChromeHookProcesses()) {
      if (pid === currentPid || !isProcessAlive(pid)) {
        continue;
      }
      if (chromePid && processHasAncestorPid(chromePid, pid)) {
        return true;
      }
      const currentWorkingDir = getChromeHookWorkingDir(pid);
      if (!currentWorkingDir) {
        continue;
      }
      const sessionDir =
        path.basename(currentWorkingDir) === "chrome"
          ? path.dirname(currentWorkingDir)
          : currentWorkingDir;
      if (findOwningCrawlDir(sessionDir) === resolvedCrawlDir) {
        return true;
      }
    }
    return false;
  }

  try {
    const { chromePids, hookPids, personaDirs } = findChromeRuntimeFiles(snapDir);
    const liveHookSessionDirs = new Set();
    for (const { pidFile, sessionDir } of hookPids) {
      try {
        const pid = parseInt(fs.readFileSync(pidFile, "utf8").trim(), 10);
        if (isNaN(pid) || pid <= 0) continue;
        if (isProcessAlive(pid)) {
          liveHookSessionDirs.add(path.resolve(sessionDir));
        } else {
          fs.unlinkSync(pidFile);
        }
      } catch (error) {
        // Skip invalid or concurrently removed PID files.
      }
    }

    for (const { pidFile, chromeDir, sessionDir } of chromePids) {
      const resolvedCrawlDir = findOwningCrawlDir(sessionDir);
      let pid;
      try {
        pid = parseInt(fs.readFileSync(pidFile, "utf8").trim(), 10);
      } catch (error) {
        continue;
      }
      if (isNaN(pid) || pid <= 0) continue;

      if (excludeCrawlDirs.has(resolvedCrawlDir)) {
        continue;
      }
      if (excludeSessionDirs.has(resolvedCrawlDir)) {
        continue;
      }
      if (
        liveHookSessionDirs.has(path.resolve(sessionDir)) ||
        crawlHasLiveChromeHook(resolvedCrawlDir, pid)
      ) {
        continue;
      }

      // Crawl is stale, check PID
      try {
        // Check if process exists
        try {
          process.kill(pid, 0);
        } catch (e) {
          // Process dead, remove stale PID file
          try {
            fs.unlinkSync(pidFile);
          } catch (e) {}
          continue;
        }

        // Process alive and crawl is stale - zombie!
        if (!quiet)
          console.error(
            `[!] Found zombie (PID ${pid}) from stale crawl ${path.basename(
              resolvedCrawlDir
            )}`
          );

        try {
          if (await killChrome(pid, chromeDir)) {
            killed++;
            if (!quiet) console.error(`[+] Killed zombie (PID ${pid})`);
          } else if (!quiet) {
            console.error(`[!] Failed to fully kill zombie (PID ${pid})`);
          }
          try {
            fs.unlinkSync(pidFile);
          } catch (e) {}
        } catch (e) {
          if (!quiet)
            console.error(`[!] Failed to kill PID ${pid}: ${e.message}`);
        }
      } catch (e) {
        // Skip invalid PID files
      }
    }

    for (const { personaDir, sessionDir } of personaDirs) {
      const resolvedCrawlDir = findOwningCrawlDir(sessionDir);
      if (
        excludeCrawlDirs.has(resolvedCrawlDir) ||
        excludeSessionDirs.has(resolvedCrawlDir)
      ) {
        continue;
      }
      if (
        liveHookSessionDirs.has(path.resolve(sessionDir)) ||
        crawlHasLiveChromeHook(resolvedCrawlDir)
      ) {
        continue;
      }
      try {
        fs.rmSync(personaDir, { recursive: true, force: true });
        if (!quiet) {
          console.error(`[+] Removed stale runtime persona dir: ${personaDir}`);
        }
      } catch (error) {
        if (!quiet) {
          console.error(
            `[!] Failed to remove stale runtime persona dir ${personaDir}: ${error.message}`
          );
        }
      }
    }
  } catch (e) {
    if (!quiet)
      console.error(`[!] Error scanning for Chrome processes: ${e.message}`);
  }

  if (killed > 0) {
    if (!quiet) console.error(`[+] Killed ${killed} zombie process(es)`);
  } else {
    if (!quiet) console.error("[+] No zombies found");
  }

  if (activeUserDataDir) {
    cleanupChromeProfileLockFiles(path.resolve(activeUserDataDir), { quiet });
  }

  return killed;
}

// ============================================================================
// Chrome launching
// ============================================================================

function headlessGpuArgs(args) {
  // Chrome handles desktop graphics itself. Without X11, headless Linux
  // defaults to software even with a working Vulkan driver and render node.
  if (process.platform !== "linux" || process.env.DISPLAY ||
      args.some(arg => /^--(?:disable-gpu|use-gl|use-angle)(?:=|$)/.test(arg))) return [];

  // Containers can see host PCI devices in sysfs without permission to use
  // them. Check the actual render devices as the user launching Chrome.
  for (const device of fs.globSync(["/dev/dri/renderD[0-9]*", "/dev/nvidia[0-9]*"])) {
    try {
      fs.accessSync(device, fs.constants.R_OK | fs.constants.W_OK);
      return ["--use-angle=vulkan"];
    } catch (error) {
      if (!["ENOENT", "EACCES", "EPERM"].includes(error.code)) throw error;
    }
  }
  return [];
}

/**
 * Launch Chromium and return the live browser process + browser-level CDP endpoint.
 *
 * This helper only performs process startup and debug-port verification. The
 * caller publishes the browser-level CDP endpoint as soon as this returns; later
 * runtime setup such as extension loading publishes its own readiness metadata.
 *
 * @param {Object} options - Launch options
 * @param {string} [options.binary] - abxpkg-resolved Chrome binary path
 * @param {string} [options.outputDir='chrome'] - Directory for output files
 * @param {string} [options.CHROME_USER_DATA_DIR] - Chrome user data directory for persistent sessions
 * @param {string} [options.CHROME_RESOLUTION='1440,2000'] - Window resolution
 * @param {string} [options.CHROME_USER_AGENT=''] - User agent string
 * @param {boolean} [options.CHROME_HEADLESS=true] - Run in headless mode
 * @param {boolean} [options.CHROME_SANDBOX=true] - Enable Chrome sandbox
 * @param {boolean} [options.CHROME_CHECK_SSL_VALIDITY=true] - Check SSL certificates
 * @param {boolean} [options.enableExtensionDebugging=false] - Enable CDP extension loading/debugging
 * @param {Array<string>} [options.extensionPaths=[]] - Unpacked extension paths to load after launch via CDP Extensions.loadUnpacked
 * @param {Array<string>} [options.CHROME_ARGS=[]] - Hydrated base Chrome args from plugin config
 * @param {Array<string>} [options.CHROME_ARGS_EXTRA=[]] - Hydrated extra Chrome args from plugin config
 * @param {number} [options.timeoutMs] - Hydrated Chrome operation timeout in milliseconds
 * @param {Function} [options.onSpawn] - Called after the Chromium PID is persisted and process listeners are attached
 * @returns {Promise<Object>} - {success, cdpUrl, pid, port, process, error}
 */
async function launchChromium(options = {}) {
  const {
    binary,
    outputDir = "chrome",
    enableExtensionDebugging = false,
    extensionPaths = [],
    onSpawn = null,
  } = options;
  const {
    CHROME_USER_DATA_DIR,
    CHROME_RESOLUTION,
    CHROME_USER_AGENT,
    CHROME_HEADLESS,
    CHROME_SANDBOX,
    CHROME_CHECK_SSL_VALIDITY,
    CHROME_ARGS,
    CHROME_ARGS_EXTRA,
  } = resolveChromeLaunchOptions(options);
  const userDataDir = CHROME_USER_DATA_DIR;

  if (!binary) {
    return {
      success: false,
      error: "CHROME_BINARY was not resolved by abxpkg",
    };
  }
  // Direct launches and explicitly configured paths bypass provider selection.
  // Use this same probe for the minimum version and configured browser identity.
  const browserVersion = chromiumBinaryVersion(binary);
  if (!isSupportedChromiumVersionOutput(browserVersion)) {
    return {
      success: false,
      error: `Chromium >=${minimumChromiumVersion[0]} required, got ${browserVersion || binary}`,
    };
  }

  const { width, height } = parseResolution(CHROME_RESOLUTION);
  const chromeUserAgent = configuredChromeUserAgent(CHROME_USER_AGENT, browserVersion);

  // Create output directory
  if (!fs.existsSync(outputDir)) {
    fs.mkdirSync(outputDir, { recursive: true });
  }

  // Create user data directory and clear lock files left by crashed sessions.
  if (!fs.existsSync(userDataDir)) {
    fs.mkdirSync(userDataDir, { recursive: true });
    console.error(`[*] Created user data directory: ${userDataDir}`);
  }
  cleanupChromeProfileLockFiles(userDataDir);

  // Find a free port
  const debugPort = await findFreePort();
  console.error(`[*] Using debug port: ${debugPort}`);

  // Get base Chrome args from config (static flags from CHROME_ARGS env var)
  // These come from config.json defaults, merged by get_config() in Python
  const baseArgs = Array.isArray(CHROME_ARGS)
    ? CHROME_ARGS
    : getEnvArray("CHROME_ARGS", []);

  const extraArgs = Array.isArray(CHROME_ARGS_EXTRA)
    ? CHROME_ARGS_EXTRA
    : getEnvArray("CHROME_ARGS_EXTRA", []);

  // Build dynamic Chrome arguments (these must be computed at runtime)
  const dynamicArgs = [
    // Remote debugging setup
    `--remote-debugging-port=${debugPort}`,
    "--remote-debugging-address=127.0.0.1",

    // The navigation hook owns retries. Chrome otherwise reloads a failed
    // document in a visible tab after the hook has already reported failure,
    // blocking later hooks that attach to the same tab until it times out again.
    "--disable-auto-reload",

    // Sandbox settings
    ...(CHROME_SANDBOX ? [] : ["--no-sandbox", "--disable-setuid-sandbox"]),

    // Docker-specific workarounds
    "--disable-dev-shm-usage",

    // Set the scale once for the entire browser (1:1 by default). Changing
    // it per tab can double the CSS viewport of a cross-site iframe on a
    // Retina display, clipping its contents inside the original rectangle.
    ...([...baseArgs, ...extraArgs].some(arg => arg.startsWith("--force-device-scale-factor="))
      ? [] : [`--force-device-scale-factor=${options.BROWSER_DEVICE_SCALE_FACTOR ?? 1}`]),
    `--window-size=${width},${height}`,

    // User data directory (for persistent sessions with persona)
    ...(userDataDir ? [`--user-data-dir=${userDataDir}`] : []),

    // User agent
    ...(chromeUserAgent ? [`--user-agent=${chromeUserAgent}`] : []),

    // Headless mode
    ...(CHROME_HEADLESS ? ["--headless=new"] : []),
    ...(CHROME_HEADLESS ? headlessGpuArgs([...baseArgs, ...extraArgs]) : []),

    // SSL certificate checking
    ...(CHROME_CHECK_SSL_VALIDITY ? [] : ["--ignore-certificate-errors"]),
  ];

  // Combine all args: base (from config) + dynamic (runtime) + extra (user overrides)
  // Dynamic args come after base so they can override if needed
  const chromiumArgs = [...baseArgs, ...dynamicArgs, ...extraArgs];

  // Keep native entropy by default. A fixed V8 seed repeats Math.random in
  // independent documents, so a page and its export popup can generate the
  // same server-side client ID and break each other's live sessions. Explicit
  // user seeds remain available for controlled replay. Chromium uses the last
  // --js-flags switch, so merge those switches without discarding user flags.
  const jsFlags = [];
  for (let index = 0; index < chromiumArgs.length; index += 1) {
    const arg = chromiumArgs[index];
    if (arg === "--js-flags" || arg.startsWith("--js-flags=")) {
      const value = arg === "--js-flags"
        ? chromiumArgs.splice(index + 1, 1)[0] || ""
        : arg.slice("--js-flags=".length);
      jsFlags.push(value.trim());
      chromiumArgs.splice(index, 1);
      index -= 1;
    }
  }
  const mergedJsFlags = jsFlags.filter(Boolean).join(" ");
  if (mergedJsFlags) chromiumArgs.push(`--js-flags=${mergedJsFlags}`);
  // Record only an explicit, representable seed, not invented provenance for
  // Chrome's native entropy. V8 uses the last supplied value; zero means entropy.
  const seedFlag = [...mergedJsFlags.matchAll(/(?:^|\s)--random[-_]seed(?:=|\s+)([+-]?\d+)(?=\s|$)/g)].at(-1);
  const randomSeed = seedFlag && Number.isSafeInteger(Number(seedFlag[1])) ? Number(seedFlag[1]) : null;

  // All tabs of one browser share Chrome's HTTP/1.1 connection pool, which
  // allows only 6 connections per host. With CHROME_ISOLATION=crawl those tabs
  // are concurrent snapshots: a page that never finishes loading can hold all
  // 6 sockets to a host with requests that never complete, and every other
  // snapshot's requests to that host (usually the same site or CDN) then queue
  // until that tab closes. A concurrent screenshot waiting for its own visible
  // images stalled for the stuck page's entire navigation timeout this way.
  // Chrome has no per-tab pool, so give the shared one a per-host budget that
  // leaves room beyond what one stuck page typically holds: 32, Chrome's own
  // default cap on connections to a single proxy server, so a host never sees
  // more than Chrome already sends one proxy. Only the HappyEyeballsV3 stream
  // pool exposes that limit. A user setting for HappyEyeballsV3 takes precedence.
  // Chrome honors only the last occurrence of each switch. Otherwise extra
  // flags can drop the configured HTTP fallback after an HTTPS upgrade fails.
  const featureList = (flag) =>
    chromiumArgs
      .filter((arg) => arg.startsWith(`${flag}=`))
      .flatMap((arg) => arg.slice(flag.length + 1).split(","))
      .filter(Boolean);
  const enabledFeatures = featureList("--enable-features");
  const disabledFeatures = featureList("--disable-features");
  if (
    ![...enabledFeatures, ...disabledFeatures].some(
      (feature) => feature.split(":")[0] === "HappyEyeballsV3"
    )
  ) {
    enabledFeatures.push("HappyEyeballsV3:max_stream_per_group/32");
  }
  for (let index = chromiumArgs.length - 1; index >= 0; index -= 1) {
    const arg = chromiumArgs[index];
    if (arg.startsWith("--enable-features=") || arg.startsWith("--disable-features=")) {
      chromiumArgs.splice(index, 1);
    }
  }
  chromiumArgs.push(`--enable-features=${[...new Set(enabledFeatures)].join(",")}`);

  if (disabledFeatures.length) {
    chromiumArgs.push(`--disable-features=${[...new Set(disabledFeatures)].join(",")}`);
  }

  // Ensure keychain prompts are disabled on macOS
  if (!chromiumArgs.includes("--use-mock-keychain")) {
    chromiumArgs.push("--use-mock-keychain");
  }

  if (
    enableExtensionDebugging &&
    !chromiumArgs.includes("--enable-unsafe-extension-debugging")
  ) {
    chromiumArgs.push("--enable-unsafe-extension-debugging");
  }

  if (
    enableExtensionDebugging &&
    Array.isArray(extensionPaths) &&
    extensionPaths.filter(Boolean).length > 0
  ) {
    console.error(
      "[*] Loading Chrome extensions after launch with CDP Extensions.loadUnpacked"
    );
  }
  chromiumArgs.push("about:blank");

  // Write command script for debugging
  writeCmdScript(path.join(outputDir, "cmd.sh"), binary, chromiumArgs);

  const chromeLaunchLock = path.join(userDataDir, ".chrome-launch.lock");
  // Chromium startup has two distinct phases:
  // 1. process/bootstrap: the native browser process starts, initializes the
  //    profile, binds the remote debugging port, and prints DevTools metadata
  // 2. post-port stabilization: the browser remains alive long enough for a
  //    real CDP client to attach and for the initial about:blank page to be
  //    usable
  //
  // abxpkg has already completed binary installation and resolution before
  // this function runs. Launch exactly once so any startup failure is reported
  // directly instead of being hidden behind caller-side retries.
  {
    let chromiumProcess = null;
    let chromePid = null;
    let recentStderr = "";
    let sandboxUnavailable = false;
    let recentStdout = "";
    let releaseLaunchLock = null;

    try {
      releaseLaunchLock = await acquireSessionLock(
        chromeLaunchLock,
        getEnvInt("CHROME_LAUNCH_LOCK_TIMEOUT_MS", 120000)
      );
      console.error(
        `[*] Spawning Chromium (headless=${CHROME_HEADLESS})...`
      );
      chromiumProcess = spawn(binary, chromiumArgs, {
        stdio: ["ignore", "pipe", "pipe"],
        detached: true,
      });

      chromePid = chromiumProcess.pid;
      const chromeStartTime = Date.now() / 1000;

      if (chromePid) {
        console.error(`[*] Chromium spawned (PID: ${chromePid})`);
        writePidWithMtime(
          getChromeSessionPaths(outputDir).chromePidFile,
          chromePid,
          chromeStartTime
        );
      }

      const logSubprocessOutput = getEnvBool(
        "CHROME_LOG_SUBPROCESS_OUTPUT",
        false
      );
      chromiumProcess.stdout.on("data", (data) => {
        recentStdout = `${recentStdout}${String(data)}`.slice(-4000);
        if (logSubprocessOutput) {
          process.stderr.write(`[chromium:stdout] ${data}`);
        }
      });
      chromiumProcess.stderr.on("data", (data) => {
        // After startup the launch hook sees only an exit signal. Preserve
        // the fatal source location before the stack trace rolls it out of
        // the buffer. The assertion text can include private page data.
        if (!logSubprocessOutput) {
          const fatal = String(data).match(/:FATAL:(?:[\w./-]+\/)?([\w.-]+\(\d+\))\]/);
          if (fatal) console.error(`[chromium] FATAL: ${fatal[1]}`);
        }
        // Capture Chromium's specific startup failure before its crash dump
        // pushes the first line out of the bounded stderr buffer. A signal
        // alone cannot distinguish sandbox setup from unrelated crashes.
        if (CHROME_SANDBOX && !sandboxUnavailable) {
          sandboxUnavailable = /No usable sandbox!|The SUID sandbox helper binary was found, but is not configured correctly|Failed to move to new namespace:[^\n]*Operation not permitted/.test(
            recentStderr.slice(-512) + String(data)
          );
        }
        recentStderr = `${recentStderr}${String(data)}`.slice(-4000);
        if (logSubprocessOutput) {
          process.stderr.write(`[chromium:stderr] ${data}`);
        }
      });

      // This watches the raw spawned process before we have a reliable CDP
      // session. If Chromium crashes here, all we know is the native exit
      // code/signal and a small stderr tail.
      const chromiumExit = new Promise((_, reject) => {
        chromiumProcess.once("error", (error) => {
          reject(
            new Error(`Chromium process failed to start: ${error.message}`)
          );
        });
        chromiumProcess.once("exit", (code, signal) => {
          reject(
            new Error(
              `Chromium exited before opening the debug port (code=${
                code ?? "null"
              }, signal=${signal || "none"})`
            )
          );
        });
      });
      chromiumExit.catch(() => {});

      if (typeof onSpawn === "function") {
        await onSpawn({
          pid: chromePid,
          port: debugPort,
          process: chromiumProcess,
        });
      }

      // The foreground crawl wait and the first real tab connection provide
      // the stronger liveness checks. Publish the browser endpoint as soon as
      // Chromium exposes it so those stages can proceed without a duplicate
      // Puppeteer attachment here.
      console.error(`[*] Waiting for debug port ${debugPort}...`);
      const debugProbeTimeoutMs = getEnvInt(
        "CHROME_DEBUG_PORT_TIMEOUT_MS",
        30000
      );
      const versionInfo = await Promise.race([
        waitForDebugPort(debugPort, debugProbeTimeoutMs),
        chromiumExit,
      ]);
      const wsUrl = versionInfo.webSocketDebuggerUrl;

      console.error(`[+] Chromium ready: ${wsUrl}`);

      const result = {
        success: true,
        cdpUrl: wsUrl,
        pid: chromePid,
        port: debugPort,
        process: chromiumProcess,
        userDataDir,
        randomSeed,
      };

      return result;
    } catch (e) {
      if (chromePid) {
        // Preserve native wait/CPU state before cleanup destroys the evidence.
        if (process.platform === "linux") {
          try {
            const processDir = `/proc/${chromePid}`;
            const threads = fs.readdirSync(`${processDir}/task`).map((tid) => {
              const fields = {};
              const names = ["comm", "wchan", "syscall", "stat"];
              // Some kernels omit schedstat. Keep the other evidence even then.
              if (Number(tid) === chromePid) names.push("schedstat");
              for (const name of names) {
                try {
                  fields[name] = fs.readFileSync(`${processDir}/task/${tid}/${name}`, "utf8").trim();
                } catch (error) {
                  fields[name] = error.code;
                }
              }
              return { tid, ...fields };
            });
            console.error("Chrome startup process state: " + JSON.stringify({
              pid: chromePid,
              loadavg: fs.readFileSync("/proc/loadavg", "utf8").trim(),
              status: fs.readFileSync(`${processDir}/status`, "utf8"),
              threads,
            }));
            // The runner keeps only the last 4096 bytes on startup failure.
            // A dump of idle pool threads can otherwise hide the browser's
            // main thread, including whether it was blocked on disk or CPU.
            const main = threads.find(({ tid }) => Number(tid) === chromePid);
            if (main?.stat?.includes(")")) {
              // Linux stat fields start at 3 after the parenthesized comm,
              // which itself may contain spaces or closing parentheses.
              const fields = main.stat.slice(main.stat.lastIndexOf(")") + 2).split(" ");
              const [cpuNs, waitNs] = main.schedstat?.split(" ").map(Number) || [];
              console.error("Chrome startup main thread: " + JSON.stringify({
                pid: chromePid, state: fields[0], wchan: main.wchan,
                majorFaults: Number(fields[9]), cpuNs, waitNs,
              }));
            }
          } catch (error) {
            console.error(`Could not read Chrome startup process state: ${error.message}`);
          }
        }
        await cleanupLaunchArtifacts(outputDir, chromePid);
      }
      const extraOutput = [
        recentStdout ? `stdout=${recentStdout.trim()}` : "",
        recentStderr ? `stderr=${recentStderr.trim()}` : "",
      ]
        .filter(Boolean)
        .join(" ");
      const launchError = extraOutput
        ? `${e.name}: ${e.message} (${extraOutput})`
        : `${e.name}: ${e.message}`;
      return {
        success: false,
        error: launchError,
        sandboxUnavailable,
      };
    } finally {
      if (releaseLaunchLock) {
        releaseLaunchLock();
      }
    }
  }

}

/**
 * Check if a process is still running.
 * @param {number} pid - Process ID to check
 * @returns {boolean} - True if process exists
 */
function isProcessAlive(pid, { uncertainIsAlive = false } = {}) {
  try {
    process.kill(pid, 0); // Signal 0 checks existence without killing
  } catch (e) {
    return uncertainIsAlive && e.code !== "ESRCH";
  }
  // An exited child keeps its PID until its parent reaps it. It cannot run or
  // write capture files, and sending more signals cannot make it exit again.
  try {
    let state = "";
    if (process.platform === "linux") {
      const stat = fs.readFileSync(`/proc/${pid}/stat`, "utf8");
      state = stat.slice(stat.lastIndexOf(")") + 2, stat.lastIndexOf(")") + 3);
    } else if (process.platform === "darwin") {
      state = execFileSync("ps", ["-o", "stat=", "-p", String(pid)], {
        encoding: "utf8",
        timeout: 500,
        stdio: ["ignore", "pipe", "ignore"],
      }).trim()[0];
    }
    if (state === "Z" || state === "X") return false;
  } catch (e) {
    // A failed status lookup is not proof of death; keep the signal-0 result.
  }
  return true;
}

function signalChromeProcessGroup(pid, signalName) {
  if (!pid || !isProcessAlive(pid)) {
    return;
  }

  try {
    process.kill(-pid, signalName);
    return;
  } catch (groupError) {
    if (groupError.code !== "ESRCH" && groupError.code !== "EINVAL") {
      console.error(
        `[!] ${signalName} failed for Chrome process group ${pid}: ${groupError.message}`
      );
    }
  }

  try {
    process.kill(pid, signalName);
  } catch (parentError) {
    if (parentError.code !== "ESRCH") {
      console.error(
        `[!] ${signalName} failed for Chrome parent process ${pid}: ${parentError.message}`
      );
    }
  }
}

async function acquireSessionLock(
  lockFile,
  timeoutMs = 10000,
  intervalMs = 100
) {
  const startedAt = Date.now();
  const token = `${process.pid}:${startedAt}:${Math.random()
    .toString(16)
    .slice(2)}`;
  const staleLockMs = Math.max(2000, intervalMs * 10);
  fs.mkdirSync(path.dirname(lockFile), { recursive: true });

  while (Date.now() - startedAt < timeoutMs) {
    try {
      const fd = fs.openSync(lockFile, "wx");
      fs.writeFileSync(
        fd,
        JSON.stringify({
          pid: process.pid,
          token,
          createdAt: new Date().toISOString(),
        })
      );
      fs.closeSync(fd);
      return () => {
        try {
          const current = JSON.parse(fs.readFileSync(lockFile, "utf-8"));
          if (current?.token === token) {
            fs.unlinkSync(lockFile);
          }
        } catch (error) {}
      };
    } catch (error) {
      if (error?.code !== "EEXIST") throw error;
      try {
        const current = JSON.parse(fs.readFileSync(lockFile, "utf-8"));
        if (!current?.pid || !isProcessAlive(current.pid)) {
          fs.unlinkSync(lockFile);
          continue;
        }
      } catch (readError) {
        try {
          const stat = fs.statSync(lockFile);
          const ageMs = Date.now() - stat.mtimeMs;
          if (ageMs >= staleLockMs) {
            fs.unlinkSync(lockFile);
            continue;
          }
        } catch (statError) {}
      }
    }
    await sleep(intervalMs);
  }

  throw new Error(`Timeout acquiring lock: ${path.basename(lockFile)}`);
}

/**
 * Find all Chrome child processes for a given debug port.
 * @param {number} port - Debug port number
 * @returns {Array<number>} - Array of PIDs
 */
function findChromeProcessesByPort(port, timeoutMs = 5000) {
  const debugPort = parseInt(port, 10);
  if (!Number.isInteger(debugPort) || debugPort <= 0) return [];

  const pids = [];

  try {
    const output = execFileSync("ps", ["-axww", "-o", "pid=,command="], {
      encoding: "utf8",
      timeout: Math.max(1, Math.min(5000, timeoutMs)),
    });

    for (const line of output.split("\n")) {
      const match = line.trim().match(/^(\d+)\s+(.*)$/);
      if (!match) continue;
      const pid = parseInt(match[1], 10);
      const command = match[2].toLowerCase();
      if (
        !Number.isNaN(pid) &&
        pid > 0 &&
        (command.includes("chrome") || command.includes("chromium")) &&
        command.includes(`--remote-debugging-port=${debugPort}`)
      ) {
        pids.push(pid);
      }
    }
  } catch (e) {
    // Command failed or no processes found
  }

  return pids;
}

function listProcessTable(timeoutMs = 5000) {
  try {
    const output = execFileSync("ps", ["-axo", "pid=,ppid=,pgid=,stat="], {
      encoding: "utf8",
      timeout: Math.max(1, Math.min(5000, timeoutMs)),
    });

    const processes = [];
    for (const line of output.split("\n")) {
      const match = line.trim().match(/^(\d+)\s+(\d+)\s+(\d+)\s+(\S+)$/);
      if (!match) continue;
      const pid = parseInt(match[1], 10);
      const ppid = parseInt(match[2], 10);
      if (Number.isNaN(pid) || Number.isNaN(ppid) || pid <= 0) continue;
      processes.push({ pid, ppid, pgid: Number(match[3]), state: match[4][0] });
    }
    return processes;
  } catch (e) {
    return [];
  }
}

function findDescendantPids(rootPids, processes) {
  const roots = new Set(
    (Array.isArray(rootPids) ? rootPids : [rootPids])
      .map((rootPid) => parseInt(rootPid, 10))
      .filter((rootPid) => Number.isInteger(rootPid) && rootPid > 0)
  );
  if (roots.size === 0) return [];

  const childrenByParent = new Map();
  for (const proc of processes) {
    if (!childrenByParent.has(proc.ppid)) childrenByParent.set(proc.ppid, []);
    childrenByParent.get(proc.ppid).push(proc.pid);
  }

  const descendants = new Set();
  const queue = [...roots];
  while (queue.length > 0) {
    const parentPid = queue.shift();
    for (const childPid of childrenByParent.get(parentPid) || []) {
      if (descendants.has(childPid)) continue;
      descendants.add(childPid);
      queue.push(childPid);
    }
  }
  return [...descendants];
}

function collectChromeProcessTreePids(pid, debugPort = null, timeoutMs = 5000, trackedPids = []) {
  const pids = new Set();

  const addPid = (candidate) => {
    const processPid = parseInt(candidate, 10);
    if (
      Number.isInteger(processPid) &&
      processPid > 0 &&
      processPid !== process.pid
    ) {
      pids.add(processPid);
    }
  };

  addPid(pid);
  for (const trackedPid of trackedPids || []) addPid(trackedPid);
  for (const relatedPid of debugPort
    ? findChromeProcessesByPort(debugPort, timeoutMs)
    : []) {
    addPid(relatedPid);
  }

  // Detached Chrome helpers can be reparented before the exited leader
  // is reaped. Its process group still identifies those helpers. Never
  // infer a group from a missing leader or an unrelated session.
  const processes = listProcessTable(timeoutMs);
  const states = new Map(processes.map(proc => [proc.pid, proc]));
  const leader = states.get(Number(pid));
  if (leader && leader.pgid === leader.pid) {
    for (const proc of processes) if (proc.pgid === leader.pid) addPid(proc.pid);
  }
  for (const descendantPid of findDescendantPids([...pids], processes)) {
    addPid(descendantPid);
  }

  // One ps sample covers the entire poll, including zombie detection on
  // macOS. A failed or incomplete sample still needs a direct liveness check.
  return [...pids].filter(candidate => {
    const proc = states.get(candidate);
    return proc ? proc.state !== "Z" && proc.state !== "X" : isProcessAlive(candidate);
  });
}

async function waitForChromeProcessTreeExit(
  pid,
  debugPort = null,
  timeoutMs = 5000,
  intervalMs = 200,
  trackedPids = []
) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const relatedPids = collectChromeProcessTreePids(
      pid,
      debugPort,
      deadline - Date.now(),
      trackedPids
    );
    if (relatedPids.length === 0) {
      return true;
    }
    await sleep(intervalMs);
  }

  return (
    collectChromeProcessTreePids(pid, debugPort, 1, trackedPids).length === 0
  );
}

/**
 * Kill a Chrome process by PID.
 * Always sends SIGTERM before SIGKILL, then verifies death.
 *
 * @param {number} pid - Process ID to kill
 * @param {string} [outputDir] - Directory containing PID files to clean up
 */
async function killChrome(pid, outputDir = null, timeoutMs = 10000) {
  const deadline = Date.now() + Math.max(0, timeoutMs);
  const remainingMs = () => Math.max(0, deadline - Date.now());

  // Get debug port for finding child processes
  let debugPort = null;
  if (outputDir) {
    try {
      const cdpFile = path.join(outputDir, "cdp_url.txt");
      if (fs.existsSync(cdpFile)) {
        debugPort = getChromeDebugPortFromCdpUrl(
          fs.readFileSync(cdpFile, "utf8").trim()
        );
      }
    } catch (e) {}
  }

  const initialRelatedPids = collectChromeProcessTreePids(
    pid,
    debugPort,
    remainingMs()
  );
  const hasLiveParent = Boolean(pid && isProcessAlive(pid));
  if (!hasLiveParent && initialRelatedPids.length === 0) {
    return true;
  }

  console.error(
    `[*] Killing Chrome process tree (${
      hasLiveParent ? `PID ${pid}` : `port ${debugPort}`
    })...`
  );

  // Step 1: Ask the launched browser process group to exit cleanly. Chromium
  // helpers on macOS do not all keep the remote-debugging-port flag in their
  // command line, so parent-only signaling plus port scanning can leave helper
  // descendants alive after cleanup.
  if (hasLiveParent) {
    console.error(`[*] Sending SIGTERM to Chrome process group ${pid}...`);
    signalChromeProcessGroup(pid, "SIGTERM");
  } else {
    // The parent may already be a zombie. Signal only live members found
    // in the owned process tree, leaving an empty group alone.
    for (const member of initialRelatedPids) signalChromeProcessGroup(member, "SIGTERM");
  }

  let processTreeExited = await waitForChromeProcessTreeExit(
    pid,
    debugPort,
    Math.floor(remainingMs() / 2),
    200,
    initialRelatedPids
  );
  if (processTreeExited) {
    console.error("[+] Chrome process tree terminated gracefully");
  } else {
    const remainingPids = new Set(
      collectChromeProcessTreePids(
        pid,
        debugPort,
        remainingMs(),
        initialRelatedPids
      )
    );

    console.error(
      `[*] Chrome did not exit cleanly in time, sending SIGKILL to process group and ${remainingPids.size} remaining process(es)...`
    );
    if (pid) {
      signalChromeProcessGroup(pid, "SIGKILL");
    }
    for (const remainingPid of remainingPids) {
      if (!remainingPid || !isProcessAlive(remainingPid)) {
        continue;
      }
      signalChromeProcessGroup(remainingPid, "SIGKILL");
    }

    processTreeExited = await waitForChromeProcessTreeExit(
      pid,
      debugPort,
      remainingMs(),
      200,
      [...remainingPids]
    );
    if (!processTreeExited) {
      console.error(
        `[!] WARNING: Chrome process tree for PID ${pid} is still alive after SIGKILL`
      );
      console.error(
        `[!] This typically means Chromium is stuck in an uninterruptible kernel wait state`
      );
    } else {
      console.error("[+] Chrome process tree killed successfully");
    }
  }

  // Step 8: Clean up PID files
  // Note: hook-specific .pid files are cleaned up by run_hook() and Snapshot.cleanup()
  if (outputDir && processTreeExited) {
    try {
      fs.unlinkSync(getChromeSessionPaths(outputDir).chromePidFile);
    } catch (e) {}
  }

  if (!processTreeExited) {
    console.error(
      "[!] Chrome cleanup completed, but some browser processes are still alive"
    );
    return false;
  }

  console.error("[*] Chrome cleanup completed");
  return true;
}

/**
 * Check if a Puppeteer target is an MV3 extension service worker.
 *
 * @param {Object} target - Puppeteer target object
 * @returns {Promise<Object>} - Object with target_is_bg, extension_id, manifest_version, etc.
 */
const CHROME_EXTENSION_URL_PREFIX = "chrome-extension://";
const EXTENSION_BACKGROUND_TARGET_TYPES = new Set(["service_worker"]);

/**
 * Parse extension ID from a target URL.
 *
 * @param {string|null|undefined} targetUrl - URL from Puppeteer target
 * @returns {string|null} - Extension ID if URL is a chrome-extension URL
 */
function getExtensionIdFromUrl(targetUrl) {
  if (!targetUrl || !targetUrl.startsWith(CHROME_EXTENSION_URL_PREFIX))
    return null;
  return (
    targetUrl.slice(CHROME_EXTENSION_URL_PREFIX.length).split("/")[0] || null
  );
}

/**
 * Filter extension list to entries with unpacked paths.
 *
 * @param {Array} extensions - Extension metadata list
 * @returns {Array} - Extensions with unpacked_path
 */
function getValidInstalledExtensions(extensions) {
  if (!Array.isArray(extensions) || extensions.length === 0) return [];
  return extensions.filter((ext) => ext?.unpacked_path);
}

async function tryGetExtensionContext(target, targetType) {
  if (targetType !== "service_worker") return null;
  return await target.worker();
}

async function waitForExtensionTargetType(
  browser,
  extensionId,
  targetType,
  timeout
) {
  const target = await browser.waitForTarget(
    (candidate) =>
      candidate.type() === targetType &&
      getExtensionIdFromUrl(candidate.url()) === extensionId,
    { timeout }
  );
  return await tryGetExtensionContext(target, targetType);
}

// A frozen helper cannot run a timer in its own renderer. Bound local
// extension setup and teardown from Node, independently of file transfers.
async function closeExtensionPage(page) {
  await withTimeout(
    () => page.close({ runBeforeUnload: false }),
    1000,
    "Extension helper close timed out"
  );
}

async function openExtensionPage(browser, url, timeoutMs = 10000, extensions) {
  const timeout = Math.min(timeoutMs, 10000);
  return await withTimeout(
    () => attachExtensionPage(browser, url, timeout, extensions),
    timeout,
    "Extension helper did not become ready",
    closeExtensionPage
  );
}

async function attachExtensionPage(browser, url, timeoutMs, extensions) {
  const deadline = Date.now() + timeoutMs;
  const remaining = () => Math.max(1, deadline - Date.now());
  // Direct target creation does not report navigation failures like goto().
  // Query Chrome's live inventory so an uninstalled extension fails immediately
  // instead of creating an error page and spending the entire readiness budget.
  const extensionId = getExtensionIdFromUrl(url);
  // Reuse the live inventory when the caller already looked up this extension.
  const installed = extensions ?? await browser.extensions();
  // Puppeteer's inventory excludes packed Web Store installs. A missing
  // unpacked target alone doesn't mean the user's extension was removed.
  if (!installed.has(extensionId)) {
    const root = getEnv("CHROME_ISOLATION", "crawl") === "snapshot" ? getSnapDir() : getCrawlDir();
    const profile = readBrowserMetadata(path.join(root, "chrome"));
    if (!profile?.extensions.some(ext => ext.reused && ext.id === extensionId &&
        ext.webstore_id === extensionId)) {
      throw new Error(`Extension ${extensionId} is not installed`);
    }
  }
  // A hidden CDP target has no extension view type. Chromium 156 hits
  // NOTREACHED in runtime.getContexts() while enumerating it, which can
  // abort the whole browser. Create a background tab directly at the
  // extension URL so a recorder never inherits a transient about:blank.
  const { targetId } = await sendBrowserCommand(browser, "Target.createTarget", {
    url, background: true,
  });
  if (!targetId) throw new Error("Extension helper creation returned no target ID");
  try {
    const matches = target => getTargetIdFromTarget(target) === targetId && target.type() === "page";
    const target = browser.targets().find(matches) ||
      await browser.waitForTarget(matches, { timeout: remaining() });
    const page = await target.page();
    if (!page) throw new Error(`Extension helper ${targetId} is not a page`);
    await page.waitForFunction(expected =>
      location.href === expected && document.readyState !== "loading" &&
      Boolean(globalThis.chrome?.runtime?.id),
    { timeout: remaining(), polling: 100 }, url);
    return page;
  } catch (error) {
    // Attachment can fail before we have a page handle. Close only the
    // target we created, even if the user has the same URL open.
    await sendBrowserCommand(browser, "Target.closeTarget", { targetId }).catch(() => {});
    throw error;
  }
}

async function openHiddenPage(browser, url, timeoutMs) {
  // Extension documents need a registered view. Use openExtensionPage for them.
  // Background tabs still appear in the tab strip and fire tabs.onCreated.
  // A recorder can inherit them from the active snapshot, even during a
  // newPage()'s brief about:blank navigation. Hidden targets have no tab
  // and Chrome destroys them when this hook's CDP connection goes away,
  // including a forced shutdown that skips the caller's finally block.
  const { targetId } = await sendBrowserCommand(browser, "Target.createTarget", {
    url, background: true, hidden: true,
  });
  if (!targetId) throw new Error("Hidden page creation returned no target ID");
  try {
    // Chrome exposes a hidden document as "other". Waiting for a "page"
    // target or calling target.page() would time out or return null.
    const matches = target => getTargetIdFromTarget(target) === targetId;
    const target = browser.targets().find(matches) ||
      await browser.waitForTarget(matches, { timeout: timeoutMs });
    return await target.asPage();
  } catch (error) {
    // Creation owns this target even if attachment/readiness fails. Preserve
    // the initiating error while releasing only this failed helper.
    await sendBrowserCommand(browser, "Target.closeTarget", { targetId }).catch(() => {});
    throw error;
  }
}

/**
 * Wait for a Puppeteer target handle for a specific extension id.
 *
 * @param {Object} browser - Puppeteer browser instance
 * @param {string} extensionId - Extension ID
 * @param {number} [timeout=30000] - Timeout in milliseconds
 * @param {string|null} [preferredTargetUrl=null] - Exact extension target URL to prefer
 * @returns {Promise<Object>} - Puppeteer target
 */
async function waitForExtensionTargetHandle(
  browser,
  extensionId,
  timeout = 30000,
  preferredTargetUrl = null,
  options = {}
) {
  const wakePath = options.wakePath || null;

  async function wakeExtension() {
    if (!wakePath) return null;
    let wakePage = null;
    try {
      wakePage = await openExtensionPage(
        browser,
        `${CHROME_EXTENSION_URL_PREFIX}${extensionId}${wakePath}`,
        Math.min(Math.max(timeout, 1000), 10000)
      );
      // The service-worker target below is the readiness signal. A worker
      // may receive ping without ever replying to that message.
      await withTimeout(
        () => wakePage.evaluate(() => {
          void chrome.runtime.sendMessage({ method: "ping" }).catch(() => {});
        }),
        Math.min(timeout, 10000),
        "Extension wake timed out"
      );
      return wakePage;
    } catch (error) {
      if (wakePage) {
        try {
          await closeExtensionPage(wakePage);
        } catch (closeError) {}
      }
      throw error;
    }
  }

  const matchesExtensionTarget = (target) =>
    target.type() === "service_worker" &&
    getExtensionIdFromUrl(target.url()) === extensionId &&
    (!preferredTargetUrl || target.url() === preferredTargetUrl);
  const controller = new AbortController();
  const targetPromise = browser.waitForTarget(matchesExtensionTarget, {
    timeout, signal: controller.signal,
  });
  const wakePagePromise = wakeExtension();
  try {
    // A rejected extension navigation is terminal, not a sleeping MV3 worker.
    // Preserve that error even if Chrome still exposes an obsolete target.
    const [target] = await Promise.all([targetPromise, wakePagePromise]);
    return target;
  } finally {
    controller.abort();
    const wakePage = await wakePagePromise.catch(() => null);
    if (wakePage) {
      await closeExtensionPage(wakePage).catch(() => {});
    }
  }
}

async function isTargetExtension(target, options = {}) {
  const manifestTimeoutMs = Math.max(
    250,
    Number(options.manifestTimeoutMs || 1000)
  );
  let target_type;
  let target_ctx;
  let target_url;

  try {
    target_type = target.type();
    target_ctx = (await target.worker()) || (await target.page()) || null;
    target_url = target.url() || target_ctx?.url() || null;
  } catch (err) {
    if (String(err).includes("No target with given id found")) {
      // Target closed during check, ignore harmless race condition
      target_type = "closed";
      target_ctx = null;
      target_url = "about:closed";
    } else {
      throw err;
    }
  }

  // Check if this is an MV3 extension service worker
  const extension_id = getExtensionIdFromUrl(target_url);
  const is_chrome_extension = Boolean(extension_id);
  const is_service_worker = target_type === "service_worker";
  const target_is_bg = is_chrome_extension && is_service_worker;

  let manifest_version = null;
  let manifest = null;
  let manifest_name = null;
  const target_is_extension = is_chrome_extension || target_is_bg;

  if (target_is_extension) {
    try {
      if (target_ctx) {
        manifest = await withTimeout(
          () => target_ctx.evaluate(() => chrome.runtime.getManifest()),
          manifestTimeoutMs,
          `Timed out reading manifest for extension ${extension_id}`
        );
        manifest_version = manifest?.manifest_version || null;
        manifest_name = manifest?.name || null;
      }
    } catch (err) {
      // Failed to get extension metadata
    }
  }

  return {
    target_is_extension,
    target_is_bg,
    target_type,
    target_ctx,
    target_url,
    extension_id,
    manifest_version,
    manifest,
    manifest_name,
  };
}

/**
 * Load extension metadata and connection handlers from a browser target.
 *
 * @param {Array} extensions - Array of extension metadata objects to update
 * @param {Object} target - Puppeteer target object
 * @returns {Promise<Object|null>} - Updated extension object or null if not an extension
 */
async function loadExtensionFromTarget(extensions, target, options = {}) {
  const {
    target_is_bg,
    target_type,
    target_ctx,
    target_url,
    extension_id,
    manifest_version,
    manifest,
  } = await isTargetExtension(target, options);

  if (!(target_is_bg && extension_id && target_ctx)) {
    return null;
  }

  // Find matching extension in our list
  const extension = extensions.find((ext) => ext.id === extension_id);
  if (!extension) {
    console.warn(
      `[⚠️] Found loaded extension ${extension_id} that's not in CHROME_EXTENSIONS list`
    );
    return null;
  }

  const resolvedManifest =
    manifest || loadExtensionManifest(extension.unpacked_path);
  if (!resolvedManifest) {
    console.error(`[❌] Failed to read manifest for extension ${extension_id}`);
    return null;
  }

  // Create dispatch methods for communicating with the extension
  const new_extension = {
    ...extension,
    target,
    target_type,
    target_url,
    manifest: resolvedManifest,
    manifest_version:
      manifest_version || resolvedManifest.manifest_version || null,

    // Trigger extension toolbar button click
    dispatchAction: async (tab) => {
      return await target_ctx.evaluate(async (tab) => {
        const browserApi = (typeof browser !== "undefined" && browser) || null;
        const chromeApi = (typeof chrome !== "undefined" && chrome) || null;
        if (!Number.isInteger(tab?.id)) {
          throw new Error("Extension action requires an exact chrome.tabs tab");
        }

        if (browserApi?.action?.onClicked?.dispatch) {
          return await browserApi.action.onClicked.dispatch(tab);
        }

        if (chromeApi?.action?.onClicked?.dispatch) {
          return await chromeApi.action.onClicked.dispatch(tab);
        }

        throw new Error("Extension action dispatch not available");
      }, tab || null);
    },

    // Send message to extension
    dispatchMessage: async (message, options = {}) => {
      return await target_ctx.evaluate(
        (msg, opts) => {
          return new Promise((resolve) => {
            chrome.runtime.sendMessage(msg, opts, (response) => {
              resolve(response);
            });
          });
        },
        message,
        options
      );
    },

    // Trigger extension command (keyboard shortcut)
    dispatchCommand: async (command) => {
      return await target_ctx.evaluate((cmd) => {
        return new Promise((resolve) => {
          chrome.commands.onCommand.addListener((receivedCommand) => {
            if (receivedCommand === cmd) {
              resolve({ success: true, command: receivedCommand });
            }
          });
          // Note: Actually triggering commands programmatically is not directly supported
          // This would need to be done via CDP or keyboard simulation
        });
      }, command);
    },
  };

  // Update the extension in the array
  Object.assign(extension, new_extension);

  console.error(
    `[🔌] Connected to extension ${extension.name} (${extension.version})`
  );

  return new_extension;
}

/**
 * Return Puppeteer's root browser CDP connection.
 *
 * Browser-domain commands already belong on this connection. Attaching a
 * child session through browser.target() first creates an unnecessary
 * Target.attachToTarget race against Puppeteer's transient synthetic browser
 * target when several snapshot processes share one Chrome instance.
 */
function getBrowserConnection(browser) {
  const connection =
    typeof browser?.connection === "function"
      ? browser.connection()
      : browser?._connection || null;
  if (!connection || typeof connection.send !== "function") {
    throw new Error("Puppeteer browser root CDP connection is unavailable");
  }
  return connection;
}

async function sendBrowserCommand(browser, method, params = {}) {
  return await getBrowserConnection(browser).send(method, params);
}

// Closing a target is asynchronous: its command response precedes destruction.
// Keep ownership leases until Chrome confirms the target is actually gone.
async function closeTargetAndWait(
  browser,
  targetId,
  { page, timeoutMs = 10000, stopNavigation = false } = {},
) {
  const connection = getBrowserConnection(browser);
  let resolveDestroyed;
  const destroyed = new Promise((resolve) => {
    resolveDestroyed = resolve;
  });
  const onDestroyed = (event) => {
    if (event.targetId === targetId) resolveDestroyed();
  };
  connection.on("Target.targetDestroyed", onDestroyed);
  let phase = "target_lookup";
  const timeoutError = new Error(
    `Timed out waiting for Chrome target ${targetId} to close`,
  );
  try {
    return await withTimeout(
      async () => {
        const { targetInfos } = await connection.send("Target.getTargets");
        const target = targetInfos.find((target) => target.targetId === targetId);
        if (!target) return false;
        if (stopNavigation && target.type === "page") {
          // A navigation committing in a new renderer can discard Chromium's
          // pending close. Cancel it on this owned export tab before closing.
          phase = "stop_navigation";
          const session = await connection.createSession(target);
          await session.send("Page.stopLoading");
        }
        if (page) {
          phase = "page_close";
          await page.close();
        } else {
          phase = "close_ack";
          const result = await connection.send("Target.closeTarget", {
            targetId,
          });
          if (!result.success)
            throw new Error(`Could not close Chrome target ${targetId}`);
        }
        phase = "target_destroyed";
        await destroyed;
        return true;
      },
      timeoutMs,
      timeoutError,
    );
  } catch (error) {
    if (error === timeoutError) error.message += ` (phase=${phase})`;
    throw error;
  } finally {
    connection.off("Target.targetDestroyed", onDestroyed);
  }
}

/**
 * An unpacked extension is writable browser state: Chromium compiles static
 * declarativeNetRequest rules under its _metadata/generated_indexed_rulesets.
 * Its background reindexing does not participate in our loader locks. Sharing
 * that directory lets one browser recreate _metadata while another removes it
 * and checks reserved filenames, intermittently breaking Extensions.loadUnpacked.
 *
 * Keep copies with the runtime profile, but namespace by the browser WebSocket
 * endpoint (which includes a browser-instance UUID), not a reusable port or
 * snapshot ID. Crawl-shared/on-demand callers then share one browser's copies;
 * different browser instances cannot share generated metadata. The same path
 * calculation is used when confirmed browser shutdown makes removal safe.
 */
function getBrowserExtensionsDir(cdpUrl) {
  // An attached browser can serve many crawls. Each crawl may delete its
  // persona on exit, while Chromium still reads the unpacked directory.
  // The browser UUID scopes both files and public IDs to that live browser.
  return path.join(
    getEnv("CHROME_CDP_URL", "") ? chromeRuntimeRoot() : resolveChromeLaunchOptions().CHROME_USER_DATA_DIR,
    "archivebox-extensions",
    crypto.createHash("sha256").update(cdpUrl).digest("hex")
  );
}

function extensionIdFromKey(key) {
  return crypto.createHash("sha256").update(key).digest("hex").slice(0, 32)
    .replace(/[0-9a-f]/g, digit => String.fromCharCode(97 + parseInt(digit, 16)));
}

async function profileExtensions(browser, timeout) {
  // CDP Extensions.getExtensions lists only unpacked builds. Consult the
  // profile's own Extensions manager before loading anything: installing a
  // local copy over a store ID can replace its update source and user state.
  // A failed inventory must never be interpreted as an empty profile.
  const page = await openHiddenPage(browser, "chrome://extensions/", timeout);
  try {
    await page.waitForFunction(() => !!globalThis.chrome?.developerPrivate?.getExtensionsInfo,
      { timeout, polling: 100 });
    return await page.evaluate(async () => {
      const extensions = await chrome.developerPrivate.getExtensionsInfo({ includeDisabled: true });
      return extensions.map(({ id, name, version, state, path }) =>
        ({ id, name, version, enabled: state === "ENABLED", path }));
    });
  } finally {
    await closeExtensionPage(page);
  }
}

async function loadUnpackedExtensionsIntoBrowser(
  browser,
  extensions,
  timeout = 30000
) {
  const validExtensions = getValidInstalledExtensions(extensions);
  if (validExtensions.length === 0) {
    return extensions;
  }

  console.error(
    `[⚙️] Loading ${validExtensions.length} unpacked chrome extensions into browser...`
  );
  const lockRoot = chromeRuntimeRoot();
  // Fork here, rather than only in the launch hook, so on-demand extension
  // loads receive exactly the same isolation as eager browser setup.
  const runtimeExtensionsDir = getBrowserExtensionsDir(browser.wsEndpoint());
  const profile = await profileExtensions(browser, timeout);

  // An extension can open a first-run page even in an existing browser.
  // Save only the IDs of its pre-existing pages so its setup hook can
  // distinguish those from new tabs without exposing any browsing URLs.
  const existingPages = browser.targets()
    .filter(target => target.type() === "page" && getExtensionIdFromUrl(target.url()))
    .map(target => ({ id: getExtensionIdFromUrl(target.url()), targetId: getTargetIdFromTarget(target) }));

  async function loadExtension(extension) {
    // Retain the selected source (including crawl-prepared plugin changes).
    // Passing already-published runtime metadata back in must reuse its copy,
    // not recursively fork a copy of a copy.
    const sourcePath = fs.realpathSync(
      extension.source_unpacked_path || extension.unpacked_path
    );
    // Local profiles retain their identity across browser restarts. An
    // external profile belongs to the provider and may not even be local.
    const profileDir = getEnv("CHROME_CDP_URL", "")
      ? runtimeExtensionsDir
      : resolveChromeLaunchOptions().CHROME_USER_DATA_DIR;
    const identity = extension.webstore_id
      ? `webstore:${extension.webstore_id}`
      : extension.name ? `name:${extension.name}` : `path:${sourcePath}`;
    const identityHash = crypto.createHash("sha256").update(identity).digest("hex");
    // Prepared paths can change with each crawl even when the package and
    // browser stay the same. Scope the copy to the package in this browser.
    const runtimePath = path.join(runtimeExtensionsDir, identityHash);
    const keyFile = path.join(profileDir, "archivebox-extension-keys", `${identityHash}.pub`);
    const extensionLockKey = crypto
      .createHash("sha256")
      .update(keyFile)
      .digest("hex");
    const extensionLoadLock = path.join(
      lockRoot,
      "extension-load-locks",
      `${extensionLockKey}.lock`
    );
    let releaseExtensionLoadLock = null;
    try {
      // Coordinate the profile's stable identity as well as same-browser loads.
      // Chromium's independent background writes still need private copies.
      releaseExtensionLoadLock = await acquireSessionLock(
        extensionLoadLock,
        timeout
      );
      const sourceManifest = loadExtensionManifest(sourcePath);
      const key = sourceManifest.key || (fs.existsSync(keyFile) && fs.readFileSync(keyFile, "utf8"));
      const sourceId = key && extensionIdFromKey(Buffer.from(key, "base64"));
      // Prefer the profile's Web Store ID regardless of version. Our private
      // copies can have different manifest keys in different profiles, but
      // their installation directory records the same package identity.
      const existing = profile.find(item => item.id === extension.webstore_id) ||
        profile.find(item => item.id === sourceId || item.path === sourcePath ||
          (item.path && path.basename(item.path) === identityHash &&
            path.basename(path.dirname(path.dirname(item.path))) === "archivebox-extensions"));
      if (existing) {
        if (!existing.enabled) {
          extension.load_error = "Extension is disabled in the browser profile";
          delete extension.id;
          return;
        }
        extension.id = existing.id;
        extension.version = existing.version;
        extension.existingPageIds = existingPages.filter(page => page.id === existing.id).map(page => page.targetId);
        extension.source_unpacked_path = sourcePath;
        extension.unpacked_path = existing.path || null;
        extension.manifest_path = existing.path ? path.join(existing.path, "manifest.json") : null;
        extension.manifest_version = sourceManifest.manifest_version;
        extension.reused = true;
        return;
      }
      // A separately unpacked build can have a different key and path.
      // An identical name is reason to avoid a duplicate, never authority
      // to send the profile's configuration to an unverified extension.
      let displayName = sourceManifest.name;
      const message = /^__MSG_(.+)__$/.exec(displayName);
      if (message && sourceManifest.default_locale) {
        const messages = path.join(sourcePath, "_locales", sourceManifest.default_locale, "messages.json");
        if (fs.existsSync(messages)) {
          const names = JSON.parse(fs.readFileSync(messages, "utf8"));
          displayName = names[message[1]]?.message || displayName;
        }
      }
      if (profile.some(item => item.name === displayName)) {
        extension.load_error = "Another extension with this name is already installed";
        delete extension.id;
        return;
      }
      let installed;
      if (fs.existsSync(runtimePath)) {
        // Loading an active extension again destroys its tabs and restarts
        // its worker. Check Chrome under the install lock: the directory
        // alone may be left over from a failed or interrupted installation.
        const { extensions } = await sendBrowserCommand(browser, "Extensions.getExtensions");
        const realPath = fs.realpathSync(runtimePath);
        installed = extensions.find(ext => ext.enabled && (ext.path === runtimePath || ext.path === realPath));
      } else {
        await fs.promises.mkdir(runtimeExtensionsDir, { recursive: true });
        const stagingPath = await fs.promises.mkdtemp(
          path.join(runtimeExtensionsDir, ".copy-")
        );
        try {
          // Node's cpSync can call fchown even for same-owner files, killing
          // Chrome setup under systemd's @chown filter. Copy only the bytes
          // into private, writable files, keeping browser writes off the cache.
          function copyExtension(source, destination) {
            for (const entry of fs.readdirSync(source, { withFileTypes: true })) {
              // Chrome regenerates store metadata in the private copy.
              if (source === sourcePath && entry.name === "_metadata") continue;
              const src = path.join(source, entry.name);
              const dst = path.join(destination, entry.name);
              const type = entry.isSymbolicLink() ? fs.statSync(src) : entry;
              if (type.isDirectory()) {
                fs.mkdirSync(dst, { mode: 0o700 });
                copyExtension(src, dst);
              } else if (type.isFile()) {
                fs.writeFileSync(dst, fs.readFileSync(src), { mode: 0o600 });
              } else {
                throw new Error(`Invalid extension file: ${src}`);
              }
            }
          }
          copyExtension(sourcePath, stagingPath);
          const manifestPath = path.join(stagingPath, "manifest.json");
          const manifest = JSON.parse(await fs.promises.readFile(manifestPath, "utf8"));
          if (!Object.hasOwn(manifest, "key")) {
            // Private install paths change on every launch. Without a stable key,
            // Chrome creates a new storage origin and strands the old IndexedDB.
            // Keep only the public identity in the profile, outside disposable
            // browser copies, so restarts and profile clones retain their state.
            if (!fs.existsSync(keyFile)) {
              await fs.promises.mkdir(path.dirname(keyFile), { recursive: true });
              const { publicKey } = crypto.generateKeyPairSync("ed25519");
              writeFileAtomic(keyFile, publicKey.export({ type: "spki", format: "der" }).toString("base64"));
            }
            manifest.key = fs.readFileSync(keyFile, "utf8").trim();
            // Corrupt identity must fail, never silently generate a new origin.
            crypto.createPublicKey({ key: Buffer.from(manifest.key, "base64"), type: "spki", format: "der" });
            writeFileAtomic(manifestPath, JSON.stringify(manifest));
          }
          // Chrome can run the persona's cached stock worker even when the
          // prepared script on disk has changed. Unregister just this origin
          // before its first load in this browser, preserving IndexedDB and
          // leaving subsequent loads in the same crawl alone.
          if (extension.prepared && manifest.background?.service_worker) {
            const id = extensionIdFromKey(Buffer.from(manifest.key, "base64"));
            const [page] = await browser.pages();
            const session = await page.createCDPSession();
            try {
              await session.send("Storage.clearDataForOrigin", {
                origin: `chrome-extension://${id}`,
                storageTypes: "service_workers",
              });
            } finally {
              await session.detach();
            }
          }
          // Publish only a complete copy. Reinvocation must neither accept a
          // partial copy nor replace files beneath an already-running extension.
          await fs.promises.rename(stagingPath, runtimePath);
        } finally {
          await fs.promises.rm(stagingPath, { recursive: true, force: true });
        }
      }
      extension.source_unpacked_path = sourcePath;
      extension.unpacked_path = runtimePath;
      extension.manifest_path = path.join(runtimePath, "manifest.json");
      const { id } = installed ?? await sendBrowserCommand(
        browser,
        "Extensions.loadUnpacked",
        { path: extension.unpacked_path }
      );
      if (!id) {
        throw new Error(
          `Extensions.loadUnpacked did not return an id for ${extension.unpacked_path}`
        );
      }
      // Consumers use Chrome's ID from the preserved/generated manifest key,
      // never the package cache's historical path-derived ID.
      extension.id = id;
      extension.reused = Boolean(installed);
      extension.existingPageIds = existingPages.filter(page => page.id === id).map(page => page.targetId);
      const manifest = loadExtensionManifest(extension.unpacked_path);
      extension.manifest_version = manifest?.manifest_version || null;
      delete extension.load_error;
    } catch (error) {
      const detail = `${error.name}: ${error.message}`;
      extension.load_error = detail;
      throw new Error(
        `Failed to load Chrome extension ${
          extension.name || extension.unpacked_path
        } from ${extension.unpacked_path} via Extensions.loadUnpacked: ${detail}`
      );
    } finally {
      if (releaseExtensionLoadLock) {
        releaseExtensionLoadLock();
      }
    }

    // Extensions.loadUnpacked returning an id is the durable launch contract.
    // Hooks resolve their own short-lived MV3 worker target when they use it.
  }

  const extensionLoadResults = await Promise.allSettled(
    validExtensions.map(loadExtension)
  );
  const failedExtensionLoad = extensionLoadResults.find(
    (result) => result.status === "rejected"
  );
  if (failedExtensionLoad) {
    throw failedExtensionLoad.reason;
  }

  return extensions;
}

/**
 * Load extension manifest.json file
 *
 * @param {string} unpacked_path - Path to unpacked extension directory
 * @returns {object|null} - Parsed manifest object or null if not found/invalid
 */
function loadExtensionManifest(unpacked_path) {
  // Store installations can reside on a remote browser host.
  if (!unpacked_path) return null;
  const manifest_path = path.join(unpacked_path, "manifest.json");

  if (!fs.existsSync(manifest_path)) {
    return null;
  }

  try {
    const manifest_content = fs.readFileSync(manifest_path, "utf-8");
    return JSON.parse(manifest_content);
  } catch (error) {
    // Invalid JSON or read error
    return null;
  }
}

/**
 * Get unpacked extension paths for CDP Extensions.loadUnpacked.
 *
 * @param {Array} extensions - Array of extension metadata objects
 * @returns {Array<string>} - Array of extension unpacked paths
 */
function getExtensionPaths(extensions) {
  return getValidInstalledExtensions(extensions).map(
    (ext) => ext.unpacked_path
  );
}

/**
 * Wait for an extension target to be available in the browser.
 * Following puppeteer best practices for accessing extension contexts.
 *
 * For Manifest V3 extensions (service workers):
 *   const worker = await waitForExtensionTarget(browser, extensionId);
 *   // worker is a WebWorker context
 *
 * @param {Object} browser - Puppeteer browser instance
 * @param {string} extensionId - Runtime extension ID returned by Extensions.loadUnpacked
 * @param {number} [timeout=30000] - Timeout in milliseconds
 * @returns {Promise<Object>} - Worker or Page context for the extension
 */
async function waitForExtensionTarget(browser, extensionId, timeout = 30000) {
  return await waitForExtensionTargetType(
    browser,
    extensionId,
    "service_worker",
    timeout
  );
}

/**
 * Read browser setup metadata from chrome session directory.
 *
 * @param {string} chromeSessionDir - Path to chrome session directory
 * @returns {{ready: boolean, extensions: Array<Object>}|null} - Parsed browser metadata or null if unavailable
 */
function readBrowserMetadata(chromeSessionDir) {
  const browserFile = path.join(path.resolve(chromeSessionDir), "browser.json");
  if (!fs.existsSync(browserFile)) return null;
  try {
    const parsed = JSON.parse(fs.readFileSync(browserFile, "utf8"));
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return null;
    }
    return {
      ...(Object.hasOwn(parsed, "random_seed") ? { random_seed: parsed.random_seed } : {}),
      ...(Number.isSafeInteger(parsed.pid) ? { pid: parsed.pid } : {}),
      ready: parsed.ready === true,
      extensions: Array.isArray(parsed.extensions) ? parsed.extensions : [],
      ...(parsed.userAgentOverride ? { userAgentOverride: parsed.userAgentOverride } : {}),
    };
  } catch (e) {
    return null;
  }
}

function writeBrowserMetadata(chromeSessionDir, extensions = [], userAgentOverride = null, randomSeed = undefined, pid = null) {
  writeFileAtomic(
    path.join(path.resolve(chromeSessionDir), "browser.json"),
    JSON.stringify(
      {
        ...(randomSeed !== undefined ? { random_seed: randomSeed } : {}),
        // Historical display only. Process ownership always comes from local scratch.
        ...(pid ? { pid } : {}),
        ready: true,
        extensions: Array.isArray(extensions) ? extensions : [],
        ...(userAgentOverride ? { userAgentOverride } : {}),
      },
      null,
      2
    )
  );
}

/**
 * Find extension metadata entry by name.
 *
 * @param {Array<Object>} extensions - Parsed extensions metadata list
 * @param {string} extensionName - Extension name to match
 * @returns {Object|null} - Matching extension metadata entry
 */
function findExtensionMetadataByName(extensions, extensionName) {
  const wanted = (extensionName || "").toLowerCase();
  return (
    extensions.find((ext) => (ext?.name || "").toLowerCase() === wanted) || null
  );
}

/**
 * Get all loaded extension targets from a browser.
 *
 * @param {Object} browser - Puppeteer browser instance
 * @returns {Array<Object>} - Array of extension target info objects
 */
function getExtensionTargets(browser) {
  return browser
    .targets()
    .filter(
      (target) =>
        getExtensionIdFromUrl(target.url()) ||
        EXTENSION_BACKGROUND_TARGET_TYPES.has(target.type())
    )
    .map((target) => ({
      type: target.type(),
      url: target.url(),
      extensionId: getExtensionIdFromUrl(target.url()),
    }));
}

/**
 * Return the Chromium binary path resolved by abxpkg before hook execution.
 *
 * Binary discovery, version selection, installation, and provider fallback all
 * belong to abxpkg. Runtime Chrome code consumes the resulting configured path
 * without searching the host or provider directories again.
 *
 * @returns {string|null} - Configured browser binary path or null if unavailable
 */
function findChromium() {
  return getEnv("CHROME_BINARY") || null;
}

// ============================================================================
// Snapshot Hook Utilities (for CDP-based plugins like ssl, responses, dns)
// ============================================================================

// A crawl and its tabs can share a browser but have distinct lifetimes.
// Key local state by session directory, even before a CDP URL is available.
const runtimeDirs = new Map();
function chromeRuntimeDir(sessionDir) {
  const absolute = path.resolve(sessionDir);
  // The interactive persona launcher already supplies its private .browser
  // directory. Its detached browser is shared across separate CLI invocations.
  if (path.basename(absolute) === ".browser") return absolute;
  if (runtimeDirs.has(absolute)) return runtimeDirs.get(absolute);
  // A subprocess cwd resolves symlinks (e.g. /var -> /private/var on macOS)
  // while SNAP_DIR can still contain the original spelling.
  let canonical;
  try {
    canonical = fs.realpathSync.native(absolute);
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
    // Missing session directories can still have a symlinked ancestor.
    let parent = absolute;
    while (parent !== path.dirname(parent)) {
      parent = path.dirname(parent);
      try {
        canonical = path.join(fs.realpathSync.native(parent), path.relative(parent, absolute));
        break;
      } catch (err) {
        if (err.code !== "ENOENT") throw err;
      }
    }
  }
  const key = crypto.createHash("sha256").update(canonical).digest("hex");
  const directory = path.join(chromeRuntimeRoot(), key);
  runtimeDirs.set(absolute, directory);
  return directory;
}

// Remove only the transient files once their owner has finished. A launch
// or tab lock can still be held here, so never recursively remove the session.
function cleanupChromeRuntime(sessionDir) {
  const directory = chromeRuntimeDir(sessionDir);
  if (directory === path.resolve(sessionDir)) return; // Persistent interactive persona.
  for (const name of ["chrome.pid", "persona_state.json", "export-tabs", "export-snapshots"]) {
    fs.rmSync(path.join(directory, name), { recursive: true, force: true });
  }
  try {
    fs.rmdirSync(directory);
  } catch (error) {
    if (!["ENOENT", "ENOTEMPTY", "EEXIST"].includes(error.code)) throw error;
  }
}

const CHROME_SESSION_FILES = Object.freeze({
  cdpUrl: "cdp_url.txt",
  targetId: "target_id.txt",
  chromePid: "chrome.pid",
  browser: "browser.json",
});

/**
 * Parse command line arguments into an object.
 * Handles --key=value and --flag formats.
 *
 * @returns {Object} - Parsed arguments object
 */
/**
 * Resolve the canonical marker/artifact paths for one crawl- or snapshot-level
 * Chrome session directory.
 *
 * The crawl-level session typically owns the long-lived browser markers
 * (`chrome.pid`, `cdp_url.txt`, `browser.json`). Snapshot-level sessions
 * reuse the same schema and add per-tab markers such as `target_id.txt`,
 * `url.txt`, and `navigation.json`.
 *
 * @param {string} chromeSessionDir - Path to chrome session directory
 * @returns {{sessionDir: string, cdpFile: string, targetIdFile: string, chromePidFile: string, browserFile: string, urlFile: string, navigationFile: string}}
 */
function getChromeSessionPaths(chromeSessionDir) {
  const sessionDir = path.resolve(chromeSessionDir);
  return {
    sessionDir,
    cdpFile: path.join(sessionDir, CHROME_SESSION_FILES.cdpUrl),
    targetIdFile: path.join(sessionDir, CHROME_SESSION_FILES.targetId),
    chromePidFile: path.join(chromeRuntimeDir(sessionDir), CHROME_SESSION_FILES.chromePid),
    browserFile: path.join(sessionDir, CHROME_SESSION_FILES.browser),
    urlFile: path.join(sessionDir, "url.txt"),
    navigationFile: path.join(sessionDir, "navigation.json"),
  };
}

/**
 * Read and trim a text file value if it exists.
 *
 * @param {string} filePath - File path
 * @returns {string|null} - Trimmed file value or null
 */
function readSessionTextFile(filePath) {
  if (!fs.existsSync(filePath)) return null;
  const value = fs.readFileSync(filePath, "utf8").trim();
  return value || null;
}

/**
 * Return all persisted marker/artifact files that should be cleaned together
 * when a session is determined to be stale.
 *
 * The list intentionally includes both readiness markers and navigation
 * byproducts. Leaving old `navigation.json` or `browser.json` files behind
 * can trick later hooks/tests into believing a brand-new session has already
 * advanced further than it actually has.
 *
 * @param {string} chromeSessionDir - Path to chrome session directory
 * @returns {string[]} - Absolute file paths
 */
function getChromeSessionArtifactPaths(chromeSessionDir) {
  const {
    sessionDir,
    cdpFile,
    targetIdFile,
    chromePidFile,
    browserFile,
  } = getChromeSessionPaths(chromeSessionDir);
  return [
    cdpFile,
    targetIdFile,
    chromePidFile,
    browserFile,
    path.join(sessionDir, "url.txt"),
    path.join(sessionDir, "navigation.json"),
  ];
}

/**
 * Extract the debug port from a Chrome browser websocket endpoint.
 *
 * @param {string|null} cdpUrl - Browser websocket endpoint
 * @returns {number|null} - Parsed port or null
 */
function getChromeDebugPortFromCdpUrl(cdpUrl) {
  if (!cdpUrl) return null;
  try {
    const parsed = new URL(cdpUrl);
    const port = parseInt(parsed.port, 10);
    return Number.isFinite(port) && port > 0 ? port : null;
  } catch (e) {
    const match = cdpUrl.match(/:(\d+)\/devtools\//);
    if (!match) return null;
    const port = parseInt(match[1], 10);
    return Number.isFinite(port) && port > 0 ? port : null;
  }
}

/**
 * Convert a Chrome websocket endpoint into the corresponding DevTools HTTP base URL.
 *
 * Puppeteer accepts HTTP(S) browser URLs for connection setup, while ArchiveBox
 * usually persists browser websocket endpoints in `cdp_url.txt`.
 *
 * @param {string|null} cdpUrl - Browser websocket or HTTP endpoint
 * @returns {string|null} - HTTP(S) browser-server URL or null if invalid
 */
function getBrowserCdpUrlFromCdpUrl(cdpUrl) {
  if (!cdpUrl) return null;

  try {
    const endpoint = new URL(cdpUrl);
    if (endpoint.protocol === "http:" || endpoint.protocol === "https:") {
      endpoint.pathname = "";
      endpoint.search = "";
      endpoint.hash = "";
      return endpoint.toString().replace(/\/+$/, "");
    }
    if (endpoint.protocol !== "ws:" && endpoint.protocol !== "wss:") {
      return null;
    }
    endpoint.protocol = endpoint.protocol === "wss:" ? "https:" : "http:";
    endpoint.pathname = "";
    endpoint.search = "";
    endpoint.hash = "";
    return endpoint.toString().replace(/\/+$/, "");
  } catch (error) {
    return null;
  }
}

function getPuppeteerConnectOptionsForCdpUrl(cdpUrl) {
  if (!cdpUrl) {
    throw new Error("Missing CDP URL");
  }

  try {
    const endpoint = new URL(cdpUrl);
    if (endpoint.protocol === "http:" || endpoint.protocol === "https:") {
      return { browserURL: getBrowserCdpUrlFromCdpUrl(cdpUrl) || cdpUrl };
    }
    if (endpoint.protocol === "ws:" || endpoint.protocol === "wss:") {
      return { browserWSEndpoint: cdpUrl };
    }
    throw new Error(`Invalid CDP URL protocol: ${endpoint.protocol}`);
  } catch (error) {
    if (error instanceof Error) {
      throw error;
    }
    throw new Error(`Invalid CDP URL: ${cdpUrl}`);
  }
}

async function connectToBrowserEndpoint(
  puppeteer,
  cdpUrl,
  connectOptions = {}
) {
  const options = {
    ...getPuppeteerConnectOptionsForCdpUrl(cdpUrl),
    ...connectOptions,
  };
  return puppeteer.connect(options);
}

// Native browser drivers need their own SDK handles. Recheck the published
// target before a driver handoff, which can happen long after the first attach.
async function connectToSnapshotDriver({ connection, connect }) {
  const { sessionDir, browser, page, targetId } = connection;
  const { targetIdFile, cdpFile } = getChromeSessionPaths(sessionDir);
  if (!targetId || targetId !== readSessionTextFile(targetIdFile) ||
      connection.cdpUrl !== readSessionTextFile(cdpFile) || page.isClosed() ||
      getTargetIdFromPage(page) !== targetId) {
    throw new Error("Snapshot tab is no longer available");
  }
  return connect(browser.wsEndpoint(), targetId);
}

async function withTimeout(
  promiseFactory,
  timeoutMs,
  timeoutMessage,
  disposeLateResult
) {
  let timeoutHandle = null;
  let timedOut = false;
  try {
    return await Promise.race([
      Promise.resolve()
        .then(promiseFactory)
        .then(async (result) => {
          // A timeout does not cancel the operation. Retain ownership of any
          // resource that arrives after the caller has stopped waiting for it.
          if (timedOut && disposeLateResult) {
            await disposeLateResult(result);
          }
          return result;
        }),
      new Promise((_, reject) => {
        timeoutHandle = setTimeout(
          () => {
            timedOut = true;
            reject(timeoutMessage instanceof Error ? timeoutMessage : new Error(timeoutMessage));
          },
          timeoutMs
        );
      }),
    ]);
  } finally {
    if (timeoutHandle) {
      clearTimeout(timeoutHandle);
    }
  }
}

async function canConnectToChromeBrowser(cdpUrl, options = {}) {
  const { timeoutMs = 1500, puppeteer = resolvePuppeteerModule() } = options;

  let browser = null;
  try {
    browser = await withTimeout(
      () =>
        connectToBrowserEndpoint(puppeteer, cdpUrl, { defaultViewport: null }),
      timeoutMs,
      `Timed out connecting to browser at ${cdpUrl}`,
      (lateBrowser) => lateBrowser.disconnect()
    );
    return true;
  } catch (error) {
    return false;
  } finally {
    if (browser) {
      try {
        await browser.disconnect();
      } catch (disconnectError) {}
    }
  }
}

/**
 * Inspect whether persisted session markers still correspond to a live attachable
 * Chrome session.
 *
 * This is the boundary between "files exist" and "the session is actually
 * reusable". It validates the saved websocket endpoint, optional target marker,
 * and pid state, then probes the DevTools port so callers can distinguish stale
 * leftovers from a healthy reusable session.
 *
 * @param {string} chromeSessionDir - Path to chrome session directory
 * @param {Object} [options={}] - Validation options
 * @param {boolean} [options.requireTargetId=false] - Require target ID marker to consider the session healthy
 * @param {number} [options.probeTimeoutMs=1500] - Timeout for probing the CDP endpoint
 * @param {boolean} [options.validateLiveness=true] - Probe whether the session is actually reusable
 * @param {Object} [options.puppeteer] - Puppeteer module for target-level liveness checks
 * @returns {Promise<{hasArtifacts: boolean, stale: boolean, state: Object, reason: string|null}>}
 */
async function inspectChromeSessionArtifacts(chromeSessionDir, options = {}) {
  const {
    requireTargetId = false,
    probeTimeoutMs = 1500,
    validateLiveness = true,
    processIsLocal = getEnv("CHROME_CDP_URL", "")
      ? false
      : getEnvBool("CHROME_IS_LOCAL", true),
    puppeteer = null,
  } = options;

  const artifactPaths = getChromeSessionArtifactPaths(chromeSessionDir);
  const hasArtifacts = artifactPaths.some((filePath) =>
    fs.existsSync(filePath)
  );
  const sessionPaths = getChromeSessionPaths(chromeSessionDir);
  const cdpUrl = readSessionTextFile(sessionPaths.cdpFile);
  const targetId = readSessionTextFile(sessionPaths.targetIdFile);
  const rawPid = readSessionTextFile(sessionPaths.chromePidFile);
  const parsedPid = rawPid ? parseInt(rawPid, 10) : NaN;
  const pid = Number.isFinite(parsedPid) && parsedPid > 0 ? parsedPid : null;
  const browserMetadata = readBrowserMetadata(chromeSessionDir);
  const state = {
    sessionDir: sessionPaths.sessionDir,
    cdpUrl,
    targetId,
    pid,
    browser: browserMetadata,
    extensions: browserMetadata?.extensions ?? null,
  };
  state.ready = state.browser?.ready === true;

  if (!hasArtifacts) {
    return { hasArtifacts: false, stale: false, state, reason: null };
  }

  if (!state.cdpUrl) {
    return {
      hasArtifacts: true,
      stale: true,
      state,
      reason: "missing cdp_url.txt",
    };
  }

  if (requireTargetId && !state.targetId) {
    return {
      hasArtifacts: true,
      stale: true,
      state,
      reason: "missing target_id.txt",
    };
  }

  if (!validateLiveness) {
    return { hasArtifacts: true, stale: false, state, reason: null };
  }

  if (requireTargetId && state.targetId) {
    let browser = null;
    try {
      const puppeteerModule = puppeteer || resolvePuppeteerModule();
      browser = await withTimeout(
        () =>
          connectToBrowserEndpoint(puppeteerModule, state.cdpUrl, {
            defaultViewport: null,
          }),
        probeTimeoutMs,
        `Timed out connecting to browser at ${state.cdpUrl}`,
        (lateBrowser) => lateBrowser.disconnect()
      );
      const page = await resolvePageByTargetId(
        browser,
        state.targetId,
        probeTimeoutMs
      );
      if (!page) {
        return {
          hasArtifacts: true,
          stale: true,
          state,
          reason: `target ${state.targetId} not found`,
        };
      }
      return { hasArtifacts: true, stale: false, state, reason: null };
    } catch (error) {
      return {
        hasArtifacts: true,
        stale: true,
        state,
        reason: error?.message || `cdp unreachable at ${state.cdpUrl}`,
      };
    } finally {
      if (browser) {
        try {
          await browser.disconnect();
        } catch (disconnectError) {}
      }
    }
  }

  if (processIsLocal) {
    if (state.pid && !isProcessAlive(state.pid)) {
      return {
        hasArtifacts: true,
        stale: true,
        state,
        reason: `chrome pid ${state.pid} is not running`,
      };
    }
    if (!getChromeDebugPortFromCdpUrl(state.cdpUrl)) {
      return {
        hasArtifacts: true,
        stale: true,
        state,
        reason: `invalid cdp url: ${state.cdpUrl}`,
      };
    }
    try {
      await waitForDebugPort(
        getChromeDebugPortFromCdpUrl(state.cdpUrl),
        probeTimeoutMs
      );
      return { hasArtifacts: true, stale: false, state, reason: null };
    } catch (error) {
      return {
        hasArtifacts: true,
        stale: true,
        state,
        reason: `cdp unreachable at ${state.cdpUrl}`,
      };
    }
  }

  if (
    await canConnectToChromeBrowser(state.cdpUrl, { timeoutMs: probeTimeoutMs })
  ) {
    return { hasArtifacts: true, stale: false, state, reason: null };
  }

  return {
    hasArtifacts: true,
    stale: true,
    state,
    reason: `cdp unreachable at ${state.cdpUrl}`,
  };
}

/**
 * Delete stale marker files for a session directory while leaving healthy ones
 * intact.
 *
 * This should be used before reusing a crawl/snapshot chrome directory. It is
 * safer than blindly unlinking only one file because the readiness lifecycle is
 * multi-step and stale markers tend to cluster.
 *
 * @param {string} chromeSessionDir - Path to chrome session directory
 * @param {Object} [options={}] - Validation options
 * @param {boolean} [options.requireTargetId=false] - Require target ID marker to consider the session healthy
 * @param {number} [options.probeTimeoutMs=1500] - Timeout for probing the CDP endpoint
 * @returns {Promise<{hasArtifacts: boolean, stale: boolean, state: Object, reason: string|null, cleanedFiles: string[]}>}
 */
async function cleanupStaleChromeSessionArtifacts(
  chromeSessionDir,
  options = {}
) {
  const inspection = await inspectChromeSessionArtifacts(
    chromeSessionDir,
    options
  );
  const cleanedFiles = [];

  if (!inspection.stale) {
    return { ...inspection, cleanedFiles };
  }

  for (const filePath of getChromeSessionArtifactPaths(chromeSessionDir)) {
    if (!fs.existsSync(filePath)) continue;
    try {
      fs.unlinkSync(filePath);
      cleanedFiles.push(filePath);
    } catch (error) {}
  }

  cleanupChromeRuntime(chromeSessionDir);
  return { ...inspection, cleanedFiles };
}

/**
 * Wait for the persisted marker state to contain the required fields.
 *
 * This waits for persisted session markers and can optionally require that the
 * published browser endpoint is actually CDP-connectable before succeeding.
 *
 * @param {string} chromeSessionDir - Path to chrome session directory
 * @param {Object} [options={}] - Wait/validation options
 * @param {number} [options.timeoutMs=60000] - Timeout in milliseconds
 * @param {boolean} [options.requireTargetId=false] - Require target ID marker
 * @param {boolean} [options.requireBrowserReady=false] - Require browser.json to be ready
 * @param {boolean} [options.requireConnectable=false] - Require the browser endpoint to be CDP-connectable
 * @param {number} [options.probeTimeoutMs=1000] - Timeout for the CDP connectability probe
 * @param {Object} [options.puppeteer] - Puppeteer module for target-level connectability checks
 * @returns {Promise<{sessionDir: string, cdpUrl: string|null, targetId: string|null, pid: number|null, browser: Object|null, extensions: Array<Object>|null}|null>}
 */
async function waitForChromeSessionState(chromeSessionDir, options = {}) {
  const {
    timeoutMs = 60000,
    requireTargetId = false,
    requireBrowserReady = false,
    requireConnectable = false,
    probeTimeoutMs = 1000,
    puppeteer = null,
  } = options;
  const sessionDir = path.resolve(chromeSessionDir);
  fs.mkdirSync(sessionDir, { recursive: true });

  return await new Promise((resolve, reject) => {
    let settled = false;
    let recheck = null;
    const timeout = setTimeout(() => finish(null), Math.max(timeoutMs, 0));

    function finish(state, error) {
      if (settled) return;
      settled = true;
      clearTimeout(timeout);
      if (recheck) clearTimeout(recheck);
      if (error) reject(error);
      else resolve(state);
    }

    // Each hook runs in a separate Node process. Even a short-lived fs.watch
    // uses a per-user inotify instance until that process exits. Inspect ready
    // sessions immediately and only schedule another read for pending ones.
    const inspect = async () => {
      try {
        const { state, stale } = await inspectChromeSessionArtifacts(sessionDir, {
          requireTargetId,
          validateLiveness: requireConnectable,
          probeTimeoutMs,
          puppeteer,
        });
        if (settled) return;
        const published = state?.cdpUrl &&
          (!requireTargetId || state.targetId) &&
          (!requireBrowserReady || state.ready);
        if (published && (!requireConnectable || !stale)) {
          finish(state);
          return;
        }
        const delay = published ? Math.min(Math.max(probeTimeoutMs, 100), 1000) : 50;
        recheck = setTimeout(inspect, delay);
      } catch (error) {
        finish(null, error);
      }
    };

    void inspect();
  });
}

/**
 * Ensure puppeteer module was passed in by callers.
 *
 * @param {Object} puppeteer - Puppeteer module
 * @param {string} callerName - Caller function name for errors
 * @returns {Object} - Puppeteer module
 * @throws {Error} - If puppeteer is missing
 */
function requirePuppeteerModule(puppeteer, callerName) {
  if (!puppeteer) {
    throw new Error(`puppeteer module must be passed to ${callerName}()`);
  }
  return puppeteer;
}

/**
 * Resolve puppeteer module from installed dependencies.
 *
 * @returns {Object} - Loaded puppeteer module
 * @throws {Error} - If no puppeteer package is installed
 */
function resolvePuppeteerModule() {
  const Module = require("module");
  // Every recorder attaches from a fresh Node process before navigation.
  // Reuse V8's compiled Puppeteer modules across hooks in the private Chrome
  // runtime directory. Node checks source changes and separates its versions.
  if (
    Module.enableCompileCache &&
    !process.env.NODE_DISABLE_COMPILE_CACHE &&
    !process.env.NODE_COMPILE_CACHE &&
    !Module.getCompileCacheDir?.()
  ) {
    Module.enableCompileCache(path.join(chromeRuntimeRoot(), "node-compile-cache"));
  }
  const providerNodePaths = (process.env.NODE_PATH || getNodeModulesDir())
    .split(path.delimiter)
    .filter(Boolean)
    .map((entry) => path.resolve(entry));
  const searchPaths = [
    getNodeModulesDir(),
    ...providerNodePaths,
    ...Module.globalPaths,
    ...module.paths,
    process.cwd(),
    __dirname,
  ];
  for (const moduleName of ["puppeteer-core", "puppeteer"]) {
    try {
      const packageEntry = require.resolve(moduleName, { paths: searchPaths });
      const packageRequire = Module.createRequire(packageEntry);
      packageRequire("puppeteer-core/internal/node-env-setup.js");
      const { Puppeteer } = packageRequire(
        "puppeteer-core/internal/common/Puppeteer.js"
      );
      const puppeteer = new Puppeteer({ isPuppeteerCore: true });
      const { environment } = packageRequire(
        "puppeteer-core/internal/environment.js"
      );
      const { ScreenRecorder } = packageRequire(
        "puppeteer-core/internal/node/ScreenRecorder.js"
      );
      environment.value.ScreenRecorder = ScreenRecorder;
      return puppeteer;
    } catch (e) {}
  }
  throw new Error(
    "Missing puppeteer dependency (need puppeteer-core or puppeteer)"
  );
}

function getChromeLaunchPrerequisites(options = {}) {
  const { requireLocalBinary = true } = options;
  const puppeteer = resolvePuppeteerModule();
  const binary = requireLocalBinary ? findChromium() : null;
  if (requireLocalBinary && !binary) {
    throw new Error("CHROME_BINARY was not resolved by abxpkg");
  }
  return { puppeteer, binary };
}

/**
 * Connect to a running browser, run an operation, and always disconnect.
 *
 * @param {Object} options - Connection options
 * @param {Object} options.puppeteer - Puppeteer module
 * @param {string} options.browserWSEndpoint - Browser websocket endpoint
 * @param {Object} [options.connectOptions={}] - Additional puppeteer connect options
 * @param {Function} operation - Async callback receiving the browser
 * @returns {Promise<*>} - Operation return value
 */
async function withConnectedBrowser(options, operation) {
  const {
    puppeteer,
    browserWSEndpoint,
    browserURL,
    cdpUrl,
    connectOptions = {},
  } = options;

  const endpoint = browserURL || browserWSEndpoint || cdpUrl;
  const browser = await connectToBrowserEndpoint(
    puppeteer,
    endpoint,
    connectOptions
  );
  try {
    return await operation(browser);
  } finally {
    await browser.disconnect();
  }
}

/**
 * Stream a resource through the attached page's browser session and HTTP cache.
 * Unlike page navigation/downloads, this leaves the shared tab and download
 * directory untouched and handles cross-origin export redirects inside Chrome.
 * The caller owns outputPath (normally a temporary file) and validates its type.
 */
async function downloadBrowserResource({ cdpSession, url, outputPath, timeoutMs, maxBytes = Infinity }) {
  const deadline = Date.now() + timeoutMs;
  const send = (method, params = {}) => {
    const timeout = deadline - Date.now();
    if (timeout <= 0) throw new Error("Browser resource download timed out");
    return cdpSession.send(method, params, { timeout });
  };
  const { frameTree } = await send("Page.getFrameTree");
  const { resource } = await send("Network.loadNetworkResource", {
    frameId: frameTree.frame.id,
    url,
    options: { disableCache: false, includeCredentials: true },
  });
  try {
    if (!resource.success || resource.httpStatusCode < 200 || resource.httpStatusCode >= 300 || !resource.stream) {
      throw new Error(`Browser resource download failed (HTTP ${resource.httpStatusCode || 0}, ${resource.netErrorName || "no response body"})`);
    }
    const file = await fs.promises.open(outputPath, "w");
    try {
      let size = 0;
      let eof = false;
      while (!eof) {
        const chunk = await send("IO.read", { handle: resource.stream, size: 256 * 1024 });
        const bytes = Buffer.from(chunk.data, chunk.base64Encoded ? "base64" : "utf8");
        size += bytes.length;
        if (size > maxBytes) throw new Error(`Browser resource exceeds ${maxBytes} bytes`);
        await file.writeFile(bytes);
        eof = chunk.eof;
      }
    } finally {
      await file.close();
    }
    return { status: resource.httpStatusCode, headers: resource.headers || {} };
  } finally {
    if (resource.stream) await cdpSession.send("IO.close", { handle: resource.stream });
  }
}

async function copyBrowserDownload(src, dest) {
  // libuv's copyFile sets the download's timestamps on the destination.
  // On a versioned S3 mount that metadata update can copy the whole object.
  const { mode } = await fs.promises.stat(src);
  let output = dest;
  let file;
  try {
    file = await fs.promises.open(output, "wx", mode & 0o777);
  } catch (error) {
    if (error.code !== "EEXIST") throw error;
    // Keep the existing capture readable until its replacement has closed.
    output = path.join(path.dirname(dest), `.${path.basename(dest)}.${crypto.randomUUID()}.tmp`);
    file = await fs.promises.open(output, "wx", mode & 0o777);
  }
  try {
    await pipeline(fs.createReadStream(src), file.createWriteStream());
    if (output !== dest) await fs.promises.rename(output, dest);
  } catch (error) {
    await fs.promises.rm(output, { force: true }).catch(cleanupError => {
      console.error(`Could not remove incomplete download ${output}: ${cleanupError.message}`);
    });
    throw error;
  }
}

async function moveBrowserDownload(src, dest, onPhase = () => {}) {
  onPhase("rename");
  try {
    await fs.promises.rename(src, dest);
    return;
  } catch (error) {
    if (error.code !== "EXDEV") throw error;
  }
  onPhase("copy");
  await copyBrowserDownload(src, dest);
  onPhase("unlink");
  await fs.promises.unlink(src);
}

/**
 * Wait for Chrome to finish the download with the exact requested filename.
 * The native downloadProgress event is the completion boundary; the destination file
 * may exist at zero bytes while Chrome is still writing it.
 */
function waitForBrowserDownload(session, expectedFilename, timeoutMs, signal, eventDomain = "Browser") {
  return new Promise((resolve, reject) => {
    let downloadGuid = null;
    const cleanup = () => {
      clearTimeout(timer);
      session.off(`${eventDomain}.downloadWillBegin`, onDownloadWillBegin);
      session.off(`${eventDomain}.downloadProgress`, onDownloadProgress);
      signal?.removeEventListener("abort", onAbort);
    };
    const fail = (error) => {
      cleanup();
      reject(error);
    };
    const onAbort = () => fail(signal.reason);
    const onDownloadWillBegin = (event) => {
      if (event.suggestedFilename === expectedFilename) {
        downloadGuid = event.guid;
      }
    };
    const onDownloadProgress = (event) => {
      if (!downloadGuid || event.guid !== downloadGuid) return;
      if (["canceled", "interrupted"].includes(event.state)) {
        fail(new Error(`Download ${expectedFilename} was ${event.state}`));
      } else if (event.state === "completed") {
        cleanup();
        resolve(event);
      }
    };
    const timer = setTimeout(
      () => fail(new Error(`Download ${expectedFilename} did not complete within ${timeoutMs}ms`)),
      timeoutMs
    );

    session.on(`${eventDomain}.downloadWillBegin`, onDownloadWillBegin);
    session.on(`${eventDomain}.downloadProgress`, onDownloadProgress);
    signal?.addEventListener("abort", onAbort, { once: true });
    if (signal?.aborted) onAbort();
  });
}

/** Capture downloads initiated by this tab (including its download iframes).
 * trigger must resolve only once the provider has finished preparing its batch.
 * expectedDownloads keeps a known batch open while later files are prepared.
 * Keep the persona's existing download directory; never claim another tab's file.
 */
async function captureBrowserDownloads({
  browser,
  page,
  downloadPath,
  timeoutMs,
  trigger,
  expectedDownloads = 1,
  maxBytes = Infinity,
}) {
  if (!(timeoutMs > 0)) throw new Error("Provider download deadline exceeded");
  // Interactive tasks may trigger no downloads. In that case, wait only
  // for GUIDs observed on this page before the trigger finishes.
  if (!Number.isInteger(expectedDownloads) || expectedDownloads < 0)
    throw new Error("Expected download count must be a non-negative integer");
  let succeeded = false;
  let captureError = null;
  const deadline = Date.now() + timeoutMs;
  const remaining = () => {
    const ms = deadline - Date.now();
    if (ms <= 0) throw new Error("Provider download deadline exceeded");
    return ms;
  };
  const { targetInfo } = await sendBrowserCommand(browser, "Target.getTargetInfo", { targetId: getTargetIdFromPage(page) });
  const downloadContext = targetInfo.browserContextId ? { browserContextId: targetInfo.browserContextId } : {};
  const session = await page.target().createCDPSession();
  const frames = new Set();
  const downloads = new Map();
  let prepared = false;
  let resolveStarted;
  const downloadStarted = new Promise((yes) => {
    resolveStarted = yes;
  });
  let resolve, reject, timer;
  const completed = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  // A failure can arrive while trigger is still waiting for the provider UI.
  completed.catch(() => {});
  const check = () => {
    if (
      prepared &&
      downloads.size >= expectedDownloads &&
      [...downloads.values()].every((item) => item.state === "completed")
    )
      resolve([...downloads.values()]);
  };
  const attach = (event) => {
    if (frames.has(event.parentFrameId)) frames.add(event.frameId);
  };
  const begin = (event) => {
    if (frames.has(event.frameId)) {
      downloads.set(event.guid, { ...event, state: "inProgress" });
      resolveStarted();
      console.error("Provider browser download started:", JSON.stringify({
        filename: event.suggestedFilename,
        guid: event.guid,
        frameId: event.frameId,
        elapsedMs: Date.now() - (deadline - timeoutMs),
      }));
    } else {
      console.error("Ignoring browser download from another frame:", event.frameId);
    }
  };
  const progress = (event) => {
    const item = downloads.get(event.guid);
    if (!item) return;
    Object.assign(item, event);
    if (event.receivedBytes > maxBytes || event.totalBytes > maxBytes)
      reject(new Error(`Browser download exceeds ${maxBytes} bytes`));
    if (["canceled", "interrupted"].includes(event.state))
      reject(new Error(`Browser download ${event.state}`));
    check();
  };
  const addTree = (tree) => {
    frames.add(tree.frame.id);
    for (const child of tree.childFrames || []) addTree(child);
  };
  const watched = new Map();
  const setup = [];
  let closing = false;
  const watch = (client, observeDownloads = false) => {
    if (watched.has(client)) return;
    const onAttached = ({ sessionId, targetInfo }) => {
      if (closing || targetInfo.type !== "iframe") return;
      const child = client.connection()?.session(sessionId);
      if (child) watch(child, true);
    };
    watched.set(client, onAttached);
    client.on("Target.attachedToTarget", onAttached);
    if (observeDownloads) {
      // Out-of-process frames emit Page download events on their own target.
      // Reuse Puppeteer's existing child sessions, including frames created by
      // the export action; never take ownership of their download policy.
      client.on("Page.frameAttached", attach);
      client.on("Page.downloadWillBegin", begin);
      client.on("Page.downloadProgress", progress);
      const ready = client.send("Page.enable").then(async () => {
        addTree((await client.send("Page.getFrameTree")).frameTree);
      });
      setup.push(ready);
      ready.catch(error => { if (!closing && !client.detached) reject(error); });
    }
  };
  try {
    session.on("Page.frameAttached", attach);
    await session.send("Page.enable");
    addTree((await session.send("Page.getFrameTree")).frameTree);
    session.on("Page.downloadWillBegin", begin);
    session.on("Page.downloadProgress", progress);
    const mainClient = page.mainFrame().client;
    watch(mainClient);
    for (const frame of page.frames()) {
      if (frame.client !== mainClient) watch(frame.client, true);
    }
    await Promise.all(setup);
    const { browserContextIds } = await sendBrowserCommand(browser, "Target.getBrowserContexts");
    if (browserContextIds.includes(targetInfo.browserContextId)) {
      // Anonymous export contexts belong to this caller, including contexts
      // created through raw CDP that Puppeteer has not registered. Their
      // policy cannot reset the crawl owner's separate default context.
      await sendBrowserCommand(browser, "Browser.setDownloadBehavior", {
        behavior: "allowAndName", downloadPath, ...downloadContext,
      });
    } else if (path.resolve(downloadPath) !== path.resolve(resolveChromeLaunchOptions(loadConfig()).CHROME_DOWNLOADS_DIR)) {
      throw new Error("Shared browser downloads must use the crawl's CHROME_DOWNLOADS_DIR");
    }
    // Page events are deprecated but still supported in pinned Chrome. Browser
    // subscriptions require a policy override that resets default-context routing
    // on disconnect; Page events observe targets without owning that policy.
    timer = setTimeout(
      () =>
        reject(
          new Error(
            "Provider download did not complete before the timeout: " +
            JSON.stringify([...downloads.values()].map(({ state, receivedBytes, totalBytes }) =>
              ({ state, receivedBytes, totalBytes })))
          )
        ),
      remaining()
    );
    // Keep hidden download tabs rendering without selecting them. Existing
    // callers can use this helper without opening a managed export target.
    await session.send("Emulation.setFocusEmulationEnabled", { enabled: true });
    // Coordinate provider HTML download dialogs with the CSS modal closer.
    await page.evaluate(() => { document.documentElement.dataset.abxDownloadActive = "true"; });
    await Promise.race([trigger({ downloadStarted }), completed]);
    prepared = true;
    check();
    const results = await completed;
    for (const item of results) {
      // allowAndName gives every download its GUID filename, including on
      // platforms that omit the optional downloadProgress.filePath field.
      const source = await fs.promises.realpath(path.join(downloadPath, item.guid));
      const relative = path.relative(
        await fs.promises.realpath(downloadPath),
        source
      );
      if (!relative || (relative === ".." || relative.startsWith(".." + path.sep)) || path.isAbsolute(relative))
        throw new Error("Browser download escaped the download directory");
      const stat = await fs.promises.stat(source);
      if (!stat.isFile() || stat.size !== item.receivedBytes)
        throw new Error("Completed browser download size does not match");
      item.filePath = source;
    }
    succeeded = true;
    return results;
  } catch (error) {
    captureError = error;
    if (session.detached)
      console.error(`Provider download session closed: ${error.stack || error.message}`);
    throw error;
  } finally {
    closing = true;
    for (const [client, onAttached] of watched) {
      client.off("Target.attachedToTarget", onAttached);
      client.off("Page.frameAttached", attach);
      client.off("Page.downloadWillBegin", begin);
      client.off("Page.downloadProgress", progress);
    }
    clearTimeout(timer);
    await page.evaluate(() => { delete document.documentElement.dataset.abxDownloadActive; }).catch(() => {});
    session.off("Page.downloadWillBegin", begin);
    session.off("Page.downloadProgress", progress);
    for (const item of downloads.values()) {
      if (item.state === "inProgress")
        await sendBrowserCommand(browser, "Browser.cancelDownload", {
          guid: item.guid,
          ...downloadContext,
        }).catch(() => {});
    }
    if (!succeeded) {
      for (const item of downloads.values()) {
        // Only this page's CDP GUIDs; never guess suggested filenames shared
        // with downloads belonging to another tab.
        for (const suffix of ["", ".crdownload"]) {
          await fs.promises.unlink(path.join(downloadPath, item.guid + suffix)).catch((error) => {
            if (error.code !== "ENOENT") console.error(`Cannot remove interrupted download: ${error.message}`);
          });
        }
      }
    }
    if (!session.detached) {
      try {
        await session.detach();
      } catch (error) {
        // oxlint-disable-next-line no-unsafe-finally -- Only propagate cleanup failures after a successful capture.
        if (!captureError) throw error;
        console.error(`Provider download cleanup failed: ${error.stack || error.message}`);
      }
    }
    // Detaching a temporary session clears focus emulation for the target.
    // Restore only the persistent session belonging to our export tab.
    const exportFocusSession = exportFocusSessions.get(page);
    if (exportFocusSession && !exportFocusSession.detached && !page.isClosed() && Date.now() < deadline) {
      try {
        await withTimeout(
          () => exportFocusSession.send("Emulation.setFocusEmulationEnabled", { enabled: true }),
          remaining(),
          "Timed out restoring background export rendering"
        );
      } catch (error) {
        // oxlint-disable-next-line no-unsafe-finally -- Only propagate cleanup failures after a successful capture.
        if (!captureError) throw error;
        console.error(`Provider export focus cleanup failed: ${error.stack || error.message}`);
      }
    }
  }
}

function getTargetIdFromTarget(target) {
  if (!target) return null;
  return target._targetId || target._targetInfo?.targetId || null;
}

function getTargetIdFromPage(page) {
  if (!page || typeof page.target !== "function") return null;
  try {
    return getTargetIdFromTarget(page.target());
  } catch (error) {
    return null;
  }
}

async function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function cleanupLaunchArtifacts(outputDir, chromePid = null) {
  if (chromePid) {
    try {
      await killChrome(chromePid, outputDir);
    } catch (error) {}
  }

  try {
    await cleanupStaleChromeSessionArtifacts(outputDir, {
      probeTimeoutMs: 250,
    });
  } catch (error) {}
}

async function waitForBrowserPageReady(options = {}) {
  const {
    browser = null,
    puppeteer = null,
    cdpUrl = null,
    timeoutMs = 10000,
    requireAboutBlank = false,
    createPageIfMissing = true,
  } = options;

  let ownedBrowser = null;
  let connectedBrowser = browser;
  let createdProbePage = false;
  let lastError = null;
  const deadline = Date.now() + Math.max(timeoutMs, 0);

  if (!connectedBrowser) {
    const puppeteerModule = requirePuppeteerModule(
      puppeteer,
      "waitForBrowserPageReady"
    );
    connectedBrowser = await connectToBrowserEndpoint(puppeteerModule, cdpUrl, {
      defaultViewport: null,
    });
    ownedBrowser = connectedBrowser;
  }

  try {
    while (Date.now() <= deadline) {
      let pages = [];
      try {
        pages = await connectedBrowser.pages();
      } catch (error) {
        lastError = error;
      }

      let page =
        pages.find(
          (candidate) => candidate && candidate.target().url() === "about:blank"
        ) ||
        pages[0] ||
        null;
      if (
        (!page || (requireAboutBlank && page.target().url() !== "about:blank")) &&
        createPageIfMissing &&
        !createdProbePage
      ) {
        try {
          page = await connectedBrowser.newPage();
          createdProbePage = true;
        } catch (error) {
          lastError = error;
        }
      }

      if (page) {
        try {
          const url = page.url();
          if (requireAboutBlank && url !== "about:blank") {
            lastError = new Error(
              `Expected about:blank probe page, found ${url || "<empty>"}`
            );
          } else {
            const remainingMs = Math.max(250, deadline - Date.now());
            const title = await withTimeout(
              () => page.title(),
              remainingMs,
              `Timed out probing page title after ${remainingMs}ms`
            );
            const targetId = getTargetIdFromPage(page);
            if (!targetId) {
              throw new Error("Missing target ID for probe page");
            }
            return { browser: connectedBrowser, page, targetId, url, title };
          }
        } catch (error) {
          lastError = error;
        }
      } else if (!lastError) {
        lastError = new Error("No page targets available yet");
      }

      await sleep(100);
    }

    throw new Error(
      lastError?.message || "Timed out waiting for a usable Chrome page"
    );
  } finally {
    if (ownedBrowser) {
      try {
        await ownedBrowser.disconnect();
      } catch (disconnectError) {}
    }
  }
}

async function closeExistingTabs(browser) {
  let aboutBlankPage = null;
  let pages = [];

  try {
    pages = await browser.pages();
  } catch (error) {
    // Extension service-worker targets can disappear while Puppeteer enumerates
    // pages during launch. Chrome is already CDP-ready here; tab cleanup is a
    // best-effort hygiene step and must not invalidate the browser session.
    console.warn(`[⚠️] Could not enumerate Chrome tabs for cleanup: ${error}`);
    return;
  }

  // Target metadata exists before Puppeteer's frame tree is ready. Tab
  // selection must not call page.url(), which dereferences mainFrame() and
  // can throw "Requesting main frame too early!" during native startup.
  aboutBlankPage =
    pages.find((page) => page.target().url() === "about:blank") || null;
  if (!aboutBlankPage) {
    aboutBlankPage = await browser.newPage();
  }

  let cleanupPages = [];
  try {
    cleanupPages = await browser.pages();
  } catch (error) {
    console.warn(`[⚠️] Could not re-enumerate Chrome tabs for cleanup: ${error}`);
    return;
  }

  for (const page of cleanupPages) {
    const url = page.target().url() || "";
    if (
      page === aboutBlankPage ||
      // Chrome's first-run welcome is exposed as a page target, but it is
      // browser UI: Page.close can wait forever for its target destruction.
      // Preserve internal browser/extension pages and clean up web tabs only.
      /^(chrome|chrome-extension|chrome-untrusted|devtools):/.test(url)
    ) {
      continue;
    }
    try {
      await page.close();
    } catch (error) {}
  }
}

async function resolvePageByTargetId(browser, targetId, timeoutMs = 0) {
  const deadline = Date.now() + Math.max(timeoutMs, 0);
  let browserConnection = null;

  async function ensureBrowserDiscovery() {
    if (browserConnection) {
      return browserConnection;
    }
    try {
      browserConnection = getBrowserConnection(browser);
      await browserConnection.send("Target.setDiscoverTargets", {
        discover: true,
      });
    } catch (error) {
      browserConnection = null;
    }
    return browserConnection;
  }

  async function targetIsKnownToCdp() {
    const connection = await ensureBrowserDiscovery();
    if (!connection) {
      return false;
    }
    try {
      const { targetInfos = [] } = await connection.send("Target.getTargets");
      return targetInfos.some(
        (targetInfo) =>
          targetInfo?.targetId === targetId &&
          (!targetInfo.type || targetInfo.type === "page")
      );
    } catch (error) {
      return false;
    }
  }

  async function pageFromTarget(target) {
    if (!target) {
      return null;
    }
    try {
      return (await target.page()) || null;
    } catch (error) {
      return null;
    }
  }

  try {
    await ensureBrowserDiscovery();

    while (true) {
      const targets = browser.targets();
      const target = targets.find(
        (candidate) => getTargetIdFromTarget(candidate) === targetId
      );
      const targetPage = await pageFromTarget(target);
      if (targetPage) {
        return targetPage;
      }

      const remainingPageLookupMs = Math.max(deadline - Date.now(), 0);
      const pages = await withTimeout(
        () => browser.pages(),
        Math.min(Math.max(remainingPageLookupMs, 250), 1000),
        `Timed out listing pages while resolving target ${targetId}`
      );
      const pageMatch = pages.find(
        (page) => getTargetIdFromPage(page) === targetId
      );
      if (pageMatch) {
        return pageMatch;
      }

      const remainingMs = Math.max(deadline - Date.now(), 0);
      if (remainingMs > 0 && typeof browser.waitForTarget === "function") {
        const knownToCdp = await targetIsKnownToCdp();
        if (knownToCdp) {
          try {
            const waitedTarget = await browser.waitForTarget(
              (candidate) => getTargetIdFromTarget(candidate) === targetId,
              { timeout: Math.min(remainingMs, 250) }
            );
            const waitedPage = await pageFromTarget(waitedTarget);
            if (waitedPage) {
              return waitedPage;
            }
          } catch (error) {}
        }
      }

      if (Date.now() >= deadline) {
        return null;
      }

      await sleep(100);
    }
  } finally {
    // The root connection is owned by `browser` and disconnected by its caller.
    browserConnection = null;
  }
}

/**
 * Resolve a live browser-level CDP endpoint from an already-published session dir.
 *
 * This is the browser-level analogue to `connectToPage(...)`: it waits for the
 * marker contract, verifies the underlying session is still reusable, then
 * returns the raw persisted endpoint. Current `single-file-cli --browser-server`
 * expects the browser websocket endpoint; passing the HTTP DevTools base URL
 * makes it connect to `/` and fail with a 404 on Chrome 148.
 *
 * @param {string} [chromeSessionDir='../chrome'] - Session directory to inspect
 * @param {Object} [options={}] - Resolution options
 * @param {number} [options.timeoutMs=60000] - Timeout waiting for markers
 * @param {boolean} [options.requireTargetId=true] - Require target_id.txt
 * @returns {Promise<string>} - Browser-level CDP endpoint
 * @throws {Error} - If no reusable Chrome session is available
 */
async function getBrowserCdpUrl(chromeSessionDir = "../chrome", options = {}) {
  const { timeoutMs = 60000, requireTargetId = true } = options;
  const processIsLocal =
    options.processIsLocal ??
    (getEnv("CHROME_CDP_URL", "")
      ? false
      : getEnvBool("CHROME_IS_LOCAL", true));

  const state = await waitForChromeSessionState(chromeSessionDir, {
    timeoutMs,
    requireTargetId,
  });
  if (!state?.cdpUrl) {
    throw new Error(CHROME_SESSION_REQUIRED_ERROR);
  }

  const inspection = await inspectChromeSessionArtifacts(chromeSessionDir, {
    requireTargetId,
    probeTimeoutMs: Math.min(Math.max(timeoutMs, 250), 2000),
    processIsLocal,
  });
  if (inspection.stale || !inspection.state?.cdpUrl) {
    throw new Error(CHROME_SESSION_REQUIRED_ERROR);
  }

  const cdpUrl = inspection.state.cdpUrl;
  getPuppeteerConnectOptionsForCdpUrl(cdpUrl);

  const endpoint = new URL(cdpUrl);
  if (endpoint.protocol === "http:" || endpoint.protocol === "https:") {
    const versionUrl = new URL("/json/version", endpoint);
    const response = await fetch(versionUrl);
    if (!response.ok) {
      throw new Error(
        `Invalid CDP URL in chrome session: ${response.status} ${response.statusText}`
      );
    }
    const versionInfo = await response.json();
    if (!versionInfo?.webSocketDebuggerUrl) {
      throw new Error(
        "Invalid CDP URL in chrome session: missing webSocketDebuggerUrl"
      );
    }
    return versionInfo.webSocketDebuggerUrl;
  }

  return cdpUrl;
}

/**
 * Open a blank page target inside an existing crawl-level browser session.
 *
 * This helper only asks DevTools to create the target and returns its runtime
 * `targetId`. Persisting snapshot-level markers such as `target_id.txt`,
 * `cdp_url.txt`, or copied `browser.json` remains the responsibility of the
 * snapshot tab hook.
 *
 * @param {Object} options - Tab open options
 * @param {string} options.cdpUrl - Browser CDP websocket URL
 * @param {Object} options.puppeteer - Puppeteer module
 * @param {boolean} options.newWindow - Create without inheriting the active tab's native opener
 * @returns {Promise<{targetId: string}>}
 */
async function openTabInChromeSession(options = {}) {
  const { cdpUrl, puppeteer, timeoutMs = 10000, initialUrl = "about:blank", browserContextId, newWindow = false } = options;
  if (!cdpUrl) {
    throw new Error(CHROME_SESSION_REQUIRED_ERROR);
  }
  const puppeteerModule = requirePuppeteerModule(
    puppeteer,
    "openTabInChromeSession"
  );
  const { retry } = require("abxbus/retry");

  return retry({
    max_attempts: 1,
    semaphore_limit: 1,
    semaphore_name: "chrome.openTabInChromeSession",
    semaphore_scope: "multiprocess",
    semaphore_timeout: Math.max(Math.ceil(timeoutMs / 1000), 1),
    semaphore_lax: false,
  })(async function openSharedChromeTab() {
    return await withConnectedBrowser(
      {
        puppeteer: puppeteerModule,
        cdpUrl,
        connectOptions: { defaultViewport: null },
      },
      async (browser) => {
        const remainingMs = Math.max(
          1000,
          Math.min(5000, timeoutMs)
        );
        let targetId = null;
        try {
          targetId = await withTimeout(
            async () => {
              let needsWindow = newWindow;
              if (!needsWindow) {
                const { targetInfos } = await sendBrowserCommand(browser, "Target.getTargets");
                // Chrome can outlive its last window. A tab needs a window
                // in the requested context before it can reuse one.
                needsWindow = !targetInfos.some(target =>
                  target.type === "page" &&
                  (!browserContextId || target.browserContextId === browserContextId)
                );
              }
              const created = await sendBrowserCommand(
                browser,
                "Target.createTarget",
                { url: initialUrl, background: true, newWindow: needsWindow, ...(browserContextId ? { browserContextId } : {}) }
              );
              return created.targetId;
            },
            remainingMs,
            `Timed out creating new page after ${remainingMs}ms`
          );
          if (!targetId) {
            throw new Error("Failed to resolve target ID for new tab");
          }
          return { targetId };
        } catch (error) {
          if (targetId) {
            try {
              await closeTargetAndWait(browser, targetId, {
                timeoutMs: remainingMs,
              });
            } catch (closeError) {}
          }
          throw error;
        }
      }
    );
  })();
}

const EXPORT_PAGE_MAX_LIFETIME_MS = 60 * 60 * 1000;
const exportPageOwners = new Map();
let exportShutdownInstalled = false;
let exportShutdownPromise = null;

function installExportPageShutdown() {
  if (exportShutdownInstalled) return;
  exportShutdownInstalled = true;
  // Exporters are finite hooks: share safe signal delivery without inheriting
  // a recorder daemon's lifetime after downloads and browser disconnect finish.
  const install = require("../base/daemon_lifecycle.js").captureShutdownSignals({ keepAlive: false });
  install((signal) => {
    if (exportShutdownPromise) return exportShutdownPromise;
    const exitCode = process.exitCode ?? (signal === "SIGINT" ? 130 : 143);
    exportShutdownPromise = (async () => {
      // Close published targets immediately. Waiting for page attachment here
      // delays SIGTERM by the creation timeout. The existing nonce lease lets
      // the snapshot daemon reap a createTarget response that arrives after exit.
      try {
        await withTimeout(async () => {
          for (const owner of exportPageOwners.values()) {
            await sweepExportPages({
              ...owner,
              puppeteer: resolvePuppeteerModule(),
              closeAll: true,
              ownerPid: process.pid,
            });
          }
        }, 2000, "Chrome did not respond to export shutdown");
      } catch (error) {
        // Keep the lease for the snapshot daemon to reap after Chrome recovers.
        console.error(`[*] Could not close export targets on ${signal}: ${error.message}`);
      } finally {
        process.exit(exitCode);
      }
    })();
    return exportShutdownPromise;
  });
}

function exportPageLeasePaths(chromeSessionDir) {
  return { root: path.join(chromeRuntimeDir(chromeSessionDir), "export-tabs") };
}

function publishBrowserExportOwner(chromeSessionDir, lease) {
  const config = loadConfig(path.join(__dirname, "config.json"));
  const ownerDir =
    String(config.CHROME_ISOLATION || "crawl").toLowerCase() === "snapshot"
      ? path.resolve(chromeSessionDir)
      : path.join(path.resolve(config.CRAWL_DIR || getCrawlDir()), "chrome");
  const registry = path.join(chromeRuntimeDir(ownerDir), "export-snapshots");
  const owner = {
    chromeSessionDir: path.resolve(chromeSessionDir),
    cdpUrl: lease.cdpUrl,
    ownerTargetId: lease.ownerTargetId,
  };
  const key = crypto
    .createHash("sha256")
    .update(JSON.stringify(owner))
    .digest("hex");
  fs.mkdirSync(registry, { recursive: true });
  writeFileAtomic(path.join(registry, `${key}.json`), JSON.stringify(owner));
}

/** Browser owner fallback for a killed snapshot tab daemon; no tree scans. */
async function sweepBrowserExportPages({
  chromeSessionDir,
  cdpUrl,
  puppeteer,
  closeAll = false,
  offset = 0,
}) {
  const registry = path.join(
    chromeRuntimeDir(chromeSessionDir),
    "export-snapshots"
  );
  if (!fs.existsSync(registry) || !cdpUrl) return 0;
  const names = fs
    .readdirSync(registry)
    .filter((name) => /^[a-f0-9]{64}\.json$/.test(name));
  if (!names.length) return 0;
  const start = offset % names.length;
  const batch = closeAll
    ? names
    : [...names.slice(start), ...names.slice(0, start)].slice(0, 64);
  for (const name of batch) {
    const file = path.join(registry, name);
    try {
      const owner = JSON.parse(fs.readFileSync(file, "utf8"));
      if (
        typeof owner.chromeSessionDir !== "string" ||
        !path.isAbsolute(owner.chromeSessionDir) ||
        typeof owner.cdpUrl !== "string" ||
        typeof owner.ownerTargetId !== "string" ||
        crypto
          .createHash("sha256")
          .update(JSON.stringify(owner))
          .digest("hex") !== name.slice(0, -5)
      ) {
        throw new Error("Invalid Chrome export snapshot ownership");
      }
      if (cdpUrl.startsWith("ws") && owner.cdpUrl !== cdpUrl) continue;
      await sweepExportPages({ ...owner, cdpUrl, puppeteer, closeAll });
      const leases = readExportPageLeases(
        exportPageLeasePaths(owner.chromeSessionDir).root
      ).filter(
        ({ lease }) =>
          lease.cdpUrl === owner.cdpUrl &&
          lease.ownerTargetId === owner.ownerTargetId
      );
      if (!leases.length) fs.rmSync(file, { force: true });
    } catch (error) {
      if (error.code !== "ENOENT")
        console.error(
          `[*] Could not sweep browser export owner ${file}: ${error.message}`
        );
    }
  }
  return (start + batch.length) % names.length;
}

function startBrowserExportSweep(options) {
  let pending = null;
  let offset = 0;
  const timer = setInterval(() => {
    if (pending) return;
    pending = sweepBrowserExportPages({ ...options, offset })
      .then((nextOffset) => {
        offset = nextOffset;
      })
      .catch((error) =>
        console.error(
          `[*] Could not clean browser export pages: ${error.message}`
        )
      )
      .finally(() => {
        pending = null;
      });
  }, 1000);
  return async () => {
    clearInterval(timer);
    if (pending) await pending;
    await sweepBrowserExportPages({ ...options, closeAll: true });
  };
}

function readExportPageLeases(root) {
  if (!fs.existsSync(root)) return [];
  return fs
    .readdirSync(root)
    .filter((name) => /^[a-f0-9]{32}\.json$/.test(name))
    .flatMap((name) => {
      const file = path.join(root, name);
      try {
        const lease = JSON.parse(fs.readFileSync(file, "utf8"));
        if (
          lease.nonce !== name.slice(0, -5) ||
          lease.initialUrl !== `about:blank#abx-export-${lease.nonce}` ||
          typeof lease.cdpUrl !== "string" ||
          !lease.ownerTargetId ||
          !Number.isInteger(lease.pid) ||
          lease.pid <= 0 ||
          !Number.isFinite(lease.createdAt) ||
          !Number.isFinite(lease.expiresAt) ||
          lease.expiresAt > lease.createdAt + EXPORT_PAGE_MAX_LIFETIME_MS ||
          (lease.targetId &&
            (typeof lease.targetId !== "string" ||
              lease.targetId === lease.ownerTargetId))
        ) {
          throw new Error(`Invalid Chrome export tab ownership: ${file}`);
        }
        if (
          lease.ephemeralContextId &&
          (typeof lease.ephemeralContextId !== "string" ||
            lease.ephemeralContextId === lease.ownerBrowserContextId)
        )
          throw new Error("Invalid isolated export browser context");
        return [{ file, lease }];
      } catch (error) {
        console.error(
          `[*] Skipping invalid Chrome export ownership ${file}: ${error.message}`
        );
        return [];
      }
    });
}

/** Open a leased export target; anonymous exports can opt into isolated storage. */
async function openExportPage({
  page,
  chromeSessionDir,
  timeoutMs = getEnvInt("TIMEOUT", 60) * 1000,
  isolateStorage = false,
}) {
  if (exportShutdownPromise)
    throw new Error("Export page process is shutting down");
  installExportPageShutdown();
  const owner = {
    chromeSessionDir,
    cdpUrl: page.browser().wsEndpoint(),
    ownerTargetId: getTargetIdFromPage(page),
  };
  exportPageOwners.set(
    `${path.resolve(chromeSessionDir)}:${owner.ownerTargetId}`,
    owner
  );
  return createExportPage({
    page,
    chromeSessionDir,
    timeoutMs,
    isolateStorage,
  });
}

async function createExportPage({
  page,
  chromeSessionDir,
  timeoutMs,
  isolateStorage,
}) {
  if (!Number.isFinite(timeoutMs) || timeoutMs <= 0)
    throw new Error("Export page timeout must be positive");
  const createdAt = Date.now();
  const browser = page.browser();
  const cdpUrl = browser.wsEndpoint();
  const ownerTargetId = getTargetIdFromPage(page);
  const paths = exportPageLeasePaths(chromeSessionDir);
  const nonce = crypto.randomBytes(16).toString("hex");
  const file = path.join(paths.root, `${nonce}.json`);
  const lease = {
    nonce,
    cdpUrl,
    ownerTargetId,
    pid: process.pid,
    createdAt,
    expiresAt:
      createdAt + Math.min(EXPORT_PAGE_MAX_LIFETIME_MS, Math.max(1, timeoutMs)),
    initialUrl: `about:blank#abx-export-${nonce}`,
    targetId: null,
  };
  const checkOwner = () => {
    const publishedOwner = fs
      .readFileSync(
        path.join(path.resolve(chromeSessionDir), "target_id.txt"),
        "utf8"
      )
      .trim();
    if (!ownerTargetId || publishedOwner !== ownerTargetId)
      throw new Error("Export page does not own the snapshot Chrome target");
    if (
      exportShutdownPromise ||
      fs.existsSync(path.join(paths.root, `.closing-${ownerTargetId}`))
    ) {
      throw new Error("Snapshot Chrome target is shutting down");
    }
  };
  const remaining = () => {
    const budget = lease.expiresAt - Date.now();
    if (budget <= 0)
      throw new Error("Export page creation exceeded the hook deadline");
    return Math.min(10000, budget);
  };
  const checkLease = () => {
    checkOwner();
    remaining();
    if (!fs.existsSync(file))
      throw new Error("Chrome export target was already cleaned up");
  };
  try {
    checkOwner();
    fs.mkdirSync(paths.root, { recursive: true });
    writeFileAtomic(file, JSON.stringify(lease));
    publishBrowserExportOwner(chromeSessionDir, lease);
    const { targetInfo } = await withTimeout(
      () =>
        sendBrowserCommand(browser, "Target.getTargetInfo", {
          targetId: ownerTargetId,
        }),
      remaining(),
      "Timed out resolving export page browser context"
    );
    lease.ownerBrowserContextId = targetInfo.browserContextId || null;
    if (isolateStorage) {
      // Owned by this hook's connection: a hard crash also disposes this
      // anonymous context without touching the capture persona's storage.
      const created = await withTimeout(
        () =>
          sendBrowserCommand(browser, "Target.createBrowserContext", {
            disposeOnDetach: true,
          }),
        remaining(),
        "Timed out creating isolated export browser context"
      );
      lease.ephemeralContextId = created.browserContextId;
      if (
        !lease.ephemeralContextId ||
        lease.ephemeralContextId === lease.ownerBrowserContextId
      ) {
        throw new Error(
          "Chrome did not create a separate export browser context"
        );
      }
      writeFileAtomic(file, JSON.stringify(lease));
    }
    checkLease();
    const opened = await openTabInChromeSession({
      cdpUrl,
      puppeteer: resolvePuppeteerModule(),
      timeoutMs: remaining(),
      initialUrl: lease.initialUrl,
      browserContextId: lease.ephemeralContextId || targetInfo.browserContextId,
      // A fresh isolated context has no window in which Chrome can add a tab.
      newWindow: Boolean(lease.ephemeralContextId),
    });
    lease.targetId = opened.targetId;
    checkLease();
    writeFileAtomic(file, JSON.stringify(lease));
    publishBrowserExportOwner(chromeSessionDir, lease);
    const target = await browser.waitForTarget(
      (target) => getTargetIdFromTarget(target) === lease.targetId,
      { timeout: remaining() }
    );
    const exportPage = await withTimeout(
      () => target.page(),
      remaining(),
      "Timed out attaching export page"
    );
    if (!exportPage) throw new Error("Chrome export target is not a page");
    // Existing screenshot/mobile capture hooks use focus emulation to keep
    // rendering active without selecting a tab in the user's browser.
    const focusSession = await withTimeout(
      () => exportPage.createCDPSession(),
      remaining(),
      "Timed out attaching export focus session"
    );
    await withTimeout(
      () =>
        focusSession.send("Emulation.setFocusEmulationEnabled", {
          enabled: true,
        }),
      remaining(),
      "Timed out enabling background export rendering"
    );
    exportFocusSessions.set(exportPage, focusSession);
    checkLease();
    return exportPage;
  } catch (error) {
    if (fs.existsSync(file)) {
      lease.expiresAt = Math.min(lease.expiresAt, Date.now());
      writeFileAtomic(file, JSON.stringify(lease));
      // Preserve the intent if creation's response was lost; the daemon can
      // find only this nonce URL, never an unrelated blank/capture tab.
    }
    if (lease.targetId || lease.ephemeralContextId) {
      try {
        if (lease.targetId) {
          await closeTargetAndWait(browser, lease.targetId);
        }
        await disposeExportContext(browser, lease);
        fs.rmSync(file, { force: true });
      } catch (closeError) {}
    }
    throw error;
  }
}

async function disposeExportContext(browser, lease) {
  if (!lease.ephemeralContextId) return;
  if (lease.ephemeralContextId === lease.ownerBrowserContextId)
    throw new Error("Refusing to dispose the capture persona context");
  const { targetInfos } = await sendBrowserCommand(
    browser,
    "Target.getTargets"
  );
  const owner = targetInfos.find(
    (target) => target.targetId === lease.ownerTargetId
  );
  if (owner?.browserContextId === lease.ephemeralContextId)
    throw new Error("Refusing to dispose the live capture persona context");
  const { browserContextIds } = await sendBrowserCommand(
    browser,
    "Target.getBrowserContexts"
  );
  if (browserContextIds.includes(lease.ephemeralContextId)) {
    await sendBrowserCommand(browser, "Target.disposeBrowserContext", {
      browserContextId: lease.ephemeralContextId,
    });
  }
}

/** Close only an export target registered by this snapshot in this browser. */
async function closeExportPage({ page, chromeSessionDir }) {
  const browser = page.browser();
  const targetId = getTargetIdFromPage(page);
  const paths = exportPageLeasePaths(chromeSessionDir);
  if (!fs.existsSync(paths.root)) return false;
  let publishedOwner = null;
  try {
    publishedOwner = fs
      .readFileSync(
        path.join(path.resolve(chromeSessionDir), "target_id.txt"),
        "utf8"
      )
      .trim();
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  const owned = readExportPageLeases(paths.root).find(
    ({ lease }) =>
      lease.targetId === targetId &&
      lease.cdpUrl === browser.wsEndpoint() &&
      lease.ownerTargetId === publishedOwner &&
      lease.pid === process.pid
  );
  if (!owned) return false;
  await closeTargetAndWait(browser, targetId, { page });
  await disposeExportContext(browser, owned.lease);
  fs.rmSync(owned.file, { force: true });
  return true;
}

/** Snapshot daemon cleanup survives an exporter crash and bounds every lease. */
async function sweepExportPages({
  chromeSessionDir,
  cdpUrl,
  ownerTargetId,
  puppeteer,
  closeAll = false,
  ownerPid = null,
}) {
  if (!cdpUrl || !ownerTargetId) return;
  const paths = exportPageLeasePaths(chromeSessionDir);
  if (!closeAll && !fs.existsSync(paths.root)) return;
  if (closeAll && ownerPid === null) {
    fs.mkdirSync(paths.root, { recursive: true });
    writeFileAtomic(path.join(paths.root, `.closing-${ownerTargetId}`), "");
  }
  const owned = readExportPageLeases(paths.root).filter(
    ({ lease }) =>
      lease.ownerTargetId === ownerTargetId &&
      (ownerPid === null || lease.pid === ownerPid) &&
      (closeAll || Date.now() >= lease.expiresAt || !isProcessAlive(lease.pid))
  );
  if (!owned.length) return;
  await withConnectedBrowser(
    { cdpUrl, puppeteer, connectOptions: { defaultViewport: null } },
    async (browser) => {
      const { targetInfos } = await sendBrowserCommand(
        browser,
        "Target.getTargets"
      );
      for (const { file, lease } of owned) {
        if (lease.cdpUrl !== browser.wsEndpoint()) continue;
        const target = lease.targetId
          ? targetInfos.find((target) => target.targetId === lease.targetId)
          : targetInfos.find(
              (target) =>
                target.type === "page" && target.url === lease.initialUrl
            );
        if (target && target.targetId !== ownerTargetId) {
          await closeTargetAndWait(browser, target.targetId, {
            stopNavigation: true,
          });
        }
        await disposeExportContext(browser, lease);
        // A stopped/crashed creator can still have a createTarget command in
        // flight. Preserve its nonce intent until that exact target appears.
        if (target || lease.targetId || lease.ephemeralContextId)
          fs.rmSync(file, { force: true });
      }
    }
  );
}

/**
 * Close a tab by target ID in an existing Chrome session.
 *
 * @param {Object} options - Tab close options
 * @param {string} options.cdpUrl - Browser CDP websocket URL
 * @param {string} options.targetId - Target ID to close
 * @param {Object} options.puppeteer - Puppeteer module
 * @returns {Promise<boolean>} - True if a tab was found and closed
 */
async function closeTabInChromeSession(options = {}) {
  const { cdpUrl, targetId, puppeteer } = options;
  if (!cdpUrl || !targetId) {
    return false;
  }
  const puppeteerModule = requirePuppeteerModule(
    puppeteer,
    "closeTabInChromeSession"
  );

  return withConnectedBrowser(
    {
      puppeteer: puppeteerModule,
      cdpUrl,
      connectOptions: { defaultViewport: null },
    },
    async (browser) => {
      return await closeTargetAndWait(browser, targetId, {
        timeoutMs: options.timeoutMs || 10000,
      });
    }
  );
}

/**
 * Attach to a persisted session directory and resolve the corresponding page.
 *
 * This is the high-level handoff from filesystem readiness markers to a live
 * Puppeteer page object. On success it transfers browser ownership to the
 * caller; on failure before handoff it disconnects immediately so callers do
 * not inherit half-initialized state.
 *
 * @param {Object} options - Connection options
 * @param {string} [options.chromeSessionDir='../chrome'] - Path to chrome session directory
 * @param {number} [options.timeoutMs=60000] - Timeout for waiting
 * @param {boolean} [options.requireBrowserReady=false] - Require browser.json to be ready
 * @param {boolean} [options.waitForNavigationComplete=false] - Wait for navigation.json success before attaching
 * @param {number} [options.pageLoadTimeoutMs=timeoutMs] - Timeout for navigation.json readiness
 * @param {number} [options.postLoadDelayMs=0] - Additional delay after successful navigation
 * @param {number} [options.missingTargetGraceMs=3000] - How long to tolerate a missing published target before failing
 * @param {Object} options.puppeteer - Puppeteer module
 * @returns {Promise<Object>} - { browser, page, cdpSession, targetId, cdpUrl, extensions }
 * @throws {Error} - If connection fails or page not found
 */
async function connectToPage(options = {}) {
  const {
    chromeSessionDir = "../chrome",
    timeoutMs = 60000,
    requireBrowserReady = false,
    waitForNavigationComplete: shouldWaitForNavigationComplete = false,
    pageLoadTimeoutMs = timeoutMs,
    postLoadDelayMs = 0,
    missingTargetGraceMs = 3000,
    puppeteer,
  } = options;

  const initialInspection = await inspectChromeSessionArtifacts(
    chromeSessionDir,
    {
      requireTargetId: true,
      validateLiveness: false,
    }
  );
  if (!initialInspection.hasArtifacts) {
    throw new Error(CHROME_SESSION_REQUIRED_ERROR);
  }
  if (!initialInspection.state?.cdpUrl) {
    throw new Error(CHROME_SESSION_REQUIRED_ERROR);
  }
  getPuppeteerConnectOptionsForCdpUrl(initialInspection.state.cdpUrl);
  const sessionPaths = getChromeSessionPaths(chromeSessionDir);
  if (!initialInspection.state?.targetId) {
    const hasLaterSnapshotMarkers = [
      sessionPaths.urlFile,
      sessionPaths.navigationFile,
    ].some((filePath) => fs.existsSync(filePath));
    if (hasLaterSnapshotMarkers) {
      throw new Error("No target_id.txt found");
    }
  }

  if (shouldWaitForNavigationComplete) {
    await waitForNavigationComplete(
      chromeSessionDir,
      pageLoadTimeoutMs,
      postLoadDelayMs
    );
  }

  const resolvedPuppeteer = puppeteer || resolvePuppeteerModule();
  const processIsLocal = !getEnv("CHROME_CDP_URL", "") && getEnvBool("CHROME_IS_LOCAL", true);

  const deadline = Date.now() + timeoutMs;
  let lastError = new Error(CHROME_SESSION_REQUIRED_ERROR);
  let missingTargetKey = null;
  let missingTargetSince = 0;
  const staleTargetGraceMs = Math.min(
    timeoutMs,
    Math.max(0, missingTargetGraceMs)
  );

  while (Date.now() < deadline) {
    // The tab monitor may invalidate a crashed target while attachment is
    // already waiting. A completed/failed navigation distinguishes it from
    // a target that has not been published yet during normal startup.
    if (!readSessionTextFile(sessionPaths.targetIdFile) && fs.existsSync(sessionPaths.navigationFile)) {
      throw new Error("No target_id.txt found");
    }
    const remainingMs = Math.max(deadline - Date.now(), 0);
    const state = await waitForChromeSessionState(chromeSessionDir, {
      timeoutMs: Math.min(remainingMs, 500),
      requireTargetId: true,
      requireBrowserReady,
    });
    if (!state) {
      missingTargetKey = null;
      missingTargetSince = 0;
      if (Date.now() >= deadline) {
        break;
      }
      await sleep(100);
      continue;
    }

    const targetId = state.targetId;
    const operationTimeoutMs = Math.min(
      Math.max(remainingMs, 250),
      processIsLocal ? 2000 : 10000
    );
    const browser = await withTimeout(
      () =>
        connectToBrowserEndpoint(resolvedPuppeteer, state.cdpUrl, {
          defaultViewport: null,
          // DOM-only hooks and hooks with their own Network.enable listener
          // don't need Puppeteer to collect a second copy of every request.
          networkEnabled: options.networkEnabled ?? true,
          protocolTimeout: remainingMs,
        }),
      operationTimeoutMs,
      `Timed out connecting to page browser at ${state.cdpUrl}`,
      (lateBrowser) => lateBrowser.disconnect()
    ).catch((error) => {
      // Puppeteer may reject with a WebSocket ErrorEvent. Its underlying
      // socket error carries the reason even when the event message is empty.
      const cause = error?.error ?? error;
      // Node can return an AggregateError with an empty message when
      // several addresses fail. Keep the socket errors in the cause chain.
      const reason = cause?.message || cause?.errors?.find?.(err => err?.message)?.message ||
        cause?.code || error?.message || (typeof cause === "string" && cause);
      lastError = cause instanceof Error && cause.message
        ? cause
        : new Error(reason || "CDP connection failed", { cause: error });
      return null;
    });

    if (!browser) {
      // The published endpoint can outlive Chrome after SIGKILL. A failed
      // connection alone is not terminal while a local browser is still
      // starting or while an externally supplied endpoint can recover.
      if (
        processIsLocal &&
        state.ready &&
        state.pid &&
        !isProcessAlive(state.pid, { uncertainIsAlive: true }) &&
        readSessionTextFile(sessionPaths.cdpFile) === state.cdpUrl &&
        readSessionTextFile(sessionPaths.chromePidFile) === String(state.pid)
      ) {
        throw new Error(`Chrome process exited while connecting to CDP: ${lastError.message}`, { cause: lastError });
      }
      if (Date.now() >= deadline) break;
      await sleep(100);
      continue;
    }

    try {
      let page = null;

      if (targetId) {
        page = await resolvePageByTargetId(
          browser,
          targetId,
          Math.min(remainingMs, processIsLocal ? 1000 : operationTimeoutMs)
        );
        if (!page) {
          const currentTargetKey = `${state.cdpUrl}::${targetId}`;
          const now = Date.now();
          if (missingTargetKey !== currentTargetKey) {
            missingTargetKey = currentTargetKey;
            missingTargetSince = now;
          } else if (now - missingTargetSince >= staleTargetGraceMs) {
            const error = new Error(
              `Target ${targetId} not found in Chrome session`
            );
            error.code = "TARGET_NOT_FOUND_STABLE";
            throw error;
          }
          throw new Error(`Target ${targetId} not found in Chrome session`);
        }
        missingTargetKey = null;
        missingTargetSince = 0;
      }

      if (!page) {
        throw new Error(`Target ${targetId} not found in Chrome session`);
      }
      if (getTargetIdFromPage(page) !== targetId) {
        throw new Error(`Resolved page does not match target ${targetId}`);
      }
      // A redirect can replace the captured page after navigation.json
      // was written. Chrome's internal error document is a live target,
      // so waiting for another attachment would only capture it again.
      if (shouldWaitForNavigationComplete && page.url().startsWith("chrome-error:")) {
        throw Object.assign(new Error("Navigation committed an unreachable error page"), {
          code: "UNREACHABLE_DOCUMENT",
        });
      }
      if (options.captureResponseBodies === false) {
        // Puppeteer has already enabled Network on its own frame client.
        // Keep its request/response events, but let the responses recorder
        // alone retain payloads. A new CDP session cannot change this cache.
        await page.mainFrame().client.send("Network.enable", {
          maxTotalBufferSize: 0,
          maxResourceBufferSize: 0,
        });
      }
      const cdpSession = await withTimeout(
        () => page.target().createCDPSession(),
        operationTimeoutMs,
        `Timed out attaching to target ${targetId || "page"}`
      );

      return {
        ...state,
        browser,
        page,
        cdpSession,
        targetId,
      };
    } catch (error) {
      lastError = error instanceof Error ? error : new Error(String(error));
      try {
        await browser.disconnect();
      } catch (disconnectError) {}
      if (lastError.code === "TARGET_NOT_FOUND_STABLE" || lastError.code === "UNREACHABLE_DOCUMENT") {
        break;
      }
    }

    if (Date.now() >= deadline) {
      break;
    }
    await sleep(100);
  }

  throw lastError;
}

function loadInstalledExtensionsFromCache(extensionsDir = getExtensionsDir()) {
  const installedExtensions = [];
  const selectedPlugins = new Set(
    getEnvArray("PLUGINS")
      .map((name) => String(name).trim().toLowerCase())
      .filter(Boolean)
  );
  const hasSelection = selectedPlugins.size > 0;
  // Selection includes declared dependencies, just like the runner catalog.
  // Reading a cache directory alone must not activate unrelated plugins.
  for (const name of selectedPlugins) {
    if (!/^[a-z0-9_]+$/.test(name)) continue;
    try {
      const config = JSON.parse(
        fs.readFileSync(path.join(__dirname, "..", name, "config.json"), "utf-8")
      );
      for (const dependency of config.required_plugins || []) {
        selectedPlugins.add(String(dependency).toLowerCase());
      }
    } catch (error) {}
  }

  if (!fs.existsSync(extensionsDir)) {
    return { installedExtensions };
  }

  for (const file of fs.readdirSync(extensionsDir)) {
    if (!file.endsWith(".extension.json")) continue;

    try {
      const extPath = path.join(extensionsDir, file);
      const extData = JSON.parse(fs.readFileSync(extPath, "utf-8"));
      const pluginName = String(extData.name || "").trim().toLowerCase();
      const pluginConfig = path.join(__dirname, "..", pluginName, "config.json");
      // Unknown extensions are user-managed extras: preserve their loading.
      // Built-in caches use the plugin's stable name, not a localized Web
      // Store display name or extension ID.
      if (/^[a-z0-9_]+$/.test(pluginName) && fs.existsSync(pluginConfig)) {
        const config = JSON.parse(fs.readFileSync(pluginConfig, "utf-8"));
        const enabledKey = `${pluginName.toUpperCase()}_ENABLED`;
        const enabled = config.properties?.[enabledKey];
        if (enabled && !getEnvBool(enabledKey, enabled.default !== false)) continue;
        if (hasSelection && !selectedPlugins.has(pluginName)) continue;
        extData.load_on_demand =
          config["x-chrome-extension-load"] === "on-demand";
      }
      if (!extData.unpacked_path || !fs.existsSync(extData.unpacked_path))
        continue;
      delete extData.id;
      delete extData.target;
      delete extData.target_type;
      delete extData.target_url;
      delete extData.manifest;
      delete extData.manifest_version;
      delete extData.load_error;
      delete extData.target_error;
      installedExtensions.push(extData);
    } catch (error) {}
  }

  // Setup hooks may prepare a private copy of an installed extension without
  // mutating the shared package cache. Only replace extensions selected above:
  // a preparation file must never enable an otherwise disabled plugin.
  const selected = installedExtensions.filter((extension) => {
    if (!/^[a-z0-9_]+$/.test(extension.name || "")) return true;
    const preparedPath = path.join(
      getCrawlDir(), "chrome", "extensions", `${extension.name}.extension.json`
    );
    if (!fs.existsSync(preparedPath)) return true;
    const prepared = JSON.parse(fs.readFileSync(preparedPath, "utf-8"));
    // Only the owning plugin knows whether its prerequisites are present.
    // Exclude its opt-out from browser.json too, so later hooks don't treat
    // an extension in the package cache as active in this browser.
    if (prepared.name === extension.name && prepared.version === extension.version &&
        prepared.enabled === false) {
      return false;
    }
    if (prepared.name !== extension.name || prepared.version !== extension.version ||
        typeof prepared.unpacked_path !== "string" ||
        !fs.existsSync(path.join(prepared.unpacked_path, "manifest.json"))) {
      throw new Error(`Invalid prepared Chrome extension: ${extension.name}`);
    }
    const manifest = JSON.parse(fs.readFileSync(
      path.join(prepared.unpacked_path, "manifest.json"), "utf-8"
    ));
    if (manifest.version !== extension.version) {
      throw new Error(`Prepared Chrome extension version mismatch: ${extension.name}`);
    }
    extension.prepared = true;
    extension.unpacked_path = prepared.unpacked_path;
    return true;
  });
  return { installedExtensions: selected };
}

function writeCookiesFile(cookies, outputPath) {
  const lines = [
    "# Netscape HTTP Cookie File",
    "# https://curl.se/docs/http-cookies.html",
    "# This file was generated by ArchiveBox persona cookie extraction",
    "#",
    "# Format: domain\\tincludeSubdomains\\tpath\\tsecure\\texpiry\\tname\\tvalue",
    "",
  ];
  for (const cookie of cookies) {
    // Storage.getCookies marks domain cookies with a leading dot. CDP has
    // no hostOnly field, so synthesizing a dot would broaden host cookies.
    lines.push([
      (cookie.httpOnly ? "#HttpOnly_" : "") + cookie.domain,
      cookie.domain.startsWith(".") ? "TRUE" : "FALSE",
      cookie.path || "/",
      cookie.secure ? "TRUE" : "FALSE",
      cookie.expires > 0 ? Math.floor(cookie.expires) : 0,
      cookie.name,
      cookie.value,
    ].join("\t"));
  }
  fs.mkdirSync(path.dirname(outputPath), { recursive: true });
  writeFileAtomic(outputPath, lines.join("\n") + "\n");
}

function parseCookiesTxt(contents) {
  const cookies = [];
  let skipped = 0;

  for (const rawLine of contents.split(/\r?\n/)) {
    // A trailing tab separates the name from a valid empty value.
    const line = rawLine.trimStart();
    if (!line) continue;

    let httpOnly = false;
    let dataLine = line;

    if (dataLine.startsWith("#HttpOnly_")) {
      httpOnly = true;
      dataLine = dataLine.slice("#HttpOnly_".length);
    } else if (dataLine.startsWith("#")) {
      continue;
    }

    const parts = dataLine.split("\t");
    if (parts.length < 7) {
      skipped += 1;
      continue;
    }

    const [
      domainRaw,
      includeSubdomainsRaw,
      pathRaw,
      secureRaw,
      expiryRaw,
      name,
      value,
    ] = parts;
    if (!name || !domainRaw) {
      skipped += 1;
      continue;
    }

    const includeSubdomains =
      (includeSubdomainsRaw || "").toUpperCase() === "TRUE";
    let domain = domainRaw;
    if (includeSubdomains && !domain.startsWith(".")) domain = `.${domain}`;
    if (!includeSubdomains && domain.startsWith(".")) domain = domain.slice(1);

    const cookie = {
      name,
      value,
      domain,
      path: pathRaw || "/",
      secure: (secureRaw || "").toUpperCase() === "TRUE",
      httpOnly,
    };

    const expires = parseInt(expiryRaw, 10);
    if (!isNaN(expires) && expires > 0) {
      cookie.expires = expires;
    }

    cookies.push(cookie);
  }

  return { cookies, skipped };
}

function readCookiesFromFile(cookiesFile) {
  if (!cookiesFile) return;

  if (!fs.existsSync(cookiesFile)) {
    if (cookiesFile.endsWith(".json")) {
      throw startupValidationError("missing_auth_file");
    }
    console.error(`[!] Cookies file not found: ${cookiesFile}; continuing without cookie import`);
    return;
  }

  let contents = "";
  try {
    contents = fs.readFileSync(cookiesFile, "utf-8");
  } catch (e) {
    throw new Error(`Failed to read cookies: ${e.message}`);
  }

  let auth = null;
  if (cookiesFile.endsWith(".json")) {
    try {
      auth = JSON.parse(contents);
    } catch {
      throw startupValidationError(contents.trim() ? "invalid_auth_json" : "empty_auth_json");
    }
    if (!auth || typeof auth !== "object" || Array.isArray(auth)) {
      throw new Error("Cookie export must be a JSON object");
    }
  }
  let { cookies, skipped } = auth
    ? { cookies: Object.hasOwn(auth, "cookies") ? auth.cookies : [], skipped: 0 }
    : parseCookiesTxt(contents);
  if (!Array.isArray(cookies)) throw new Error("Cookie export must contain a cookies array");
  const extensionSync = auth?.SOURCE === "archivebox-browser-extension" && Object.hasOwn(auth, "cookies");
  if (extensionSync) {
    // WebExtensions cookies use different field names / enum values than CDP.
    cookies = cookies.map(cookie => {
      if (!cookie || typeof cookie.domain !== "string" || !cookie.domain ||
          typeof cookie.name !== "string" || typeof cookie.value !== "string") {
        throw new Error("Invalid extension cookie: domain, name and value are required");
      }
      if (cookie.partitionKey) {
        throw new Error("Partitioned extension cookies are not supported; existing cookies were left unchanged");
      }
      const imported = {
        name: cookie.name,
        value: cookie.value,
        domain: cookie.domain,
        path: cookie.path || "/",
        secure: Boolean(cookie.secure),
        httpOnly: Boolean(cookie.httpOnly),
      };
      if (cookie.expirationDate != null) imported.expires = cookie.expirationDate;
      const sameSite = String(cookie.sameSite || "").toLowerCase();
      if (sameSite && sameSite !== "unspecified") {
        const normalized = { no_restriction: "None", none: "None", lax: "Lax", strict: "Strict" }[sameSite];
        if (!normalized) throw new Error(`Invalid cookie sameSite value: ${sameSite}`);
        imported.sameSite = normalized;
      }
      return imported;
    });
  }
  return { cookies, skipped, extensionSync };
}

async function importCookiesFromFile(browser, cookiesFile, userDataDir, {reconcileExtension = true} = {}) {
  const files = [...new Set((Array.isArray(cookiesFile) ? cookiesFile : [cookiesFile]).filter(Boolean))];
  if (!files.length) return 0;
  // Parse every artifact before changing the browser. Rich auth.json cookies
  // come last and replace Netscape duplicates without losing SameSite/expiry.
  const sources = files.map(readCookiesFromFile).filter(Boolean);
  const cookieKey = cookie => JSON.stringify([
    cookie.domain || new URL(cookie.url).hostname,
    cookie.path || "/",
    cookie.name,
    cookie.partitionKey ? [cookie.partitionKey.topLevelSite, cookie.partitionKey.hasCrossSiteAncestor] : null,
  ]);
  const cookies = [...new Map(sources.flatMap(source => source.cookies).map(cookie => [cookieKey(cookie), cookie])).values()];
  const extensionSources = sources.filter(source => source.extensionSync);
  const extensionSync = reconcileExtension && extensionSources.length > 0;
  const skipped = sources.reduce((total, source) => total + source.skipped, 0);
  if (cookies.length === 0 && !extensionSync) {
    console.error("[!] No cookies found to import");
    return 0;
  }

  console.error(
    `[*] Importing ${cookies.length} cookies from ${files.join(", ")}...`
  );
  if (skipped) {
    console.error(`[*] Skipped ${skipped} malformed cookie line(s)`);
  }
  if (!userDataDir) {
    console.error(
      "[!] CHROME_USER_DATA_DIR not set; cookies will not persist beyond this session"
    );
  }

  const page = await browser.newPage();
  const client = await page.target().createCDPSession();
  try {
    await client.send("Network.enable");

    // Extension exports are the complete cookie set for their selected domains.
    // Remember domains only (never values) so removing a domain or clearing the
    // export also removes its old cookies from a reused persistent profile.
    const syncStateFile = extensionSync && userDataDir
      ? path.join(userDataDir, ".archivebox-extension-cookie-domains.json")
      : null;
    const previousDomains = syncStateFile && fs.existsSync(syncStateFile)
      ? JSON.parse(fs.readFileSync(syncStateFile, "utf8"))
      : [];
    const syncedDomains = extensionSync
      ? [...new Set(extensionSources.flatMap(source => source.cookies).map(cookie => cookie.domain.replace(/^\./, "")))]
      : [];
    if (!Array.isArray(previousDomains) || previousDomains.some(domain => typeof domain !== "string")) {
      throw new Error("Invalid extension cookie domain state");
    }
    const managedDomains = new Set([...previousDomains, ...syncedDomains]);
    const incomingKeys = new Set(cookies.map(cookieKey));
    const staleCookies = extensionSync
      ? (await client.send("Network.getAllCookies")).cookies.filter(cookie =>
          managedDomains.has(cookie.domain.replace(/^\./, "")) &&
          (cookie.partitionKey || !incomingKeys.has(cookieKey(cookie))))
      : [];

    const chunkSize = 200;
    let imported = 0;
    for (let i = 0; i < cookies.length; i += chunkSize) {
      const chunk = cookies.slice(i, i + chunkSize);
      try {
        await client.send("Network.setCookies", { cookies: chunk });
        imported += chunk.length;
      } catch (e) {
        throw new Error(`Failed to import cookies ${i + 1}-${i + chunk.length}: ${e.message}`);
      }
    }

    // Import first: a rejected payload must never clear the previous login.
    for (const cookie of staleCookies) {
      await client.send("Network.deleteCookies", {
        name: cookie.name,
        domain: cookie.domain,
        path: cookie.path,
        ...(cookie.partitionKey ? { partitionKey: cookie.partitionKey } : {}),
      });
    }
    if (syncStateFile) {
      writeFileAtomic(syncStateFile, JSON.stringify(syncedDomains));
    }
    console.error(`[+] Imported ${imported}/${cookies.length} cookies`);
    return imported;
  } finally {
    await page.close();
  }
}

async function waitForBrowserEndpointGone(
  cdpUrl,
  timeoutMs = 5000,
  intervalMs = 200
) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (
      !(await canConnectToChromeBrowser(cdpUrl, {
        timeoutMs: Math.min(intervalMs, 1000),
      }))
    ) {
      return true;
    }
    await sleep(intervalMs);
  }
  return !(await canConnectToChromeBrowser(cdpUrl, {
    timeoutMs: Math.min(intervalMs, 1000),
  }));
}

async function closeBrowserInChromeSession(options = {}) {
  let {
    cdpUrl = null,
    pid = null,
    outputDir = null,
    userDataDir = null,
    puppeteer = resolvePuppeteerModule(),
    processIsLocal = getEnv("CHROME_CDP_URL", "")
      ? false
      : getEnvBool("CHROME_IS_LOCAL", true),
    forceKillTimeoutMs = getEnvInt("CHROME_CLOSE_TIMEOUT_MS", 5000),
  } = options;

  if (outputDir && (!cdpUrl || (processIsLocal && !pid))) {
    const persistedSession = await inspectChromeSessionArtifacts(outputDir, {
      validateLiveness: false,
      processIsLocal,
    });
    cdpUrl = cdpUrl || persistedSession.state.cdpUrl;
    if (processIsLocal) {
      pid = pid || persistedSession.state.pid;
    }
  }

  if (!cdpUrl && !(processIsLocal && pid)) {
    return false;
  }

  const cleanupDeadline = Date.now() + Math.max(1, forceKillTimeoutMs);
  const remainingCleanupMs = () =>
    Math.max(0, cleanupDeadline - Date.now());
  const cdpDeadline =
    Date.now() + Math.max(1, Math.floor(forceKillTimeoutMs / 2));
  const remainingCdpMs = () => Math.max(0, cdpDeadline - Date.now());
  let browserEndpoint = cdpUrl;
  let closeRequested = false;

  if (cdpUrl) {
    let browser = null;
    try {
      browser = await withTimeout(
        () =>
          connectToBrowserEndpoint(puppeteer, cdpUrl, {
            defaultViewport: null,
            protocolTimeout: Math.max(1, remainingCdpMs()),
          }),
        Math.max(1, remainingCdpMs()),
        `Timed out connecting to browser at ${cdpUrl}`,
        (lateBrowser) => lateBrowser.disconnect()
      );
      await withTimeout(
        async () => {
          browserEndpoint = browser.wsEndpoint();
          await sendBrowserCommand(browser, "Browser.close");
          closeRequested = true;
        },
        Math.max(1, remainingCdpMs()),
        `Timed out closing browser at ${cdpUrl}`
      );
    } catch (error) {
      console.error(`[!] Browser.close failed: ${error.message}`);
    } finally {
      if (browser) {
        try {
          await withTimeout(
            () => browser.disconnect(),
            Math.max(1, remainingCdpMs()),
            `Timed out disconnecting from browser at ${cdpUrl}`
          );
        } catch (disconnectError) {}
      }
    }
  }

  const debugPort = cdpUrl ? getChromeDebugPortFromCdpUrl(cdpUrl) : null;
  let closed = false;
  if (processIsLocal && pid) {
    // Browser.close acknowledges shutdown before profile writers finish. Sending
    // SIGTERM to the group immediately can kill the network service before it
    // flushes persistent cookies. Let native shutdown drain first, reserving
    // half of the existing cleanup budget for escalation if it gets stuck.
    if (closeRequested) {
      closed = await waitForChromeProcessTreeExit(
        pid, debugPort, Math.floor(remainingCleanupMs() / 2)
      );
    }
    if (!closed) closed = await killChrome(pid, outputDir, remainingCleanupMs());
  } else if (cdpUrl) {
    closed = await waitForBrowserEndpointGone(
      cdpUrl,
      remainingCleanupMs()
    );
    if (closed && debugPort) {
      const relatedPids = findChromeProcessesByPort(
        debugPort,
        remainingCleanupMs()
      );
      if (relatedPids.length > 0) {
        closed = await killChrome(
          relatedPids[0],
          outputDir,
          remainingCleanupMs()
        );
      }
    }
  }

  if (closed && browserEndpoint) {
    // Background rules indexing can outlive a load request or hook process.
    // Remove copies only after browser shutdown is confirmed; keepalive and
    // reused sessions still need them. This also bounds persistent-profile disk
    // usage across clean browser restarts.
    await fs.promises.rm(getBrowserExtensionsDir(browserEndpoint), {
      recursive: true,
      force: true,
    });
  }
  if (closed && processIsLocal && pid && userDataDir) {
    // Browser.close returns before profile writers exit. Only the confirmed
    // local shutdown owner may remove caches, under the same lock as launch.
    // Keep registrations/ScriptCache coherent, and retain cookies, localStorage,
    // IndexedDB and extension settings. CacheStorage also lives in named buckets.
    const releaseLock = await acquireSessionLock(path.join(userDataDir, ".chrome-launch.lock"));
    try {
      const singleton = path.join(userDataDir, "SingletonLock");
      const lock = await fs.promises.lstat(singleton).catch(error => {
        if (error.code === "ENOENT") return null;
        throw error;
      });
      if (lock && (!lock.isSymbolicLink() || !(await fs.promises.readlink(singleton)).endsWith(`-${pid}`))) {
        throw new Error("Chrome profile changed owners before cache cleanup");
      }
      const directories = async (root) => {
        try {
          // Do not follow imported profile links into another profile or archive.
          const stat = await fs.promises.lstat(root);
          if (!stat.isDirectory() || stat.isSymbolicLink()) return [];
          return (await fs.promises.readdir(root, { withFileTypes: true }))
            .filter(entry => entry.isDirectory()).map(entry => path.join(root, entry.name));
        } catch (error) {
          if (error.code === "ENOENT") return [];
          throw error;
        }
      };
      for (const profile of await directories(userDataDir)) {
        const worker = path.join(profile, "Service Worker");
        const parents = [worker, ...await directories(path.join(profile, "WebStorage"))];
        for (const parent of parents) {
          const stat = await fs.promises.lstat(parent).catch(error => {
            if (error.code === "ENOENT") return null;
            throw error;
          });
          if (stat?.isDirectory() && !stat.isSymbolicLink()) {
            await fs.promises.rm(path.join(parent, "CacheStorage"), { recursive: true, force: true });
          }
        }
      }
    } finally {
      releaseLock();
    }
  }
  if (outputDir && closed) {
    try {
      await cleanupStaleChromeSessionArtifacts(outputDir, {
        processIsLocal,
        probeTimeoutMs: Math.min(Math.max(forceKillTimeoutMs, 250), 1000),
      });
    } catch (error) {}
  }

  return closed;
}

function personaImportState(outputDir, cdpUrl, cookieFiles) {
  const filename = path.join(chromeRuntimeDir(outputDir), "persona_state.json");
  fs.mkdirSync(path.dirname(filename), { recursive: true });
  const hash = crypto.createHash("sha256").update(cdpUrl);
  for (const file of cookieFiles) {
    hash.update(file);
    if (fs.existsSync(file)) hash.update(fs.readFileSync(file));
  }
  const digest = hash.digest("hex");
  const imported = fs.existsSync(filename) && fs.readFileSync(filename, "utf8").trim() === digest;
  return { imported, save: () => writeFileAtomic(filename, digest) };
}

// Chrome has ONE device-emulation size and ONE focus-emulation flag per tab,
// not one per CDP session. When any session that set a viewport or focus
// override ends (explicit detach or its client disconnecting), Chrome resets
// that slot for the whole tab: the view returns to its unemulated window size
// and focus emulation can turn off, even though this persona session still
// holds its own override. Hidden tabs defer that resize, which used to mask it.
// The persona session therefore owns the tab's baseline for its lifetime:
// it keeps web tabs visible and focused (hidden tabs defer <video>/MediaSource
// loading, so recorders miss media) and re-applies the persona viewport
// whenever another client's override has ended. Hooks' own temporary sizes
// are left alone: only Chrome's unemulated fallback size triggers a restore.
// Extension and browser UI pages (e.g. recorder helper popups) stay
// unfocused background tools.
async function holdBaselineEmulation(session, metrics, unemulated, focus) {
  let restoring = false;
  let resizedAgain = false;
  const restore = async () => {
    // A reset during an in-flight check must be checked again afterwards.
    if (restoring) {
      resizedAgain = true;
      return;
    }
    restoring = true;
    do {
      resizedAgain = false;
      try {
        const { cssLayoutViewport: viewport } = await session.send(
          "Page.getLayoutMetrics",
        );
        if (
          viewport.clientWidth === unemulated.clientWidth &&
          viewport.clientHeight === unemulated.clientHeight &&
          (viewport.clientWidth !== metrics.width ||
            viewport.clientHeight !== metrics.height)
        ) {
          // This session still believes its override is active, so setting
          // the same metrics again would only resize the view and leave
          // Chrome's device emulation (e.g. deviceScaleFactor) disabled.
          await session.send("Emulation.clearDeviceMetricsOverride");
          await session.send("Emulation.setDeviceMetricsOverride", metrics);
        }
        // Chrome applies this flag to the tab on every call, even when this
        // session already enabled it, so it also repairs another client's reset.
        if (focus) {
          await session.send("Emulation.setFocusEmulationEnabled", {
            enabled: true,
          });
        }
      } catch (error) {
        if (!session.detached)
          console.error(`Baseline emulation restore failed: ${error.message}`);
      }
    } while (resizedAgain && !session.detached);
    restoring = false;
  };
  if (focus) {
    await session.send("Emulation.setFocusEmulationEnabled", { enabled: true });
  }
  // The reset resizes the main frame, which Page reports to every session.
  session.on("Page.frameResized", restore);
  await session.send("Page.enable");
}

async function startPersonaHydration(puppeteer, cdpUrl, config, { importStorage = true, outputDir, downloadsDir, userAgentCache, launchedNewBrowser } = {}) {
  // This connection belongs to the launch daemon. Keep emulation sessions alive:
  // disconnecting them clears CDP overrides, including for other CDP clients.
  const browser = await connectToBrowserEndpoint(puppeteer, cdpUrl, { defaultViewport: null });
  try {
  // Discovered browser targets can belong to short-lived CDP clients. Keep
  // hydration in a manual session attached to this connection's own target.
  const { targetInfo } = await sendBrowserCommand(browser, "Target.getTargetInfo");
  const browserTarget = browser.targets().find(target => getTargetIdFromTarget(target) === targetInfo.targetId);
  if (!browserTarget) throw new Error("Chrome connection's browser target is unavailable");
  const root = await browserTarget.createCDPSession();
  if (downloadsDir) {
    // This daemon owns the policy for the browser lifetime. In pinned Chrome,
    // disconnecting *any* client that set download behavior resets the global
    // policy, even if another connection still holds the same override.
    await root.send("Browser.setDownloadBehavior", {
      behavior: "allowAndName", downloadPath: downloadsDir,
    });
    console.error(`[+] Configured Chrome download directory via CDP: ${downloadsDir}`);
  }
  // The temporary launch connection can close before Chrome reports its GPU.
  // Use the daemon connection without delaying the first navigation.
  if (launchedNewBrowser) {
    sendBrowserCommand(browser, "SystemInfo.getInfo").then(({ gpu }) => {
      const { gpu_compositing, rasterization, webgl } = gpu.featureStatus;
      console.error(`[*] Chrome GPU: ${gpu.auxAttributes.glRenderer || "unavailable"}; compositing=${gpu_compositing} raster=${rasterization} webgl=${webgl}`);
    }).catch(error => console.error(`[*] Chrome GPU status unavailable: ${error.message}`));
  }
  const version = await root.send("Browser.getVersion");
  const nativeUserAgent = version.userAgent.replace("HeadlessChrome/", "Chrome/");
  if (userAgentCache) {
    // Write the measured launch identity, not the per-target persona override.
    try {
      writeFileAtomic(userAgentCache, JSON.stringify({ userAgent: nativeUserAgent }));
    } catch (error) {
      // HTTP hooks can use browser.json even if the shared cache is full.
      console.error(`Could not cache Chrome user agent: ${error.message}`);
    }
  }
  // Headless Chromium announces itself in its default UA (not in its hints).
  const userAgent = configuredChromeUserAgent(config.CHROME_USER_AGENT || config.USER_AGENT, version.product)
    || version.userAgent.replace("HeadlessChrome/", "Chrome/");
  const overrideIdentity = userAgent !== version.userAgent || config.BROWSER_LANGUAGE || config.BROWSER_PLATFORM;
  let userAgentMetadata = config.BROWSER_USER_AGENT_METADATA;
  if (overrideIdentity && !Object.keys(userAgentMetadata || {}).length) {
    // CDP clears *all* UA hints when only UA/language/platform are overridden.
    // Older personas have no exported hints: preserve Chrome's real metadata,
    // read from a local secure page (about:blank has no userAgentData), rather
    // than inventing OS/CPU values from the reduced UA string. No network I/O.
    const page = await browser.newPage();
    try {
      await page.goto("chrome://version");
      userAgentMetadata = await page.evaluate(() => navigator.userAgentData.getHighEntropyValues([
        "architecture", "bitness", "fullVersionList", "model", "platformVersion", "wow64", "formFactors",
      ]));
    } finally { await page.close(); }
  }
  let navigatorPlatform = config.BROWSER_PLATFORM || "";
  if (overrideIdentity) {
    // UA versions already follow the installed Chromium. Keep the corresponding
    // brand hints in step while retaining the persona's actual OS/CPU metadata
    // and Chromium's GREASE brand entries.
    const fullVersion = parseChromiumVersion(version.product).join(".");
    userAgentMetadata = { ...userAgentMetadata };
    for (const key of ["brands", "fullVersionList"]) {
      if (userAgentMetadata[key]) userAgentMetadata[key] = userAgentMetadata[key].map(entry =>
        /Chrom|Brave|Edge/i.test(entry.brand)
          ? { ...entry, version: key === "brands" ? fullVersion.split(".")[0] : fullVersion }
          : entry);
    }
    // Hints and navigator.platform must never contradict the UA they ship
    // with; bot checks compare them. When the UA names another OS than the
    // metadata (e.g. a persona UA without exported hints, replayed on this
    // host), follow the UA and leave its unknown OS version empty.
    const claimed = userAgentPlatform(userAgent);
    if (claimed && claimed.platform !== userAgentMetadata.platform) {
      userAgentMetadata.platform = claimed.platform;
      userAgentMetadata.platformVersion = "";
      userAgentMetadata.mobile = claimed.platform === "Android" && /Mobile/.test(userAgent);
    }
    if (claimed && !navigatorPlatform && userAgentPlatform(version.userAgent)?.platform !== claimed.platform) {
      navigatorPlatform = claimed.navigatorPlatform;
    }
  }
  const userAgentOverride = overrideIdentity ? {
    userAgent,
    userAgentMetadata,
    ...(config.BROWSER_LANGUAGE ? { acceptLanguage: config.BROWSER_LANGUAGE } : {}),
    ...(navigatorPlatform ? { platform: navigatorPlatform } : {}),
  } : null;
  const { readStorageState, restoreOriginStorage } = require("./persona_storage.js");
  const { origins } = importStorage ? readStorageState(config.AUTH_STORAGE_FILE) : { origins: [] };
  // Import persistent storage once, before publishing readiness. All clients
  // subsequently observe the same live databases, not a replay on navigation.
  await restoreOriginStorage(browser, origins);
  const pending = new Set();
  let startup = true;
  let failure = null;
  async function hydrate(session, { type: targetType, url: targetUrl }) {
    if (targetType === "page") {
      // The tab owns the viewport. Leave child renderers sized by the
      // embedding element. CDP's zero keeps the browser's launch scale,
      // including when attaching to an externally managed browser.
      const { width, height } = parseResolution(config.CHROME_RESOLUTION || config.RESOLUTION || "1440,2000");
      const metrics = {
        width, height, deviceScaleFactor: 0, mobile: false,
      };
      // Read the size Chrome will revert to before any client emulates a size.
      const unemulated = (await session.send("Page.getLayoutMetrics")).cssLayoutViewport;
      await session.send("Emulation.setDeviceMetricsOverride", metrics);
      const webContent = !/^(chrome|chrome-extension|chrome-untrusted|devtools):/.test(targetUrl);
      await holdBaselineEmulation(session, metrics, unemulated, webContent);
    }
    if (userAgentOverride) await session.send("Emulation.setUserAgentOverride", userAgentOverride);
    // Blink holds locale and timezone overrides per renderer process, owned by
    // the first DevTools session that set them. Targets sharing a process (all
    // pages of one extension, same-site popups) get "already in effect" for
    // the persona value an earlier hydration applied there; nothing else in
    // this browser sets these overrides.
    const setProcessOverride = async (method, params) => {
      try {
        await session.send(method, params);
      } catch (error) {
        if (!String(error?.message).includes("override is already in effect")) throw error;
      }
    };
    if (config.BROWSER_LANGUAGE) await setProcessOverride("Emulation.setLocaleOverride", { locale: config.BROWSER_LANGUAGE });
    if (config.BROWSER_TIMEZONE) await setProcessOverride("Emulation.setTimezoneOverride", { timezoneId: config.BROWSER_TIMEZONE });
    if (config.BROWSER_GEOLOCATION && Object.keys(config.BROWSER_GEOLOCATION).length) {
      await session.send("Emulation.setGeolocationOverride", { accuracy: 0, ...config.BROWSER_GEOLOCATION });
    }
    if (config.BROWSER_COLOR_SCHEME) await session.send("Emulation.setEmulatedMedia", {
      features: [{ name: "prefers-color-scheme", value: config.BROWSER_COLOR_SCHEME }],
    });
    // Admin edits change the saved artifact while this daemon keeps running.
    // Each new target must use its current session state, including removals;
    // existing tabs retain their own sessionStorage.
    const { origins, tabs } = readStorageState(config.AUTH_STORAGE_FILE);
    const sessionStates = [...origins.filter(entry => entry.sessionStorage).map(entry => ({
      origin: entry.origin, sessionStorage: entry.sessionStorage,
    })), ...tabs];
    const sessionOrigins = new Map();
    for (const state of sessionStates) {
      const origin = state.origin || new URL(state.url).origin;
      if (!sessionOrigins.has(origin)) sessionOrigins.set(origin, []);
      sessionOrigins.get(origin).push(state);
    }
    if (sessionStates.length) {
      await session.send("Page.enable");
      await session.send("Runtime.enable");
      await session.send("Runtime.addBinding", { name: "__archiveboxSessionRestored" });
      const scripts = new Map();
      session.on("Runtime.bindingCalled", async ({ name, payload }) => {
        if (name !== "__archiveboxSessionRestored") return;
        const identifier = scripts.get(payload);
        if (!identifier) return;
        scripts.delete(payload);
        try { await session.send("Page.removeScriptToEvaluateOnNewDocument", { identifier }); }
        catch (error) { if (!session.detached) console.error(error.message); }
      });
      for (const [origin, states] of sessionOrigins) {
        // sessionStorage follows a tab across same-origin paths. A unique saved
        // state can seed any initial URL on that origin; distinct saved tabs
        // require an exact URL match so their state is never mixed together.
        const unambiguous = new Set(states.map(state => JSON.stringify(
          [...state.sessionStorage].sort((a, b) => a.name.localeCompare(b.name)),
        ))).size === 1;
        const source = `(() => {
          if (location.origin !== ${JSON.stringify(origin)}) return;
          const states = ${JSON.stringify(states)};
          const state = states.find(s => s.url === location.href) || states.find(s => !s.url)
            || (${unambiguous} ? states[0] : null);
          if (!state) return;
          for (const item of state.sessionStorage) {
            if (sessionStorage.getItem(item.name) === null) sessionStorage.setItem(item.name, item.value);
          }
          __archiveboxSessionRestored(${JSON.stringify(origin)});
        })()`;
        const { identifier } = await session.send("Page.addScriptToEvaluateOnNewDocument", { source });
        scripts.set(origin, identifier);
        try {
          // Seed the document that existed before the script was registered.
          await session.send("Runtime.evaluate", { expression: source });
        } catch (error) {
          // CDP reports this when that document is replaced or the target is
          // closed mid-evaluate. A replacement document committed after the
          // registration above and runs the script itself, so the tab is fully
          // hydrated; treating it as failure closed live snapshot tabs.
          if (!String(error?.message).includes("Inspected target navigated or closed")) throw error;
        }
      }
    }
  }
  root.on("Target.attachedToTarget", ({ sessionId, targetInfo }) => {
    const session = root.connection().session(sessionId);
    const work = (async () => {
      try {
        await hydrate(session, targetInfo);
        if (!session.detached) await session.send("Runtime.runIfWaitingForDebugger");
      } catch (error) {
        // A target that closed mid-hydration never ran without its persona:
        // there is nothing left to close and nothing failed.
        if (session.detached) return;
        failure = error;
        // Never allow a newly opened target to run with only half its persona.
        await root.send("Target.closeTarget", { targetId: targetInfo.targetId });
        if (!startup) console.error(`Persona hydration failed: ${error.message}`);
      }
    })();
    pending.add(work);
    work.finally(() => pending.delete(work)).catch(error => console.error(error.message));
  });
    if (config.BROWSER_PERMISSIONS?.length) await root.send("Browser.grantPermissions", { permissions: config.BROWSER_PERMISSIONS });
    await root.send("Target.setAutoAttach", {
      autoAttach: true, waitForDebuggerOnStart: true, flatten: true,
      filter: [{ type: "page" }, { type: "iframe" }],
    });
    await Promise.all(pending);
    if (failure) throw failure;
    startup = false;
    if (outputDir && (config.ABX_RUNTIME === "archivebox" || config.OPENCODE_ENABLED)) {
      // Optional observation must never turn a working capture into a failure.
      void Promise.resolve().then(() => require("./browser_observer.js").observeBrowser(browser, outputDir, config.TMP_DIR))
        .catch(error => console.error(`Browser observer unavailable: ${error.message}`));
    }
    return { stop: () => browser.disconnect(), userAgentOverride };
  } catch (error) {
    await browser.disconnect();
    throw error;
  }
}

function readInstalledProfileExtensionIds(userDataDir, chromeArgs = []) {
  if (!userDataDir) return null;
  if (chromeArgs.some(arg => typeof arg !== "string" || arg !== arg.trim() || arg === "--")) return null;
  let profileDirectory = "Default";
  try {
    const localState = JSON.parse(fs.readFileSync(path.join(userDataDir, "Local State"), "utf8"));
    profileDirectory = localState?.profile?.last_used || profileDirectory;
  } catch (error) {
    if (error.code !== "ENOENT") return null;
  }
  for (const arg of chromeArgs) {
    // Do not classify a different or off-the-record profile's registrations.
    if (arg.startsWith("--profile-directory=")) profileDirectory = arg.slice("--profile-directory=".length);
    else if (/^[/-]+(?:profile-directory|user-data-dir|guest|incognito)(?:=|$)/i.test(arg)) return null;
  }
  if (typeof profileDirectory !== "string" || !profileDirectory || profileDirectory.startsWith("--") ||
      profileDirectory === "." || profileDirectory === ".." || /[/\\]/.test(profileDirectory)) return null;
  let found = false;
  const ids = new Set();
  for (const filename of ["Preferences", "Secure Preferences"]) {
    try {
      const preferences = JSON.parse(fs.readFileSync(path.join(userDataDir, profileDirectory, filename), "utf8"));
      const settings = preferences?.extensions?.settings;
      if (settings && typeof settings === "object" && !Array.isArray(settings)) {
        found = true;
        for (const [id, extension] of Object.entries(settings)) {
          if (typeof extension?.path === "string") ids.add(id);
        }
      }
    } catch (error) {
      if (error.code !== "ENOENT") return null;
    }
  }
  try {
    // Managed on-demand extensions keep their identities outside disposable
    // install paths. Chrome may retire those paths before the next hook loads.
    const keysDir = path.join(userDataDir, "archivebox-extension-keys");
    for (const filename of fs.readdirSync(keysDir)) {
      if (!filename.endsWith(".pub")) continue;
      const key = Buffer.from(fs.readFileSync(path.join(keysDir, filename), "utf8").trim(), "base64");
      crypto.createPublicKey({key, type: "spki", format: "der"});
      ids.add(extensionIdFromKey(key));
    }
  } catch (error) {
    if (error.code !== "ENOENT") return null;
  }
  return found ? ids : null;
}

async function removeOrphanExtensionServiceWorkers(browser, installedIds, timeoutMs) {
  // Preferences preserve disabled extensions too. Missing or malformed inventory
  // cannot establish that an extension was uninstalled.
  if (!installedIds) return 0;
  const protectedIds = new Set(installedIds);
  try {
    // Includes disabled unpacked extensions and newly loaded identities that
    // Chrome has not persisted to preferences yet.
    for (const id of (await browser.extensions()).keys()) protectedIds.add(id);
  } catch (error) {
    console.error(`[*] Skipping orphan service worker cleanup: extension inventory unavailable (${error.message})`);
    return 0;
  }
  const page = (await browser.pages())[0];
  if (!page) return 0;
  const session = await page.createCDPSession();
  const initial = new Promise(resolve => session.once("ServiceWorker.workerRegistrationUpdated", resolve));
  try {
    await session.send("ServiceWorker.enable");
    const { registrations } = await withTimeout(() => initial, timeoutMs, "Timed out reading service worker registrations");
    const origins = new Set();
    for (const registration of registrations) {
      const id = getExtensionIdFromUrl(registration.scopeURL);
      if (id && !registration.isDeleted && !protectedIds.has(id)) {
        origins.add(`chrome-extension://${id}`);
      }
    }
    for (const origin of origins) {
      // Chrome removes registrations and their script resources together. Never
      // delete ScriptCache files behind its database or clear website storage.
      await session.send("Storage.clearDataForOrigin", {origin, storageTypes: "service_workers"});
    }
    return origins.size;
  } finally {
    await session.detach();
  }
}

async function ensureChromeSession(options = {}) {
  const chromeLaunchOptions = resolveChromeLaunchOptions(options);
  const {
    outputDir = ".",
    puppeteer = resolvePuppeteerModule(),
    CHROME_CDP_URL = getEnv("CHROME_CDP_URL", ""),
    CHROME_IS_LOCAL = CHROME_CDP_URL
      ? false
      : getEnvBool("CHROME_IS_LOCAL", true),
    downloadsDir = chromeLaunchOptions.CHROME_DOWNLOADS_DIR,
    cookiesFile = getEnv("COOKIES_FILE"),
    extensionsDir = chromeLaunchOptions.CHROMEWEBSTORE_EXTENSIONS_DIR,
    timeoutMs = getEnvInt("CHROME_TIMEOUT", 60) * 1000,
    reuseExisting = !CHROME_CDP_URL,
    binary = null,
    onSpawn = null,
    onCdpReady = null,
    personaConfig = null,
    hydrateReusedSession = true,
  } = options;
  const cdpUrl = CHROME_CDP_URL;
  const processIsLocal = CHROME_CDP_URL ? false : CHROME_IS_LOCAL;
  const userDataDir = chromeLaunchOptions.CHROME_USER_DATA_DIR;
  // A restart may remove stale unpacked paths from preferences before their
  // replacements load. Preserve those installed identities across startup.
  const profileExtensionIds = processIsLocal
    ? readInstalledProfileExtensionIds(userDataDir, [
      ...(Array.isArray(chromeLaunchOptions.CHROME_ARGS) ? chromeLaunchOptions.CHROME_ARGS : getEnvArray("CHROME_ARGS", [])),
      ...(Array.isArray(chromeLaunchOptions.CHROME_ARGS_EXTRA) ? chromeLaunchOptions.CHROME_ARGS_EXTRA : getEnvArray("CHROME_ARGS_EXTRA", [])),
    ])
    : null;

  if (!fs.existsSync(outputDir)) {
    fs.mkdirSync(outputDir, { recursive: true });
  }

  const { installedExtensions } = loadInstalledExtensionsFromCache(
    extensionsDir
  );
  const eagerExtensions = installedExtensions.filter(
    (extension) => !extension.load_on_demand
  );

  const existingSession = await inspectChromeSessionArtifacts(outputDir, {
    processIsLocal,
  });
  const reusingExplicitCdpUrl =
    Boolean(cdpUrl) &&
    existingSession.hasArtifacts &&
    !existingSession.stale &&
    existingSession.state?.cdpUrl === cdpUrl;

  const reusingSession = reusingExplicitCdpUrl || Boolean(
    reuseExisting && existingSession.hasArtifacts && !existingSession.stale && existingSession.state?.cdpUrl
  );

  if (
    !reusingSession &&
    existingSession.hasArtifacts &&
    // An endpoint alone can belong to the user's browser. A failed
    // connection leaves a marker for the next attempt, not ownership.
    existingSession.state?.pid &&
    existingSession.state?.cdpUrl
  ) {
    try {
      await closeBrowserInChromeSession({
        cdpUrl: existingSession.state.cdpUrl,
        pid: existingSession.state.pid,
        outputDir,
        puppeteer,
        processIsLocal: Boolean(existingSession.state.pid),
      });
    } catch (error) {}
  }

  if (!reusingSession) {
    const staleSession = await cleanupStaleChromeSessionArtifacts(outputDir, {
      processIsLocal: existingSession.state?.pid ? true : processIsLocal,
    });
    if (staleSession.cleanedFiles.length === 0) {
      for (const filePath of getChromeSessionArtifactPaths(outputDir)) {
        if (!fs.existsSync(filePath)) continue;
        try {
          fs.unlinkSync(filePath);
        } catch (error) {}
      }
    }
  }

  let resolvedBinary = binary;
  let resolvedPid =
    reusingSession && processIsLocal
      ? existingSession.state?.pid || null
      : null;
  let resolvedCdpUrl = reusingSession
    ? existingSession.state?.cdpUrl
    : cdpUrl;
  let resolvedUserDataDir = userDataDir;
  let launchedNewBrowser = false;
  let randomSeed = reusingSession ? existingSession.state?.browser?.random_seed ?? null : null;

  if (!resolvedCdpUrl) {
    if (!processIsLocal) {
      throw startupValidationError("missing_cdp_url");
    }

    if (!resolvedBinary) {
      throw new Error("CHROME_BINARY was not resolved by abxpkg");
    }
    if (eagerExtensions.length > 0) {
      console.error(
        `[*] Loading ${eagerExtensions.length} extension(s) after Chrome launch with CDP Extensions.loadUnpacked`
      );
    }

    const result = await launchChromium({
      binary: resolvedBinary,
      outputDir,
      ...chromeLaunchOptions,
      BROWSER_DEVICE_SCALE_FACTOR: personaConfig?.BROWSER_DEVICE_SCALE_FACTOR,
      // Hydration applies UA + metadata together before capture tabs run. The
      // command-line UA flag discards high-entropy hints before we can read them.
      CHROME_USER_AGENT: personaConfig ? "" : chromeLaunchOptions.CHROME_USER_AGENT,
      CHROME_USER_DATA_DIR: userDataDir,
      enableExtensionDebugging: installedExtensions.length > 0,
      extensionPaths: getExtensionPaths(eagerExtensions),
      timeoutMs,
      onSpawn,
    });
    if (!result.success) {
      // An explicit sandbox requirement must survive a failed launch.
      if (result.sandboxUnavailable) throw startupValidationError("sandbox_unavailable");
      throw new Error(result.error || "Failed to launch Chromium");
    }

    randomSeed = result.randomSeed;
    resolvedPid = result.pid;
    resolvedCdpUrl = result.cdpUrl;
    resolvedUserDataDir = result.userDataDir || resolvedUserDataDir;
    launchedNewBrowser = true;
  }

  try {
    if (resolvedPid) {
      fs.mkdirSync(chromeRuntimeDir(outputDir), { recursive: true });
      fs.writeFileSync(getChromeSessionPaths(outputDir).chromePidFile, String(resolvedPid));
    } else {
      try {
        fs.unlinkSync(getChromeSessionPaths(outputDir).chromePidFile);
      } catch (error) {}
    }
    fs.writeFileSync(path.join(outputDir, "cdp_url.txt"), resolvedCdpUrl);
    if (typeof onCdpReady === "function") {
      await onCdpReady({
        cdpUrl: resolvedCdpUrl,
        pid: resolvedPid,
        port: getChromeDebugPortFromCdpUrl(resolvedCdpUrl),
      });
    }

  // Open a single browser connection for all post-launch CDP work: extension
  // load, cookie import, download dir config, page-ready probe, and tab
  // cleanup. Each connectToBrowserEndpoint call costs ~150-200ms (it
  // enumerates all targets), so reusing one browser saves multiple seconds
  // across the full setup path.
  const cookieFiles = [...new Set([cookiesFile, personaConfig?.AUTH_STORAGE_FILE].filter(Boolean))];
  const importState = personaImportState(outputDir, resolvedCdpUrl, cookieFiles);
  const needsPostLaunchBrowser =
    downloadsDir ||
    cookieFiles.length > 0 ||
    installedExtensions.length > 0 ||
    launchedNewBrowser;
  if (needsPostLaunchBrowser) {
    let browser = null;
    try {
      if (downloadsDir) {
        await fs.promises.mkdir(downloadsDir, { recursive: true });
      }
      // The page-ready deadline starts after attaching. A silent WebSocket
      // peer must not keep startup waiting indefinitely before that point.
      browser = await withTimeout(
        () => connectToBrowserEndpoint(puppeteer, resolvedCdpUrl, {
          defaultViewport: null,
          protocolTimeout: timeoutMs,
        }),
        timeoutMs,
        startupValidationError("cdp_connect_timeout"),
        (lateBrowser) => lateBrowser.disconnect(),
      );

      if (!reusingSession) await waitForBrowserPageReady({
        browser,
        timeoutMs: getEnvInt("CHROME_PAGE_READY_TIMEOUT_MS", 10000),
        requireAboutBlank: true,
        createPageIfMissing: true,
      });

      if (eagerExtensions.length > 0) {
        // Keep this existing browser connection after Extensions.loadUnpacked.
        // A fresh Puppeteer connect enumerates extension targets and can lose a
        // race against short-lived MV3/archiveweb.page targets that close after
        // Chrome reports them but before Target.attachToTarget runs.
        await loadUnpackedExtensionsIntoBrowser(
          browser,
          eagerExtensions,
          timeoutMs
        );
      }

      if (launchedNewBrowser && profileExtensionIds) {
        const removed = await removeOrphanExtensionServiceWorkers(browser, profileExtensionIds, timeoutMs);
        if (removed) console.error(`[*] Removed ${removed} uninstalled extension service worker origins`);
      }

      if (cookieFiles.length > 0 && !importState.imported) {
        await importCookiesFromFile(browser, cookieFiles, resolvedUserDataDir);
      }

      if (launchedNewBrowser) {
        await closeExistingTabs(browser);
      }
    } finally {
      if (browser) {
        try {
          await browser.disconnect();
        } catch (error) {}
      }
    }
  } else if (!reusingSession) {
    await waitForBrowserPageReady({
      puppeteer,
      cdpUrl: resolvedCdpUrl,
      timeoutMs: getEnvInt("CHROME_PAGE_READY_TIMEOUT_MS", 10000),
      requireAboutBlank: true,
      createPageIfMissing: true,
    });
  }

  // Launch daemons supply personaConfig and own this persistent connection.
  // Cookie-only callers borrow an existing session: attaching another owner
  // leaks a connection and its later disconnect resets the daemon's download
  // policy. A derived downloadsDir alone must not transfer lifecycle ownership.
  // Remote and reused sessions can't establish which binary/args launched them.
  const userAgentCache = launchedNewBrowser && personaConfig && getChromeUserAgentCachePath({
    ...chromeLaunchOptions, CHROME_BINARY: resolvedBinary,
  }, personaConfig.TMP_DIR, true);
  const personaHydration = personaConfig && (!reusingSession || hydrateReusedSession)
    ? await startPersonaHydration(puppeteer, resolvedCdpUrl, personaConfig, { importStorage: !importState.imported, outputDir, downloadsDir, userAgentCache, launchedNewBrowser })
    : null;
  importState.save();
  // Cookie-only refreshes borrow the existing daemon's identity. An actual
  // hydration may explicitly clear its override, which must stay cleared.
  const userAgentOverride = personaHydration
    ? personaHydration.userAgentOverride
    : reusingSession && existingSession.state.browser?.userAgentOverride;
  writeBrowserMetadata(outputDir, installedExtensions, userAgentOverride, randomSeed, resolvedPid);

    return {
      stopPersonaHydration: personaHydration?.stop || null,
      cdpUrl: resolvedCdpUrl,
      pid: resolvedPid,
      port: getChromeDebugPortFromCdpUrl(resolvedCdpUrl),
      installedExtensions,
      processIsLocal,
      reusedExisting: reusingSession,
      binary: resolvedBinary,
      userDataDir: resolvedUserDataDir,
    };
  } catch (error) {
    if (launchedNewBrowser) {
      await cleanupLaunchArtifacts(outputDir, resolvedPid);
    }
    throw error;
  }
}

/**
 * Wait for the snapshot navigation hook to publish a successful navigation result.
 *
 * This does not perform navigation by itself. It only watches the
 * `navigation.json` emitted by `chrome_navigate` (or a terminal tab failure) and optionally waits
 * a bit longer for late network work that should remain within the same
 * snapshot lifecycle.
 *
 * @param {string} chromeSessionDir - Path to chrome session directory
 * @param {number} [timeoutMs=120000] - Timeout in milliseconds
 * @param {number} [postLoadDelayMs=0] - Additional delay after successful navigation
 * @returns {Promise<Object>} - Parsed navigation state
 * @throws {Error} - If timeout waiting for navigation or no document was loaded
 */
async function waitForNavigationComplete(
  chromeSessionDir,
  timeoutMs = 120000,
  postLoadDelayMs = 0
) {
  const { navigationFile } = getChromeSessionPaths(chromeSessionDir);
  const pollInterval = 100;
  const deadline = performance.now() + timeoutMs;
  let lastParseError = null;

  // The final polling interval must not extend the caller's navigation budget.
  const poll = () => {
    const remaining = deadline - performance.now();
    if (remaining > 0) {
      return new Promise((resolve) => setTimeout(resolve, Math.min(pollInterval, remaining)));
    }
  };

  // An existing marker is usable even when there is no time left to wait.
  do {
    if (!fs.existsSync(navigationFile)) {
      await poll();
      continue;
    }

    try {
      const rawNavigationState = fs.readFileSync(navigationFile, "utf8");
      if (!rawNavigationState.trim()) {
        throw new SyntaxError("navigation.json is empty");
      }
      const navigationState = JSON.parse(rawNavigationState);
      // HTTP error documents still contain real titles, headers and bodies to
      // preserve. Navigation reports the HTTP failure; dependent extractors
      // may use a fully settled document, never a timeout's leftover page.
      if (navigationState?.error && !(navigationState.finalUrl && navigationState.status >= 400)) {
        throw new Error(navigationState.error);
      }
      // A complete navigation publishes both the requested and settled URLs.
      // Syntactically valid but incomplete JSON cannot establish readiness.
      if (typeof navigationState?.url !== "string" || !navigationState.url.trim() ||
          typeof navigationState.finalUrl !== "string" || !navigationState.finalUrl.trim()) {
        throw new Error("Invalid navigation.json: missing requested or final URL");
      }

      if (postLoadDelayMs > 0) {
        // Navigation publishes one completion time for every hook on this tab.
        // Count time spent in earlier hooks toward the same settling period.
        // Older markers without a usable timestamp still get the full delay.
        const loaded = typeof navigationState?.timestamp === "string" ? Date.parse(navigationState.timestamp) : NaN;
        const elapsed = Number.isFinite(loaded) ? Math.max(0, Date.now() - loaded) : 0;
        if (elapsed < postLoadDelayMs) {
          await new Promise((resolve) => setTimeout(resolve, postLoadDelayMs - elapsed));
        }
      }

      return navigationState;
    } catch (error) {
      if (error instanceof SyntaxError) {
        lastParseError = error;
        await poll();
        continue;
      }
      throw error;
    }
  } while (performance.now() < deadline);

  if (lastParseError) {
    throw new Error(
      `Timeout waiting for navigation (invalid navigation.json: ${lastParseError.message})`
    );
  }
  throw new Error(
    "Timeout waiting for navigation (chrome_navigate did not complete)"
  );
}

/**
 * Read the requested and post-redirect URLs that `chrome_navigate` recorded.
 *
 * Site-specific hooks use this to rule themselves out before connecting to
 * Chrome. A puppeteer CDP connect plus target discovery costs seconds on a
 * loaded host, and 20+ such hooks run on every snapshot, so connecting only to
 * read `page.url()` for an unrelated site dominated snapshot time.
 *
 * @param {string} chromeSessionDir - Path to the snapshot chrome session directory
 * @returns {string[]|null} - `[url, finalUrl]`, or null when navigation.json is
 *   missing, malformed, or lacks an observed page URL; callers must then
 *   inspect the live page as before.
 */
function readNavigatedUrls(chromeSessionDir) {
  try {
    const { navigationFile } = getChromeSessionPaths(chromeSessionDir);
    const navigation = JSON.parse(fs.readFileSync(navigationFile, "utf8"));
    // Failed navigation can still leave a known page (including about:blank).
    // This is the same cached page.url() provider hooks otherwise connect to read.
    const urls = [navigation?.url, navigation?.finalUrl || navigation?.pageUrl];
    if (!urls.every((value) => URL.canParse(value)))
      return null;
    return urls;
  } catch {
    return null;
  }
}

/**
 * Read all browser cookies from a running Chrome CDP debug port.
 * Uses existing CDP bootstrap helpers and puppeteer connection logic.
 *
 * @param {number} port - Chrome remote debugging port
 * @param {Object} [options={}] - Optional settings
 * @param {number} [options.timeoutMs=10000] - Timeout waiting for debug port
 * @returns {Promise<Array<Object>>} - Array of cookie objects
 */
async function getCookiesViaCdp(port, options = {}) {
  const timeoutMs =
    options.timeoutMs || getEnvInt("CDP_COOKIE_TIMEOUT_MS", 10000);
  const versionInfo = await waitForDebugPort(port, timeoutMs);
  const browserWSEndpoint = versionInfo?.webSocketDebuggerUrl;
  if (!browserWSEndpoint) {
    throw new Error(`No webSocketDebuggerUrl from Chrome debug port ${port}`);
  }
  const puppeteerModule = resolvePuppeteerModule();

  return withConnectedBrowser(
    {
      puppeteer: puppeteerModule,
      browserWSEndpoint,
    },
    async (browser) => {
      const result = await sendBrowserCommand(browser, "Storage.getCookies");
      return result?.cookies || [];
    }
  );
}

async function waitForVisibleImages(page, timeoutMs, chromeSessionDir) {
  // A navigation marker (even `load`) does not include lazy images in nested
  // frames. Wait for the pixels we are actually about to capture, not all
  // network traffic: hidden alternatives, tracking images and offscreen lazy
  // content must not prevent a screenshot. A completed broken image is also a
  // settled browser state, whose normal error/fallback should remain visible.
  const deadline = Date.now() + timeoutMs;
  const remaining = () => {
    const ms = deadline - Date.now();
    if (ms <= 0) throw new Error("Timed out waiting for visible screenshot images");
    return ms;
  };
  const targetId = getTargetIdFromPage(page);
  const frameStoppedLoading = (frameId) => {
    if (!chromeSessionDir || !frameId) return false;
    try {
      const state = JSON.parse(fs.readFileSync(path.join(chromeSessionDir, "frame_loads.json"), "utf8"));
      return state.targetId === targetId && state.frames[frameId] === "stopped";
    } catch (error) {
      if (error.code === "ENOENT") return false;
      throw error;
    }
  };
  const visit = async (frame, waitForDocument, frameId) => {
    // Page scripts can replace DOM methods on individual frames. Read the
    // browser's layout in Puppeteer's isolated world, including child handles.
    const realm = frame.isolatedRealm();
    // Log before the wait: the runner's hook deadline can expire before this
    // helper's timeout, otherwise leaving no evidence of the blocking frame.
    const state = await realm.evaluate(() => {
      const visible = [...document.images].filter((img) => {
        const rect = img.getBoundingClientRect();
        return rect.bottom >= 0 && rect.right >= 0
          && rect.top < innerHeight && rect.left < innerWidth
          && img.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
      });
      return {
        url: /^https?:$/.test(location.protocol)
          ? `${location.origin}${location.pathname}` : location.protocol,
        readyState: document.readyState,
        visibleImages: visible.length,
        incompleteImages: visible.filter((img) => !img.complete).length,
      };
    }).catch(() => ({readyState: "unavailable during frame navigation"}));
    const kind = frame === page.mainFrame() ? "main" : "child";
    console.error(`[screenshot] ${kind} frame readiness ${JSON.stringify(state)}`);
    // Poll the lifecycle evidence as well as the document: a pending request
    // may finish with no document after this visit begins. Never infer that
    // outcome from the parent's readyState or from missing resource timings.
    while (waitForDocument && await realm.evaluate(() => location.href === "about:blank")) {
      if (frameStoppedLoading(frameId)) break;
      await new Promise(resolve => setTimeout(resolve, Math.min(50, remaining())));
    }
    const images = await realm.waitForFunction(async () => {
      if (document.readyState === "loading") return false;
      const images = [...document.images].filter((img) => {
        const rect = img.getBoundingClientRect();
        // An image without explicit dimensions has a zero-size box until its
        // intrinsic size arrives. Excluding that box would declare it ready
        // precisely while it is still loading.
        return rect.bottom >= 0 && rect.right >= 0
          && rect.top < innerHeight && rect.left < innerWidth
          && img.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
      });
      if (images.some((img) => !img.complete)) return false;
      // Virtualized galleries remove images and clear src on scroll. Start
      // decoding in the same browser task that selected these visible images,
      // before a CDP round trip can leave us holding detached elements.
      const ready = images.filter((img) => img.naturalWidth > 0);
      const sources = ready.map((img) => img.currentSrc);
      const decoded = await Promise.allSettled(ready.map((img) => img.decode()));
      let changed = false;
      for (const [i, outcome] of decoded.entries()) {
        const replaced = !ready[i].isConnected || ready[i].currentSrc !== sources[i];
        if (outcome.status === "rejected" && !(replaced && outcome.reason.name === "EncodingError")) {
          return { error: outcome.reason };
        }
        changed ||= replaced;
      }
      // The replacement may still be loading. Let the same readiness wait
      // observe the current viewport, under its original deadline.
      return !changed;
    }, {timeout: remaining()});
    try {
      await images.evaluate((result) => {
        if (result.error) throw result.error;
      });
    } finally {
      await images.dispose();
    }
    console.error(`[screenshot] ${kind} frame images ready ${JSON.stringify(state.url || "")}`);

    // Inspect each child only after its parent document exists. This includes
    // cross-origin frames via CDP without changing sandbox or loading policy.
    const doc = await realm.evaluateHandle(() => document);
    const elements = await doc.$$("iframe, frame").finally(() => doc.dispose());
    await Promise.all(elements.map(async (element) => {
      try {
        const state = await element.evaluate((el) => {
          const rect = el.getBoundingClientRect();
          // A completed 204/205 iframe navigation deliberately keeps its old
          // document (often about:blank). It will never become a nonblank page.
          const response = performance.getEntriesByName(el.src).at(-1);
          const noContent = response?.initiatorType === "iframe"
            && response.responseEnd > 0 && [204, 205].includes(response.responseStatus);
          return {
            visible: rect.width > 0 && rect.height > 0 && rect.bottom > 0
              && rect.right > 0 && rect.top < innerHeight && rect.left < innerWidth
              && el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}),
            waitForDocument: !el.hasAttribute("srcdoc") && Boolean(el.getAttribute("src"))
              && el.src !== "about:blank" && !noContent,
          };
        });
        if (!state.visible) return;
        const child = await element.contentFrame();
        if (child) {
          const {node} = await element.client.send("DOM.describeNode", {
            backendNodeId: await element.backendNodeId(),
          });
          await visit(child, state.waitForDocument, node.frameId);
        }
      } finally {
        await element.dispose();
      }
    }));
  };
  await visit(page.mainFrame(), false);
}

// Export all functions
module.exports = {
  chromeRuntimeDir,
  cleanupChromeRuntime,
  getChromeSessionPaths,
  captureOriginalResponseBodies,
  captureBrowserDownloads,
  withTimeout,
  // Environment helpers
  getEnv,
  getEnvBool,
  getEnvInt,
  getEnvArray,
  parseResolution,
  cleanupChromeProfileLockFiles,
  // PID file management
  writePidWithMtime,
  writeCmdScript,
  acquireSessionLock,
  // Port management
  findFreePort,
  waitForDebugPort,
  // Zombie cleanup
  killZombieChrome,
  // Chrome launching
  resolveChromeLaunchOptions,
  getChromeSessionOptionsFromConfig,
  getNodeModulesDir,
  launchChromium,
  killChrome,
  // Chromium binary finding
  findChromium,
  parseChromiumVersion,
  isSupportedChromiumVersionOutput,
  isSupportedChromiumBinary,
  parseChromiumUserAgentVersion,
  replaceChromeUserAgentVersion,
  // Extension utilities
  loadExtensionManifest,
  isTargetExtension,
  loadExtensionFromTarget,
  loadUnpackedExtensionsIntoBrowser,
  readInstalledProfileExtensionIds,
  removeOrphanExtensionServiceWorkers,
  waitForExtensionTargetHandle,
  openExtensionPage,
  openHiddenPage,
  closeExtensionPage,
  // New puppeteer best-practices helpers
  resolvePuppeteerModule,
  connectToBrowserEndpoint,
  connectToSnapshotDriver,
  withConnectedBrowser,
  getBrowserConnection,
  sendBrowserCommand,
  closeExistingTabs,
  getExtensionPaths,
  waitForExtensionTarget,
  getExtensionTargets,
  findExtensionMetadataByName,
  readBrowserMetadata,
  writeBrowserMetadata,
  writeCookiesFile,
  loadInstalledExtensionsFromCache,
  importCookiesFromFile,
  ensureChromeSession,
  // Chrome/browser path utilities
  getExtensionsDir,
  // Snapshot hook utilities (for CDP-based plugins)
  parseArgs,
  inspectChromeSessionArtifacts,
  cleanupStaleChromeSessionArtifacts,
  waitForChromeSessionState,
  getChromeLaunchPrerequisites,
  getBrowserCdpUrl,
  openTabInChromeSession,
  openExportPage,
  closeExportPage,
  sweepExportPages,
  startBrowserExportSweep,
  closeTabInChromeSession,
  closeBrowserInChromeSession,
  getTargetIdFromTarget,
  getTargetIdFromPage,
  connectToPage,
  downloadBrowserResource,
  copyBrowserDownload,
  moveBrowserDownload,
  waitForNavigationComplete,
  readNavigatedUrls,
  waitForVisibleImages,
  waitForBrowserDownload,
  getCookiesViaCdp,
};

// CLI usage
if (require.main === module) {
  const args = process.argv.slice(2);

  if (args.length === 0) {
    console.log("Usage: chrome_utils.js <command> [args...]");
    console.log("");
    console.log("Commands:");
    console.log("  findChromium              Print configured Chromium binary");
    console.log(
      `  isSupportedChromiumBinary <path>  Check Chromium >=${minimumChromiumVersion[0]} support`
    );
    console.log("  launchChromium            Launch Chrome with CDP debugging");
    console.log("  getCookiesViaCdp <port>  Read browser cookies via CDP port");
    console.log(
      "  getBrowserCdpUrl      Resolve browser-level CDP endpoint from session dir"
    );
    console.log("  killChrome <pid>          Kill Chrome process by PID");
    console.log("  killZombieChrome          Clean up zombie Chrome processes");
    console.log("  recover <pid>...          Stop verified abandoned browsers");
    console.log("");
    console.log("  getExtensionsDir          Get Chrome extensions directory");
    console.log("");
    console.log("  loadExtensionManifest     Load extension manifest.json");
    console.log(
      "  readBrowserMetadata       Read published browser setup metadata"
    );
    console.log("");
    console.log("Environment variables:");
    console.log("  SNAP_DIR                  Base snapshot directory");
    console.log("  CRAWL_DIR                 Base crawl directory");
    console.log("  PERSONAS_DIR              Personas directory");
    console.log(
      "  ABXPKG_LIB_DIR                   Library directory (computed if not set)"
    );
    console.log("  MACHINE_TYPE              Machine type override");
    console.log("  NODE_MODULES_DIR          Node modules directory");
    console.log("  CHROME_BINARY             Chrome binary path");
    process.exit(1);
  }

  const [command, ...commandArgs] = args;

  (async () => {
    try {
      switch (command) {
        case "findChromium": {
          const binary = findChromium();
          if (binary) {
            console.log(binary);
          } else {
            console.error("CHROME_BINARY was not resolved by abxpkg");
            process.exit(1);
          }
          break;
        }

        case "isSupportedChromiumBinary": {
          const [binaryPath] = commandArgs;
          console.log(
            Boolean(binaryPath && isSupportedChromiumBinary(binaryPath))
          );
          break;
        }

        case "launchChromium": {
          const [outputDir] = commandArgs;
          const result = await launchChromium({
            binary: findChromium(),
            outputDir: outputDir || "chrome",
          });
          if (result.success) {
            console.log(
              JSON.stringify({
                cdpUrl: result.cdpUrl,
                pid: result.pid,
                port: result.port,
              })
            );
          } else {
            console.error(result.error);
            process.exit(1);
          }
          break;
        }

        case "getCookiesViaCdp": {
          const [portStr] = commandArgs;
          const port = parseInt(portStr, 10);
          if (isNaN(port) || port <= 0) {
            console.error("Invalid port");
            process.exit(1);
          }
          const cookies = await getCookiesViaCdp(port);
          console.log(JSON.stringify(cookies));
          break;
        }

        case "getBrowserCdpUrl": {
          const [
            chromeSessionDir = "../chrome",
            timeoutMsStr = "60000",
            requireTargetIdStr = "true",
          ] = commandArgs;
          const timeoutMs = parseInt(timeoutMsStr, 10);
          if (isNaN(timeoutMs) || timeoutMs <= 0) {
            console.error("Invalid timeoutMs");
            process.exit(1);
          }
          const requireTargetId = !["0", "false", "no"].includes(
            String(requireTargetIdStr).toLowerCase()
          );
          const browserCdpUrl = await getBrowserCdpUrl(chromeSessionDir, {
            timeoutMs,
            requireTargetId,
          });
          console.log(browserCdpUrl);
          break;
        }

        case "killChrome": {
          const [pidStr, outputDir] = commandArgs;
          const pid = parseInt(pidStr, 10);
          if (isNaN(pid)) {
            console.error("Invalid PID");
            process.exit(1);
          }
          await killChrome(pid, outputDir);
          break;
        }

        case "killZombieChrome": {
          const [snapDir] = commandArgs;
          const killed = await killZombieChrome(snapDir);
          console.log(killed);
          break;
        }

        case "recover": {
          let processes_orphaned = 0;
          for (const value of commandArgs) {
            const pid = Number(value);
            if (!Number.isSafeInteger(pid) || pid <= 0) throw new Error("Invalid browser PID");
            // browser.py verified the live browser's local profile and owners.
            // No outputDir: recovery must never read or modify archive markers.
            if (await killChrome(pid)) processes_orphaned++;
          }
          console.log(JSON.stringify({ processes_orphaned }));
          break;
        }

        case "loadExtensionManifest": {
          const [unpacked_path] = commandArgs;
          const manifest = loadExtensionManifest(unpacked_path);
          console.log(JSON.stringify(manifest));
          break;
        }

        case "readBrowserMetadata": {
          const [chromeSessionDir = ".", timeoutMsStr = "10000"] = commandArgs;
          const timeoutMs = parseInt(timeoutMsStr, 10);
          if (isNaN(timeoutMs) || timeoutMs <= 0) {
            console.error("Invalid timeoutMs");
            process.exit(1);
          }
          const deadline = Date.now() + timeoutMs;
          let metadata = readBrowserMetadata(chromeSessionDir);
          while (metadata === null && Date.now() < deadline) {
            await sleep(250);
            metadata = readBrowserMetadata(chromeSessionDir);
          }
          if (metadata === null) {
            console.error(
              `Timeout waiting for browser metadata in ${chromeSessionDir}`
            );
            process.exit(1);
          }
          console.log(JSON.stringify(metadata));
          break;
        }

        case "getExtensionsDir": {
          console.log(getExtensionsDir());
          break;
        }

        case "getNodeModulesDir": {
          console.log(getNodeModulesDir());
          break;
        }

        default:
          console.error(`Unknown command: ${command}`);
          process.exit(1);
      }
    } catch (error) {
      console.error(`Error: ${error.message}`);
      process.exit(1);
    }
  })();
}
