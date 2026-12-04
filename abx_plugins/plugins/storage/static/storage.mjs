const root = document.getElementById("storage-ui");
const $ = (id) => document.getElementById(`storage-${id}`);
const state = { path: "", view: "map", metric: "disk", q: "", offset: 0, hidden: "1", group: "", group_path: "[]" };
let data, selected, controller, poll, filterTimer, scanController, scanTask;
let collectionBytes = 0;
const colors = ["#7aa2f7", "#54b6df", "#ea9148", "#d68cb8", "#a3be8c", "#b5a0da", "#88c0d0", "#c4ab73"];
const size = (bytes = 0) => {
  const index = Math.min(5, Math.floor(Math.log2(Math.max(1, bytes)) / 10));
  return `${(bytes / 1024 ** index).toLocaleString(undefined, { maximumFractionDigits: index ? 1 : 0 })} ${["B", "KiB", "MiB", "GiB", "TiB", "PiB"][index]}`;
};
const entrySize = (entry, metric = state.metric) => {
  const node = el("span", size(entry[metric]));
  node.className = "storage-size";
  node.dataset.estimated = String(!!entry.estimated);
  return node;
};
const name = (entry) => entry.name || entry.path.split("/").pop() || "/";
const date = (seconds) => seconds ? new Date(seconds * 1000).toLocaleString() : "—";
const el = (tag, text) => { const node = document.createElement(tag); if (text !== undefined) node.append(text); return node; };

function navigate(path, values = []) {
  state.path = path;
  state.group_path = JSON.stringify(values);
  state.offset = 0;
  selected = null;
  $("details").hidden = true;
  load();
}

function openEntry(entry) {
  navigate(entry.group_path ? state.path : entry.path, entry.group_path || []);
}

function details(entry) {
  selected = entry;
  $("details").hidden = false;
  $("details").querySelector("h2").textContent = name(entry);
  const list = $("details").querySelector("dl");
  list.replaceChildren();
  for (const [label, value] of [["Path", entry.path || "/"], ["Type", entry.type], ["Disk", entrySize(entry, "disk")], ["Apparent", entrySize(entry, "apparent")], ["Items", entry.entries.toLocaleString()], ["Unreadable", entry.errors.toLocaleString()]]) {
    list.append(el("dt", label), el("dd", value));
  }
  $("open").hidden = entry.type !== "dir";
  $("selection").replaceChildren(`${entry.path || "/"} · `, entrySize(entry), ` · ${entry.entries.toLocaleString()} items`);
  root.querySelectorAll("#storage-map button").forEach((button) => button.setAttribute("aria-pressed", String(button.dataset.path === entry.path)));
  root.querySelectorAll("#storage-files tbody tr").forEach((row) => row.setAttribute("aria-selected", String(row.dataset.path === entry.path)));
}

function activate(button, entry) {
  button.addEventListener("click", () => details(entry));
  button.addEventListener("dblclick", () => { if (entry.type === "dir") openEntry(entry); });
  button.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && entry.type === "dir") { event.preventDefault(); openEntry(entry); }
  });
}

// Split by cumulative size along the longer dimension. Rectangles preserve
// dfdu's measured proportions while staying usable on narrow displays.
function rectangles(entries, x, y, width, height, draw) {
  if (!entries.length) return;
  if (entries.length === 1) { draw(entries[0], x, y, width, height); return; }
  const total = entries.reduce((sum, entry) => sum + entry[state.metric], 0);
  let split = 1, sum = entries[0][state.metric];
  while (split < entries.length - 1 && sum + entries[split][state.metric] / 2 < total / 2) sum += entries[split++][state.metric];
  const ratio = sum / total;
  if (width >= height) {
    rectangles(entries.slice(0, split), x, y, width * ratio, height, draw);
    rectangles(entries.slice(split), x + width * ratio, y, width * (1 - ratio), height, draw);
  } else {
    rectangles(entries.slice(0, split), x, y, width, height * ratio, draw);
    rectangles(entries.slice(split), x, y + height * ratio, width, height * (1 - ratio), draw);
  }
}

function renderContents() {
  if (!data?.entries) return;
  const map = $("map"), files = $("files");
  map.hidden = state.view !== "map";
  files.hidden = state.view === "map";
  map.replaceChildren();
  const body = files.querySelector("tbody");
  body.replaceChildren();
  const entries = data.entries;
  $("empty").textContent = data.scanning ? "Scanning…" : "No matching files";
  $("empty").hidden = entries.length > 0;
  $("more").hidden = data.next === null;
  if (state.view === "map") {
    const positive = entries.filter((entry) => entry[state.metric] > 0);
    if (!positive.length) { $("empty").textContent = entries.length ? "0 B in this folder" : data.scanning ? "Scanning…" : "No matching files"; $("empty").hidden = false; }
    for (const entry of positive) {
      const button = el("button");
      const hash = Array.from(entry.path).reduce((sum, char) => ((sum * 31) + char.codePointAt(0)) >>> 0, 0);
      button.style.background = colors[hash % colors.length];
      button.dataset.path = entry.path;
      button.title = `${entry.path}\n${size(entry[state.metric])}`;
      button.setAttribute("aria-label", `${name(entry)}, ${size(entry[state.metric])}`);
      button.setAttribute("aria-pressed", String(selected?.path === entry.path));
      activate(button, entry);
      map.append(button);
    }
    layoutMap();
  } else {
    for (const entry of entries) {
      const row = el("tr");
      row.dataset.path = entry.path;
      row.setAttribute("aria-selected", String(selected?.path === entry.path));
      const cell = el("td"), button = el("button", `${entry.type === "dir" ? "▸ " : ""}${(state.view === "largest" || state.group) && !entry.group_path ? entry.path : name(entry)}`);
      button.title = entry.path;
      activate(button, entry);
      cell.append(button);
      const bar = el("span");
      bar.className = "storage-bar";
      bar.style.width = `${100 * entry[state.metric] / Math.max(1, data.entry[state.metric])}%`;
      cell.append(bar);
      row.append(cell, el("td", entrySize(entry)), el("td", entry.entries.toLocaleString()));
      body.append(row);
    }
  }
}

function layoutMap() {
  if (!data?.entries || state.view !== "map") return;
  const map = $("map");
  const buttons = new Map(Array.from(map.children, (button) => [button.dataset.path, button]));
  // Keep the button elements during resize/selection so focus and a second
  // click still reach the same directory after its details panel opens.
  rectangles(data.entries.filter((entry) => entry[state.metric] > 0), 0, 0, map.clientWidth, map.clientHeight, (entry, x, y, width, height) => {
    const button = buttons.get(entry.path);
    if (!button) return;
    Object.assign(button.style, { left: `${x}px`, top: `${y}px`, width: `${width}px`, height: `${height}px`, padding: width > 55 && height > 32 ? "9px" : "0" });
    button.replaceChildren();
    if (width > 55 && height > 32) button.append(el("strong", name(entry) + (entry.type === "dir" ? "/" : "")));
    if (width > 65 && height > 55) button.append(entrySize(entry));
  });
}

function render() {
  $("error").hidden = !data.error;
  $("error").textContent = data.error || "";
  $("rescan").disabled = data.scanning;
  $("cancel").hidden = !data.scanning;
  const progress = data.progress || {};
  const scanning = ` · ${(progress.entries || 0).toLocaleString()} items · ${progress.batches || 0} folders · ${Math.floor((progress.elapsed_ms || 0) / 1000)} s`;
  if (!data.entry) {
    $("map").hidden = !data.scanning;
    $("files").hidden = true;
    root.dataset.ready = "true";
    $("status").textContent = data.scanning ? `● Scanning${scanning}` : data.error ? "Scan stopped" : "Ready";
    $("status").title = data.scanning ? progress.path || "/" : "";
    $("empty").hidden = data.scanning || !!data.error;
    $("empty").textContent = "Rescan to inspect storage";
    return;
  }
  root.dataset.ready = "true";
  const summary = data.summary;
  if (data.scanning) $("status").replaceChildren("● Scanning · ", entrySize(data.entry), scanning);
  else $("status").replaceChildren(`${summary.complete ? "● Done" : "● Incomplete"} · ${data.entry.entries.toLocaleString()} items · `, entrySize(data.entry), summary.totals.errors ? ` · ${summary.totals.errors} unreadable` : "");
  $("status").title = data.scanning ? progress.path || "/" : `Scanned ${date(data.scanned_at)} in ${(summary.elapsed_ms / 1000).toFixed(1)} s`;
  const trail = $("path");
  trail.replaceChildren();
  const parts = state.path ? state.path.split("/") : [];
  ["/", ...parts].forEach((part, index) => {
    if (index) trail.append(el("span", "/"));
    const button = el("button", part);
    if (!index) { button.textContent = "⌂"; button.setAttribute("aria-label", "Collection root"); button.title = "Collection root"; }
    button.addEventListener("click", () => navigate(parts.slice(0, index).join("/")));
    trail.append(button);
  });
  if (state.group) JSON.parse(state.group_path).forEach((value, index, values) => {
    trail.append(el("span", "/"));
    const button = el("button", value || "—");
    button.addEventListener("click", () => navigate(state.path, values.slice(0, index + 1)));
    trail.append(button);
  });
  const { used, total, free } = data.capacity || {};
  $("capacity").textContent = data.capacity ? `${size(free)} free of ${size(total)}` : "";
  $("meter").value = total ? used / total : 0;
  if (!selected) $("selection").replaceChildren(`${entriesLabel()} · `, entrySize(data.entry));
  renderContents();
}

function entriesLabel() {
  return `${data.entries.length.toLocaleString()} entries shown${state.offset ? ` · from ${(state.offset + 1).toLocaleString()}` : ""}`;
}

async function load() {
  clearTimeout(poll);
  controller?.abort();
  controller = new AbortController();
  const current = controller;
  try {
    const response = await fetch(`data/?${new URLSearchParams({ ...state, collection_bytes: collectionBytes })}`, { signal: current.signal, cache: "no-store" });
    // The host can reject requests before Django with a plain-text response,
    // for example when its HTTP workers reach their resource limit.
    if (!response.ok && !response.headers.get("Content-Type")?.includes("application/json")) throw new Error(`Storage request failed (${response.status})`);
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || `Storage request failed (${response.status})`);
    data = result;
    // Estimated directory sizes can outrank measured entries before the index
    // is complete. Keep the current page ordered by what the user sees.
    data.entries?.sort((a, b) => b[state.metric] - a[state.metric]);
    render();
    if (data.scanning) poll = setTimeout(load, Math.max(1500, (data.poll_after || 0) * 1000));
  } catch (error) {
    if (error.name === "AbortError") return;
    $("error").hidden = false;
    $("error").textContent = error.message;
    $("status").textContent = "Storage unavailable";
    $("rescan").disabled = false;
  }
}

const groupFields = ["date", "domain", "plugin"];
const groupSelects = [1, 2, 3].map((index) => $(`group-${index}`));
groupSelects.forEach((select, index) => select.addEventListener("change", () => {
  const previous = state.group ? state.group.split(",") : ["", "", ""];
  const value = select.value;
  if (!value) {
    groupSelects.forEach((item) => { item.value = ""; });
    state.group = "";
  } else {
    const duplicate = previous.indexOf(value);
    // Swapping preserves the other choices. On first selection, fill the
    // remaining positions in Date / Domain / Plugin order without duplicates.
    if (duplicate !== -1 && duplicate !== index) previous[duplicate] = previous[index];
    previous[index] = value;
    const unused = groupFields.filter((field) => !previous.includes(field));
    const order = previous.map((field) => field || unused.shift());
    groupSelects.forEach((item, position) => { item.value = order[position]; });
    state.group = order.join(",");
  }
  navigate(state.path);
}));

root.querySelectorAll("[data-view]").forEach((button) => button.addEventListener("click", () => {
  state.view = button.dataset.view;
  state.offset = 0;
  root.querySelectorAll("[data-view]").forEach((item) => item.setAttribute("aria-pressed", String(item === button)));
  load();
}));
root.querySelectorAll("[data-metric]").forEach((button) => button.addEventListener("click", () => {
  state.metric = button.dataset.metric;
  state.offset = 0;
  root.querySelectorAll("[data-metric]").forEach((item) => item.setAttribute("aria-pressed", String(item === button)));
  load();
}));
$("filter").addEventListener("input", () => {
  clearTimeout(filterTimer);
  filterTimer = setTimeout(() => { state.q = $("filter").value; state.offset = 0; load(); }, 200);
});
$("hidden").addEventListener("change", () => { state.hidden = $("hidden").checked ? "1" : "0"; state.offset = 0; load(); });
$("more").addEventListener("click", () => { state.offset = data.next; load(); });
$("open").addEventListener("click", () => openEntry(selected));
$("close").addEventListener("click", () => { selected = null; $("details").hidden = true; render(); });
function stopScan() {
  scanController?.abort();
  scanController = null;
  clearTimeout(poll);
}

async function startScan(refresh = false) {
  stopScan();
  const current = new AbortController();
  scanController = current;
  if (scanTask) await scanTask;
  // Cancel or page navigation can arrive while the old connection closes.
  if (scanController !== current) return;
  $("rescan").disabled = true;
  scanTask = (async () => {
    try {
      const response = await fetch("data/", {
        method: "POST", signal: current.signal,
        headers: { "X-CSRFToken": root.querySelector("[name=csrfmiddlewaretoken]").value },
        body: new URLSearchParams({ action: refresh ? "rescan" : "scan" }),
      });
      if (!response.ok) throw new Error(`Storage request failed (${response.status})`);
      load();
      const reader = response.body.getReader();
      while (!(await reader.read()).done) { /* The open stream owns the scan. */ }
    } catch (error) {
      if (error.name !== "AbortError") {
        $("error").hidden = false;
        $("error").textContent = error.message;
      }
    } finally {
      if (scanController === current) scanController = null;
      if (!document.hidden) load();
    }
  })();
  await scanTask;
}

$("rescan").addEventListener("click", () => startScan(true));
$("cancel").addEventListener("click", stopScan);
window.addEventListener("pagehide", stopScan);
window.addEventListener("pageshow", (event) => { if (event.persisted) startScan(); });
document.addEventListener("visibilitychange", () => {
  // Switching tabs does not leave the page. Keep its scan connection alive
  // and refresh the displayed progress when the user returns.
  if (!document.hidden) load();
});
root.addEventListener("keydown", (event) => {
  if (["INPUT", "TEXTAREA", "BUTTON", "SELECT"].includes(event.target.tagName)) return;
  if (["1", "2", "3"].includes(event.key)) root.querySelectorAll("[data-view]")[Number(event.key) - 1].click();
  if (event.key === "/") { event.preventDefault(); $("filter").focus(); }
});
new ResizeObserver(layoutMap).observe($("map"));
// Reuse the header's existing cached collection summary. A background read
// does not schedule a new collection query or touch the archive mount.
const progressEndpoint = document.getElementById("progress-monitor")?.dataset.progressEndpoint;
if (progressEndpoint) {
  try {
    const url = new URL(progressEndpoint, location.href);
    url.search = new URLSearchParams({ collection: "1", background: "1", tree: "0", poll: "1" });
    const response = await fetch(url, { credentials: "same-origin", cache: "no-store" });
    if (response.ok) collectionBytes = (await response.json()).collection?.bytes || 0;
  } catch { /* The inventory remains usable when the host summary is unavailable. */ }
}
load();
startScan();
