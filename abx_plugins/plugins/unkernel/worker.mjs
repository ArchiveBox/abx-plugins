import { BaseDisk, createKernel, FsError } from "./sdk/web.mjs";

const base = new URL(".", self.location);
const boot = await new Promise((resolve) => {
  self.onmessage = resolve;
});
const snapshot = boot.data.id;
const imagePort = boot.ports[0];
const requests = new Map();
let nextRequest = 0;
imagePort.onmessage = ({ data }) => {
  const { resolve, reject } = requests.get(data.id);
  requests.delete(data.id);
  data.error ? reject(new Error(data.error)) : resolve(data);
};
function imageRead(data) {
  return new Promise((resolve, reject) => {
    const id = ++nextRequest;
    requests.set(id, { resolve, reject });
    imagePort.postMessage({ ...data, id });
  });
}
function endpoint(name) {
  return new URL(`snapshot/${snapshot}/${name}`, base);
}
const toBase64 = (bytes) => {
  let text = "";
  for (let offset = 0; offset < bytes.length; offset += 32768)
    text += String.fromCharCode(...bytes.subarray(offset, offset + 32768));
  return btoa(text);
};
const fromBase64 = (value) =>
  Uint8Array.from(atob(value), (char) => char.charCodeAt(0));
async function rpc(request) {
  const response = await fetch(endpoint("fs"), {
    method: "POST",
    body: JSON.stringify(request),
  });
  const result = await response.json();
  if (result.error) throw new FsError(result.code || "EIO", result.error);
  return result.value;
}
function remoteFs(volume) {
  const source = {};
  for (const method of [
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
  ]) {
    source[method] = async (...args) => {
      const value = await rpc({ volume, method, args });
      if (!["open", "create"].includes(method)) return value;
      const file = {};
      for (const operation of [
        "read",
        "write",
        "getattr",
        "setattr",
        "fsync",
        "close",
      ]) {
        file[operation] = async (...params) => {
          if (operation === "write") params[1] = toBase64(params[1]);
          const result = await rpc({
            handle: value,
            method: operation,
            args: params,
          });
          return operation === "read" ? fromBase64(result) : result;
        };
      }
      return file;
    };
  }
  return source;
}
function socket(name) {
  const url = endpoint(name);
  url.protocol = "ws:";
  const connection = new WebSocket(url);
  connection.binaryType = "arraybuffer";
  return connection;
}
async function opened(connection) {
  await new Promise((resolve, reject) => {
    connection.addEventListener("open", resolve, { once: true });
    connection.addEventListener(
      "error",
      () => reject(new Error("Unkernel connection failed")),
      { once: true },
    );
  });
}
let vm, terminal, disconnected = false;
// Socket loss can race the image read or kernel construction.
function disconnect() {
  disconnected = true;
  vm?.stop();
}
const control = socket("control");
control.onclose = disconnect;
await opened(control);
const send = (message) => control.send(JSON.stringify(message));
const children = new Map();
const signals = new Map();
self.onmessage = ({ data }) => {
  if (data.input) terminal?.write(data.input);
  if (data.cols) terminal?.resize(data.cols, data.rows);
};
try {
  const config = await (await fetch(endpoint("config.json"))).json();
  const ethernet = socket("ethernet");
  ethernet.onclose = disconnect;
  await opened(ethernet);
  let kernel;
  ethernet.onmessage = ({ data }) => kernel?.receiveFrame(new Uint8Array(data));
  const net = {
    mac: new Uint8Array([0x52, 0x54, 0x00, 0x12, 0x34, 0x56]),
    attach(value) {
      kernel = value;
    },
    send(frame) {
      ethernet.send(frame);
    },
    close() {
      ethernet.close();
    },
  };
  // Same HttpBase/BaseDisk boot as archivebox.io/live. The read-only image is
  // opened once per crawl; only immutable blocks and compiled code are shared.
  const image = await imageRead({ init: true });
  if (disconnected) throw new Error("Unkernel disconnected");
  vm = await createKernel({
    kernel: image.kernel,
    memoryMiB: config.memoryMiB,
    cpus: 1,
    distro: new BaseDisk({
      size: image.size,
      read: async (offset, length) =>
        (await imageRead({ offset, length })).bytes,
    }),
    net,
    mounts: {
      "/mnt/snapshot": remoteFs("snapshot"),
      "/mnt/persona": { fs: remoteFs("persona"), readOnly: true },
    },
    onProgress(event) {
      send({ progress: event.stage });
    },
  });
  if (disconnected) throw new Error("Unkernel disconnected");
  const ready = await vm.exec("/bin/true", [], { timeout: config.timeout });
  if (ready.exitCode !== 0) throw new Error(ready.stderr);
  control.onmessage = async ({ data }) => {
    const request = JSON.parse(data);
    if (request.signal) {
      signals.set(request.id, request.signal);
      children.get(request.id)?.kill(request.signal);
      return;
    }
    try {
      const child = await vm.spawn(request.file, request.args, {
        pty: true,
        cols: boot.data.cols,
        rows: boot.data.rows,
        cwd: request.cwd,
        env: request.env,
      });
      children.set(request.id, child);
      if (signals.has(request.id)) child.kill(signals.get(request.id));
      terminal = child;
      const pipe = (stream, name) =>
        stream.pipeTo(
          new WritableStream({
            write(bytes) {
              self.postMessage({ output: bytes });
              send({ id: request.id, [name]: toBase64(bytes) });
            },
          }),
        );
      const [ended] = await Promise.all([
        child.ended,
        pipe(child.output, "stdout"),
      ]);
      send({
        id: request.id,
        exitCode:
          ended.type === "exit"
            ? ended.code
            : ended.type === "signal"
              ? null
              : 1,
        signal: ended.signal,
      });
    } catch (error) {
      send({ id: request.id, error: String(error), exitCode: 1 });
    } finally {
      terminal = null;
      children.delete(request.id);
      signals.delete(request.id);
    }
  };
  vm.exited.then((result) =>
    send({ error: `Unkernel stopped: ${JSON.stringify(result)}` }),
  );
  send({ ready: true });
} catch (error) {
  if (control.readyState === WebSocket.OPEN) send({ error: String(error) });
  await vm?.stop();
}
