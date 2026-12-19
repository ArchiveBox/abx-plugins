#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,./config.json:required_binaries node
// /// script
// ///
"use strict";
const { ensureNodeModuleResolution, loadConfig } = require("../base/utils.js");
const config = loadConfig();
if (!config.UNKERNEL_ENABLED) process.exit(0);
const shutdown =
  require("../base/daemon_lifecycle.js").captureShutdownSignals();
ensureNodeModuleResolution(module);
const { connectToBrowserEndpoint } = require("../chrome/chrome_utils.js");
const fs = require("node:fs");
const fsp = require("node:fs/promises");
const http = require("node:http");
const path = require("node:path");
const { randomUUID } = require("node:crypto");
const { pathToFileURL } = require("node:url");
const { WebSocketServer, WebSocket } = require("ws");
const { serveFs } = require("./fs.js");

async function main() {
  if (!config.UNKERNEL_IMAGE)
    throw new Error("Set UNKERNEL_IMAGE to the preinstalled EROFS image");
  const { nodeFs, NetStack, directBackend } = await import(
    pathToFileURL(require.resolve("unkernel")).href
  );
  const sdk = path.dirname(require.resolve("unkernel"));
  const crawl = await fsp.realpath(config.CRAWL_DIR);
  const prefix = `/${randomUUID()}/`;
  const sessions = new Map();
  const jobs = new Map();
  let browser,
    page,
    stopping = false;
  const json = (res, value, status = 200) => {
    res.writeHead(status, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify(value, (_, value) =>
        typeof value === "bigint" ? String(value) : value,
      ),
    );
  };
  async function body(req) {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    return JSON.parse(Buffer.concat(chunks).toString());
  }
  async function start(directory, persona) {
    const root = await fsp.realpath(directory);
    if (root !== crawl && !root.startsWith(crawl + path.sep))
      throw new Error("Snapshot is outside this crawl");
    if (sessions.has(root)) return sessions.get(root).ready;
    const id = randomUUID();
    let resolve, reject;
    const ready = new Promise((yes, no) => {
      resolve = yes;
      reject = no;
    });
    const session = {
      id,
      root,
      ready,
      resolve,
      reject,
      fs: serveFs(nodeFs, { snapshot: root, persona: await fsp.realpath(persona) }),
    };
    sessions.set(root, session);
    sessions.set(id, session);
    const timer = setTimeout(
      () => reject(new Error("Unkernel startup timed out")),
      config.UNKERNEL_TIMEOUT * 1000,
    );
    try {
      await Promise.all([page.evaluate((id) => window.startVM(id), id), ready]);
      return session;
    } catch (error) {
      await stop(root).catch((failure) => console.error(failure));
      throw error;
    } finally {
      clearTimeout(timer);
    }
  }
  async function stop(directory) {
    const session = sessions.get(directory);
    if (!session) return;
    sessions.delete(session.root);
    sessions.delete(session.id);
    session.reject(new Error("Unkernel stopped"));
    session.control?.close();
    session.network?.close();
    session.backend?.close();
    await Promise.all([
      session.fs.close(),
      page.evaluate((id) => window.stopVM(id), session.id),
    ]);
  }
  async function serveFile(req, res, filename) {
    const size = (await fsp.stat(filename)).size;
    let start = 0,
      end = size - 1;
    if (req.headers.range) {
      const match = /^bytes=(\d+)-(\d*)$/.exec(req.headers.range);
      if (!match) {
        res.writeHead(416);
        res.end();
        return;
      }
      start = Number(match[1]);
      end = match[2] ? Math.min(Number(match[2]), size - 1) : end;
      if (start > end) {
        res.writeHead(416);
        res.end();
        return;
      }
      res.statusCode = 206;
      res.setHeader("Content-Range", `bytes ${start}-${end}/${size}`);
    }
    res.setHeader("Accept-Ranges", "bytes");
    res.setHeader("Content-Length", end - start + 1);
    res.setHeader(
      "Content-Type",
      filename.endsWith(".wasm")
        ? "application/wasm"
        : /\.[cm]?js$/.test(filename)
          ? "text/javascript"
          : filename.endsWith(".html")
            ? "text/html"
            : filename.endsWith(".css")
              ? "text/css"
              : "application/octet-stream",
    );
    if (req.method === "HEAD") res.end();
    else fs.createReadStream(filename, { start, end }).pipe(res);
  }
  const server = http.createServer(async (req, res) => {
    res.setHeader("Cross-Origin-Opener-Policy", "same-origin");
    res.setHeader("Cross-Origin-Embedder-Policy", "require-corp");
    res.setHeader("Cross-Origin-Resource-Policy", "same-origin");
    try {
      if (!req.url.startsWith(prefix))
        return json(res, { error: "Not found" }, 404);
      const route = req.url.slice(prefix.length);
      const terminalAssets = {
        "xterm.js": require.resolve("@xterm/xterm"),
        "xterm.css": path.join(path.dirname(require.resolve("@xterm/xterm")), "../css/xterm.css"),
        "addon-fit.js": require.resolve("@xterm/addon-fit"),
      };
      if (terminalAssets[route]) return await serveFile(req, res, terminalAssets[route]);
      if (route === "start") {
        const data = await body(req);
        const session = await start(data.snapshot, data.persona);
        return json(res, { id: session.id });
      }
      if (route === "stop") {
        await stop((await body(req)).snapshot);
        return json(res, {});
      }
      if (route === "kill") {
        const data = await body(req);
        const job = jobs.get(data.id);
        job?.session.control.send(
          JSON.stringify({ id: data.id, signal: data.signal }),
        );
        return json(res, {});
      }
      if (route === "run") {
        const data = await body(req);
        const session = await start(data.snapshot);
        if (session.control?.readyState !== WebSocket.OPEN)
          throw new Error("Unkernel worker disconnected");
        jobs.set(data.id, { session, res });
        // Bound the whole command even when a stalled guest still sends output.
        const timer = setTimeout(() => {
          if (!jobs.delete(data.id)) return;
          res.end(JSON.stringify({ error: "Unkernel command timed out", exitCode: 124 }) + "\n");
          stop(session.root).catch((error) => console.error(error));
        }, config.UNKERNEL_TIMEOUT * 1000);
        res.writeHead(200, { "Content-Type": "application/x-ndjson" });
        // A killed transport cannot leave its guest CLI writing artifacts.
        res.on("close", () => {
          clearTimeout(timer);
          if (jobs.delete(data.id))
            session.control.send(
              JSON.stringify({ id: data.id, signal: "SIGKILL" }),
            );
        });
        session.control.send(JSON.stringify(data));
        return;
      }
      const match =
        /^snapshot\/([^/]+)\/(fs|control|ethernet|config.json)$/.exec(route);
      if (match) {
        const session = sessions.get(match[1]);
        if (!session) throw new Error("Snapshot VM is gone");
        if (match[2] === "config.json")
          return json(res, {
            memoryMiB: config.UNKERNEL_MEMORY_MB,
            timeout: config.UNKERNEL_TIMEOUT * 1000,
          });
        if (match[2] === "fs") {
          try {
            return json(res, { value: await session.fs.call(await body(req)) });
          } catch (error) {
            return json(res, { error: error.message, code: error.code });
          }
        }
      }
      if (route === "image.erofs") {
        if (/^https?:/.test(config.UNKERNEL_IMAGE)) {
          const response = await fetch(config.UNKERNEL_IMAGE, {
            method: req.method,
            headers: req.headers.range ? { Range: req.headers.range } : {},
          });
          res.writeHead(
            response.status,
            Object.fromEntries(
              [...response.headers].filter(([key]) =>
                [
                  "content-length",
                  "content-range",
                  "accept-ranges",
                  "content-type",
                ].includes(key),
              ),
            ),
          );
          if (response.body)
            for await (const chunk of response.body) res.write(chunk);
          res.end();
        } else await serveFile(req, res, config.UNKERNEL_IMAGE);
        return;
      }
      if (/^sdk\/(?:_chunks\/)?[\w.-]+$/.test(route))
        return await serveFile(req, res, path.join(sdk, route.slice(4)));
      if (["index.html", "page.js", "worker.mjs", "image.mjs"].includes(route))
        return await serveFile(req, res, path.join(__dirname, route));
      json(res, { error: "Not found" }, 404);
    } catch (error) {
      if (!res.headersSent) json(res, { error: String(error) }, 500);
      else res.destroy(error);
    }
  });
  const sockets = new WebSocketServer({ noServer: true });
  server.on("upgrade", (req, socket, head) => {
    const match =
      req.url.startsWith(prefix) &&
      /^snapshot\/([^/]+)\/(control|ethernet)$/.exec(
        req.url.slice(prefix.length),
      );
    const session = match && sessions.get(match[1]);
    if (!session || req.headers.origin !== origin) return socket.destroy();
    sockets.handleUpgrade(req, socket, head, (connection) => {
      if (match[2] === "ethernet") {
        session.backend = directBackend();
        session.network = new NetStack({ backend: session.backend });
        session.network.attach({
          receiveFrame(frame) {
            if (connection.readyState === WebSocket.OPEN)
              connection.send(frame);
          },
        });
        connection.on("message", (bytes) => session.network.send(bytes));
        connection.on("close", () => {
          session.network.close();
          session.backend.close();
        });
        return;
      }
      session.control = connection;
      connection.on("message", (bytes) => {
        const data = JSON.parse(bytes);
        if (data.ready) return session.resolve(session);
        if (data.progress) {
          console.error(`[unkernel] ${session.id}: ${data.progress}`);
          return;
        }
        const job = jobs.get(data.id);
        if (job) {
          job.res.write(JSON.stringify(data) + "\n");
          if ("exitCode" in data) {
            jobs.delete(data.id);
            job.res.end();
          }
        } else if (data.error) {
          // A VM-wide exit has no job ID. Closing control completes every
          // active response via the same path as a disconnected worker.
          session.reject(new Error(data.error));
          connection.close();
        }
      });
      connection.on("close", () => {
        session.reject(new Error("Unkernel worker disconnected"));
        for (const [id, job] of jobs)
          if (job.session === session) {
            jobs.delete(id);
            job.res.end(
              JSON.stringify({
                error: "Unkernel worker disconnected",
                exitCode: 1,
              }) + "\n",
            );
          }
      });
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const origin = `http://127.0.0.1:${server.address().port}`;
  const endpoint = origin + prefix;
  const cdp = (
    await fsp.readFile(path.join(crawl, "chrome/cdp_url.txt"), "utf8")
  ).trim();
  browser = await connectToBrowserEndpoint(require("puppeteer"), cdp, {
    defaultViewport: null,
  });
  page = await browser.newPage();
  page.on("pageerror", (error) => console.error(error));
  await page.goto(endpoint + "index.html");
  const statePath = path.join(crawl, ".abx-dl/unkernel/session.json");
  // Keep ephemeral session state with the runner bookkeeping so final-file
  // hooks hash only retained snapshot artifacts.
  await fsp.mkdir(path.dirname(statePath), { recursive: true });
  await fsp.writeFile(statePath, JSON.stringify({ endpoint }), { mode: 0o600 });
  shutdown(async () => {
    if (stopping) return;
    stopping = true;
    for (const [key, session] of sessions)
      if (key === session.root) await stop(key);
    await page.close();
    browser.disconnect();
    server.closeAllConnections();
    server.close();
    sockets.close();
    await fsp.rm(statePath, { force: true });
    process.exit(0);
  });
  console.log("Unkernel ready");
}
main().catch((error) => {
  console.error(error);
  process.exit(1);
});
