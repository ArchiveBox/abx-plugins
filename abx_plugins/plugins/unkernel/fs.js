"use strict";

const fs = require("node:fs/promises");
const path = require("node:path");

// Forward Unkernel's Fs/FsFile API unchanged. Keeping operations serialized
// also keeps a guest rename/symlink swap from racing host path validation.
function serveFs(nodeFs, roots) {
  const volumes = Object.fromEntries(
    Object.entries(roots).map(([name, root]) => [name, nodeFs(root)]),
  );
  const handles = new Map();
  let next = 0;
  let pending = Promise.resolve();
  const pathMethods = new Set([
    "getattr",
    "readdir",
    "open",
    "create",
    "mkdir",
    "symlink",
    "readlink",
    "remove",
    "rename",
    "link",
    "setattr",
    "statfs",
  ]);
  const fileMethods = new Set([
    "read",
    "write",
    "getattr",
    "setattr",
    "fsync",
    "close",
  ]);
  async function check(root, name, finalDirectory = false) {
    if (
      typeof name !== "string" ||
      !name.startsWith("/") ||
      name.includes("\0") ||
      name.split("/").some((p) => p === "." || p === "..")
    ) {
      throw Object.assign(new Error("Invalid mount path"), { code: "EINVAL" });
    }
    const parts = name.split("/").filter(Boolean);
    if (!finalDirectory) parts.pop();
    let current = root;
    for (const part of parts) {
      current = path.join(current, part);
      if (!(await fs.lstat(current)).isDirectory()) {
        throw Object.assign(new Error("Mount path traverses a symlink"), {
          code: "EACCES",
        });
      }
    }
  }
  async function execute({ volume, handle, method, args = [] }) {
    if (handle !== undefined) {
      if (!fileMethods.has(method) || !handles.has(handle))
        throw Object.assign(new Error("Invalid file handle"), {
          code: "EBADF",
        });
      const file = handles.get(handle);
      if (method === "write") args[1] = Buffer.from(args[1], "base64");
      if (
        method === "read" &&
        (!Number.isSafeInteger(args[1]) || args[1] < 0 || args[1] > 1024 * 1024)
      )
        throw new Error("Invalid read size");
      const result = await file[method](...args);
      if (method === "close") handles.delete(handle);
      return method === "read"
        ? Buffer.from(result).toString("base64")
        : result;
    }
    if (!Object.hasOwn(volumes, volume) || !pathMethods.has(method))
      throw Object.assign(new Error("Invalid mount"), { code: "EACCES" });
    // Source code is mounted read-only in both the guest and host. A browser
    // transport bug must never turn that into write access to a checkout.
    if (
      volume === "plugins" &&
      !["getattr", "readdir", "open", "readlink", "statfs"].includes(method)
    )
      throw Object.assign(new Error("Read-only mount"), { code: "EROFS" });
    if (
      volume === "plugins" &&
      method === "open" &&
      (args[1].write || args[1].truncate)
    )
      throw Object.assign(new Error("Read-only mount"), { code: "EROFS" });
    if (method !== "statfs")
      await check(roots[volume], args[0], method === "readdir");
    if (["rename", "link"].includes(method))
      await check(roots[volume], args[1]);
    const result = await volumes[volume][method](...args);
    if (["open", "create"].includes(method)) {
      const id = ++next;
      handles.set(id, result);
      return id;
    }
    return result;
  }
  return {
    call(request) {
      const result = pending.then(() => execute(request));
      pending = result.catch(() => {});
      return result;
    },
    async close() {
      await pending;
      await Promise.allSettled(
        [...handles.values()].map((file) => file.close()),
      );
      handles.clear();
    },
  };
}
module.exports = { serveFs };
