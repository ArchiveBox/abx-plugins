// The crawl shares immutable image blocks; every snapshot gets its own VM
// and one real abx-dl PTY. xterm interprets its untouched ANSI byte stream.
const image = new Worker(new URL("image.mjs", location.href), { type: "module" });
const workers = new Map();
window.startVM = (id) => {
  const container = document.createElement("div");
  container.className = "terminal";
  document.querySelector("#output").append(container);
  const terminal = new Terminal({ fontSize: 13, scrollback: 10000, theme: { background: "#171717" } });
  const fit = new FitAddon.FitAddon();
  terminal.loadAddon(fit);
  terminal.open(container);
  fit.fit();
  const worker = new Worker(new URL("worker.mjs", location.href), { type: "module" });
  const channel = new MessageChannel();
  image.postMessage({}, [channel.port1]);
  worker.postMessage({ id, cols: terminal.cols, rows: terminal.rows }, [channel.port2]);
  worker.onmessage = ({ data }) => {
    if (data.output) terminal.write(data.output);
  };
  terminal.onData((input) => worker.postMessage({ input }));
  const resize = new ResizeObserver(() => {
    fit.fit();
    worker.postMessage({ cols: terminal.cols, rows: terminal.rows });
  });
  resize.observe(container);
  worker.onerror = (event) => {
    document.querySelector("#status").textContent = event.message;
  };
  workers.set(id, { worker, resize, terminal, container });
  document.querySelector("#status").textContent = `Unkernel · ${workers.size} ${workers.size === 1 ? "snapshot" : "snapshots"}`;
};
window.stopVM = (id) => {
  const session = workers.get(id);
  session?.worker.terminate();
  session?.resize.disconnect();
  session?.terminal.dispose();
  session?.container.remove();
  workers.delete(id);
  document.querySelector("#status").textContent = `Unkernel · ${workers.size} ${workers.size === 1 ? "snapshot" : "snapshots"}`;
};
