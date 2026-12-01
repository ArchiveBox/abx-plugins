// The crawl owns this tab; each snapshot owns a dedicated worker and VM.
const image = new Worker(new URL("image.mjs", location.href), {
  type: "module",
});
const workers = new Map();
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
