#!/usr/bin/env -S abxpkg run --script --deps-from=../config.json:required_binaries node
// /// script
// ///
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const os = require("node:os");
const { test } = require("node:test");
const { pathToFileURL } = require("node:url");
const { serveFs } = require("../fs.js");

test("snapshot writes create files and leave symlink targets untouched", async (t) => {
  const { nodeFs } = await import(pathToFileURL(require.resolve("unkernel")).href);
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "unkernel-"));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  const mount = serveFs(nodeFs, { snapshot: await fs.realpath(root) });
  t.after(() => mount.close());
  const call = (method, ...args) => mount.call({ volume: "snapshot", method, args });
  const handle = await call("create", "/data", 0o600);
  await mount.call({ handle, method: "write", args: [0, Buffer.from("saved").toString("base64")] });
  await mount.call({ handle, method: "close" });
  await fs.symlink("data", path.join(root, "alias"));
  for (const [method, flags] of [
    ["open", { write: true, truncate: true }],
    ["create", 0o600],
    ["setattr", { size: 0 }],
  ]) {
    await assert.rejects(call(method, "/alias", flags), { code: "EACCES" });
  }
  assert.equal(await call("readlink", "/alias"), "data");
  await call("link", "/data", "/second");
  assert.equal(await fs.readFile(path.join(root, "second"), "utf8"), "saved");
});
