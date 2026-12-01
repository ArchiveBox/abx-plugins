// The crawl owns this tab; each snapshot owns a dedicated worker and VM.
const image = new Worker(new URL("image.mjs", location.href), {
  type: "module",
});
const workers = new Map();
const output = document.querySelector("#output");
const decoder = new TextDecoder();
let offset = 0;
async function readOutput() {
  try {
    const response = await fetch("stdout.txt", {
      headers: { Range: `bytes=${offset}-` },
      cache: "no-store",
    });
    if (response.ok) {
      const bytes = await response.arrayBuffer();
      const atBottom = output.scrollTop + output.clientHeight >= output.scrollHeight - 20;
      output.append(document.createTextNode(decoder.decode(bytes, { stream: true })));
      offset += bytes.byteLength;
      if (atBottom) output.scrollTop = output.scrollHeight;
    }
  } finally {
    setTimeout(readOutput, 500);
  }
}
readOutput();
window.startVM = (id) => {
  const worker = new Worker(new URL("worker.mjs", location.href), {
    type: "module",
  });
  const channel = new MessageChannel();
  image.postMessage({}, [channel.port1]);
  worker.postMessage({ id }, [channel.port2]);
  worker.onerror = (event) => {
    document.querySelector("#status").textContent =
      event.message || "Unkernel worker failed to load";
  };
  workers.set(id, worker);
  document.querySelector("#status").textContent =
    `Unkernel · ${workers.size} ${workers.size === 1 ? "snapshot" : "snapshots"}`;
};
window.stopVM = (id) => {
  workers.get(id)?.terminate();
  workers.delete(id);
  document.querySelector("#status").textContent =
    `Unkernel · ${workers.size} ${workers.size === 1 ? "snapshot" : "snapshots"}`;
};
