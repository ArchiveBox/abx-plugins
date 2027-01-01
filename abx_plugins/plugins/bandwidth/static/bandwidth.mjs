const root = document.getElementById("bandwidth-ui");
const $ = (id) => root.querySelector(`#${id}`);
const bytes = (value) => {
  let i = 0;
  const units = ["B", "KB", "MB", "GB", "TB"];
  while (value >= 1000 && i < 4) {
    value /= 1000;
    i++;
  }
  return `${value.toLocaleString(undefined, { maximumFractionDigits: value < 10 ? 2 : 1 })} ${units[i]}`;
};
const duration = (seconds) =>
  seconds >= 3600
    ? `${(seconds / 3600).toFixed(1)} hr`
    : seconds >= 60
    ? `${(seconds / 60).toFixed(1)} min`
    : `${seconds.toFixed(1)} s`;
function el(tag, text, className) {
  const n = document.createElement(tag);
  if (text != null) n.textContent = text;
  if (className) n.className = className;
  return n;
}
function transferRate({ rate, limit }) {
  const value = (rate / 1024).toLocaleString(undefined, { maximumFractionDigits: 1 });
  return value + (limit ? " / " + limit.toLocaleString() : "") + " KiB/s";
}
const icons = {
  calendar: "M5 5h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2M3 10h18M8 3v4m8-4v4",
  sliders: "M3 7h3m4 0h11M3 17h10m4 0h4 M10 7a2 2 0 1 1-4 0 2 2 0 1 1 4 0 M17 17a2 2 0 1 1-4 0 2 2 0 1 1 4 0",
  expand: "M4 10V4h6m4 0h6v6m0 4v6h-6m-4 0H4v-6",
  pencil: "M4 16 16 4a2.8 2.8 0 0 1 4 4L8 20l-5 1zM14 6l4 4",
  crawls: "M3 5h7l2 2h9v12H3zM8 13h8m-4-4v8",
  plugins: "M9 3v5m6-5v5M6 8h12v3a6 6 0 0 1-12 0zM12 17v4",
  interfaces: "M3 13h18v6H3zM6 16h1m4 0h1m4 0h1M8 9a6 6 0 0 1 8 0M5 6a10 10 0 0 1 14 0",
  sites: "M12 3v18M3 12h18M12 3a9 9 0 1 0 0 18 9 9 0 1 0 0-18zM12 3c5 5 5 13 0 18C7 16 7 8 12 3z",
  disk: "M5 4h14l2 12v4H3v-4zM3 16h18m-5 2h2",
  snapshots: "M7 3h12v14H7zM4 7v13h12M10 7h6m-6 4h6",
  pulse: "M2 12h5l3-7 4 14 3-7h5",
  receive: "M12 4v11m-4-4 4 4 4-4M5 18v2h14v-2",
  clock: "M12 3a9 9 0 1 0 0 18 9 9 0 1 0 0-18zm0 4v5l4 2",
};
const svg = (tag) => document.createElementNS("http://www.w3.org/2000/svg", tag);
function icon(name) {
  const node = svg("svg");
  node.setAttribute("viewBox", "0 0 24 24");
  node.setAttribute("aria-hidden", "true");
  node.classList.add("metric-icon");
  const path = svg("path");
  path.setAttribute("d", icons[name]);
  node.append(path);
  return node;
}
function editLink(g) {
  const a = el("a", null, "edit-limit");
  a.href = `?tab=limits&range=${range}&domain=${encodeURIComponent(g.id)}`;
  a.ariaLabel = a.title = `Edit rate limit for ${g.id}`;
  a.append(icon("pencil"));
  return a;
}
const { range, rangeLabel } = root.dataset;
const rangeSeconds = Number(root.dataset.rangeSeconds);
const columns = { crawls: new Map(), plugins: new Map(), sites: new Map() };
const ranks = {
  crawls: { key: "bandwidth", direction: -1 },
  plugins: { key: "bandwidth", direction: -1 },
  sites: { key: "hits", direction: -1 },
};
const labels = { disk: "Disk", time: "Time", cpu: "CPU", snapshots: "Snaps", bandwidth: "Transfer", hits: "Req." };
let chartKey = root.dataset.metric || "bytes", previous;
let events;

function group(kind, id) {
  const map = columns[kind];
  if (!map.has(id)) map.set(id, { id, name: id, disk: 0, time: 0, hits: 0, snapshots: 0 });
  if (kind === "plugins" && id === "responses")
    map.get(id).name = "chrome-based plugins";
  return map.get(id);
}
function format(key, n) {
  if (n == null) return "—";
  if (["disk", "bytes", "bandwidth"].includes(key)) return bytes(n);
  return ["time", "cpu"].includes(key) ? duration(n) : n.toLocaleString();
}
function fields(kind) {
  const key = ranks[kind].key;
  if (kind === "sites") return ["name", "hits", "snapshots", "bandwidth"];
  const secondary = kind === "plugins" ? "time" : "bandwidth";
  return ["name", key === "name" || key === "disk" ? secondary : key, "disk"];
}

async function data(source, params) {
  const query = new URLSearchParams({ source, range, ...params });
  const response = await fetch((root.dataset.index || "") + "data/?" + query);
  if (!response.ok || response.redirected) throw new Error(response.status);
  return response.json();
}

async function details(kind, g) {
  const panel = $("details");
  panel.className = "bandwidth-card";
  panel.replaceChildren(el("header", g.name));
  if (g.label) panel.append(el("small", g.label));
  for (const key of Object.keys(labels)) {
    if (kind === "sites" ? ["disk", "time", "cpu"].includes(key) : key === "hits") continue;
    const row = el("div", null, "pair");
    row.append(el("span", labels[key]), el("b", format(key, g[key])));
    panel.append(row);
  }
  if (kind === "sites") panel.append(editLink(g));
  $("detail").querySelector("h2").textContent = { sites: "Site", crawls: "Crawl", plugins: "Plugin" }[kind] + " details";
  const links = el("div");
  panel.append(links);
  $("detail").showModal();
  // A third-party host may have transferred files for another site's
  // snapshot. Use the transfer links even when it has no captures of its own.
  const metric = g.bandwidth && (kind === "sites" || ranks[kind].key === "bandwidth") ? "bytes" : "disk";
  const snapshots = await data("links", { kind, id: g.id, metric });
  for (const [id, url] of Object.entries(snapshots)) {
    const link = el("a", url);
    link.href = "../core/snapshot/" + id + "/change/";
    links.append(link);
  }
}

function render(kind) {
  const rank = ranks[kind];
  const keys = fields(kind);
  const head = $(kind + "-head");
  head.replaceChildren();
  for (const key of keys) {
    const button = el("button", labels[key] || { sites: "Domain", plugins: "Plugin", crawls: "Crawl" }[kind], "bare");
    if (key === rank.key) {
      button.classList.add("selected");
      button.append(rank.direction === -1 ? " ↓" : " ↑");
    }
    button.onclick = () => {
      rank.direction = key === rank.key ? -rank.direction : key === "name" ? 1 : -1;
      rank.key = key;
      if (kind !== "sites") $(kind + "-sort").value = key;
      render(kind);
      $(kind).scrollTop = 0;
    };
    head.append(button);
  }
  const query = kind === "sites" ? $("site-search").value.trim().toLowerCase() : "";
  const rows = [...columns[kind].values()].filter(g => !query || g.id.includes(query));
  rows.sort((a, b) => {
    const x = a[rank.key], y = b[rank.key];
    return Number(x == null) - Number(y == null) ||
      rank.direction * (rank.key === "name" ? x.localeCompare(y) : x - y) || a.id.localeCompare(b.id);
  });
  const max = rank.key === "name" ? 1 : rows.reduce((m, g) => Math.max(m, g[rank.key] || 0), 1);
  $(kind + "-count").textContent = rows.length.toLocaleString();
  const list = $(kind);
  const fragment = document.createDocumentFragment();
  // Sort all loaded rows, but only build DOM rows as users request them.
  const limit = Number(list.dataset.limit || 100);
  for (const g of rows.slice(0, limit)) {
    const card = el("article", null, "line");
    card.tabIndex = 0;
    card.dataset.key = g.id;
    const name = el("div", null, "row-name");
    const emblem = el("span", null, "card-icon");
    emblem.append(icon(kind));
    const text = el("div");
    const title = el(kind === "crawls" ? "a" : "strong", g.name);
    if (kind === "crawls") title.href = "../crawls/crawl/" + g.id + "/change/";
    title.title = title.textContent;
    text.append(title);
    const info = [];
    if (kind === "crawls") info.push("#" + g.id.slice(-8));
    if (kind !== "sites") info.push(g.snapshots + (g.snapshots === 1 ? " snap" : " snaps"));
    if (kind === "crawls" && g.time) info.push(duration(g.time));
    if (kind === "plugins" && !keys.includes("bandwidth") && g.bandwidth) info.push("↓ " + bytes(g.bandwidth));
    if (info.length) text.append(el("small", info.join(" · ")));
    name.append(emblem, text);
    card.append(name);
    for (const key of keys.slice(1)) {
      const n = g[key];
      const cell = el("span", format(key, n), "value");
      cell.title = labels[key];
      cell.dataset.value = n ?? "";
      if (key === rank.key && n != null) {
        cell.classList.add("ranked");
        cell.style.setProperty("--share", 100 * n / max + "%");
      }
      card.append(cell);
    }
    if (kind === "sites") card.append(editLink(g));
    card.onclick = e => { if (!e.target.closest("a")) details(kind, g); };
    card.onkeydown = e => { if (e.target === card && e.key === "Enter") details(kind, g); };
    fragment.append(card);
  }
  if (rows.length > limit) {
    const more = el("button", "Show more " + kind);
    more.onclick = () => {
      list.dataset.limit = limit + 100;
      render(kind);
    };
    fragment.append(more);
  }
  list.replaceChildren(fragment);
}

function chart() {
  if (!events) {
    for (const out of $("metrics").querySelectorAll("output")) out.textContent = "—";
    return;
  }
  const now = Date.now() / 1000;
  const start = rangeSeconds ? now - rangeSeconds : events.reduce((min, { stamp }) => stamp ? Math.min(min, stamp) : min, now - 60);
  // Align with the UTC buckets produced by the history query.
  const width = Math.max(60, (now - start) / 96);
  const first = Math.floor(start / width);
  const bins = Array(Math.floor(now / width) - first + 1).fill(0);
  const totals = { bytes: 0, disk: 0, hits: 0, snapshots: 0 };
  for (const event of events) {
    for (const key in totals) totals[key] += event[key] || 0;
    if (event.stamp) bins[Math.min(bins.length - 1, Math.max(0, Math.floor(event.stamp / width) - first))] += event[chartKey] || 0;
  }
  const panel = $("traffic-chart"),
    max = Math.max(3, ...bins);
  const tick = n => format(chartKey, chartKey === "bytes" || chartKey === "disk" ? n : Math.round(n));
  const dates = new Intl.DateTimeFormat(undefined, now - start > 86400
    ? { month: "short", day: "numeric" }
    : { hour: "2-digit", minute: "2-digit", hour12: false });
  const graph = panel.querySelector("svg"), tip = panel.querySelector(".tip");
  const line = bins.map((n, i) => `L${(1000 * (i + 0.5)) / bins.length} ${100 - (96 * n) / max}`).join(" ");
  graph.firstElementChild.setAttribute("d", "M0 100 " + line + " L1000 100");
  panel.dataset.metric = chartKey;
  tip.hidden = true;
  panel.replaceChildren(graph, tip);
  for (let i = 0; i <= 3; i++) {
    const label = el("span", tick((max * i) / 3), "axis");
    label.style.bottom = (96 * i) / 3 + "%";
    panel.append(label);
  }
  for (let i = 0; i <= 6; i++) {
    const label = el("span", dates.format(1000 * (start + ((now - start) * i) / 6)), "tick");
    label.style.left = (i * 100) / 6 + "%";
    panel.append(label);
  }
  panel.onpointermove = (e) => {
    const bounds = panel.getBoundingClientRect();
    const i = Math.min(
      bins.length - 1,
      Math.max(0, Math.floor(((e.clientX - bounds.left) / bounds.width) * bins.length))
    );
    tip.hidden = false;
    tip.textContent = new Date((first + i) * width * 1000).toLocaleString() + " · " + tick(bins[i]);
    tip.style.left =
      Math.max(0, Math.min(bounds.width - tip.offsetWidth, e.clientX - bounds.left + 8)) + "px";
  };
  panel.onpointerleave = () => (tip.hidden = true);
  for (const [key, n] of Object.entries(totals)) {
    const out = $("total-" + key);
    out.textContent = format(key, n);
    out.dataset.value = n;
  }
  graph.setAttribute("aria-label", $("total-" + chartKey).parentNode.textContent + " · " + rangeLabel);
}
function live(data) {
  const devices = $("interfaces");
  devices.replaceChildren();
  let total = 0;
  for (const device of data.interfaces) {
    const prior = previous?.interfaces.find(item => item.id === device.id);
    const delta = data.time - previous?.time;
    const rate = prior && delta > 0 ? Math.max(0, device.rx - prior.rx) / delta : 0;
    total += rate;
    const row = el("div", null, "pair");
    row.append(el("strong", device.id), el("span", device.local), el("b", bytes(rate) + "/s"));
    row.title = [device.public, "↓ " + bytes(device.rx), "↑ " + bytes(device.tx)].filter(Boolean).join(" · ");
    devices.append(row);
  }
  $("total-rate").textContent = bytes(total) + "/s";
  if (data.storage?.upload && $("upload-rate")) {
    $("upload-rate").textContent = transferRate(data.storage.upload);
    $("total-rate").textContent += " · Storage " + transferRate(data.storage.download);
  }
  $("interfaces-count").textContent = data.interfaces.length;
  $("process-count").textContent = data.processes.length;
  for (const kind of ["crawls", "plugins"]) {
    // Update only live rows. A long range can include thousands of crawls.
    for (const [plugin, crawl] of previous?.processes || []) group(kind, kind === "plugins" ? plugin : crawl).cpu = null;
    for (const [plugin, crawl, cpu] of data.processes) {
      const g = group(kind, kind === "plugins" ? plugin : crawl);
      g.cpu = (g.cpu || 0) + cpu;
    }
    if (ranks[kind].key === "cpu" || data.processes.length !== (previous?.processes.length || 0)) render(kind);
  }
  previous = data;
}

function poll(read) {
  // Schedule from completion so a slow server never builds a request backlog.
  async function tick() {
    try {
      if (!document.hidden && root.getClientRects().length) await read();
    } finally {
      setTimeout(tick, 2000);
    }
  }
  tick();
}
async function historyForRange() {
  $("history-status").textContent = "Loading history…";
  chart();
  try {
    // Disk and transfer share one snapshot scan. Plugin totals can render
    // independently while the database groups per-host files.
    await Promise.all(["plugins", "transfers"].map(async source => {
      const result = await data(source);
      for (const [kind, rows] of Object.entries(result)) {
        if (kind === "events") {
          events = Object.entries(rows).map(([time, row]) => ({ stamp: Number(time), ...row }));
          chart();
        } else {
          for (const [id, row] of Object.entries(rows)) Object.assign(group(kind, id), row);
          render(kind);
        }
      }
    }));
    $("history-status").textContent = "";
  } catch (error) {
    $("history-status").textContent = "History incomplete";
    console.error(error);
  }
}
async function refresh() {
  const connection = $("connection");
  try {
    live(await data("downloads"));
    connection.ariaLabel = "Connected";
  } catch (error) {
    connection.ariaLabel = "Disconnected";
    console.error(error);
  }
  connection.classList.toggle("error", connection.ariaLabel === "Disconnected");
}
function dashboard() {
  for (const kind of Object.keys(columns)) {
    const select = $(kind + "-sort");
    if (select) select.onchange = () => {
      ranks[kind] = { key: select.value, direction: select.value === "name" ? 1 : -1 };
      render(kind);
    };
    const panel = $(kind).closest(".panel");
    panel.querySelector(".expand").onclick = (e) => {
      const expanded = panel.classList.toggle("expanded");
      e.currentTarget.setAttribute("aria-pressed", expanded);
      e.currentTarget.ariaLabel = (expanded ? "Restore " : "Expand ") + kind;
      for (const other of root.querySelectorAll(".column")) other.hidden = expanded && other !== panel;
    };
  }
  $("detail").querySelector("button").onclick = () => $("detail").close();
  $("site-search").oninput = () => render("sites");
  for (const button of $("metrics").children) {
    button.setAttribute("aria-pressed", button.dataset.metric === chartKey);
    button.onclick = () => {
      chartKey = button.dataset.metric;
      for (const other of $("metrics").children) other.setAttribute("aria-pressed", other === button);
      const url = new URL(location.href);
      url.searchParams.set("metric", chartKey);
      history.replaceState(null, "", url);
      for (const a of root.querySelectorAll(".range-bar a")) a.href = "?range=" + a.dataset.range + "&metric=" + chartKey;
      chart();
    };
  }
  historyForRange();
  poll(refresh);
}
function limitsEditor(form, field) {
  const saved = field ? JSON.parse(field.value || field.placeholder || "{}") : {};
  // The Machine form must submit just its schema field. Keep controls
  // associated for native validation without posting one key per cell.
  for (const container of [form, $("new-rule").content]) {
    for (const input of container.querySelectorAll(".limit-rule input[name]")) {
      input.dataset.scope = input.name;
      if (field) input.removeAttribute("name");
    }
  }
  const rules = $("rules"),
    defaults = rules.querySelector(".default");
  const name = (row) => row.querySelector("[data-scope=domain]").value.trim().toLowerCase().replace(/\.$/, "");
  const inputs = (row) => [...row.querySelectorAll("input[type=number]")];
  const hasValues = (row) => inputs(row).some((i) => i.value !== "");
  const observed = (row) => row.hasAttribute("data-observed") && !hasValues(row);
  let peaks = new Map();
  const transfer = [...form.querySelectorAll(".storage .limit-rule:not(.headings)")];
  let onlyOverrides = false;
  const defaultsByScope = new Map([...form.querySelectorAll(".default input")].map(i => [i.dataset.scope, i]));
  function update(row) {
    const id = row.dataset.destination || name(row);
    const values = peaks.get(id);
    for (const [i, input] of inputs(row).entries()) {
      const n = row.classList.contains("default") ? 0 : Number(defaultsByScope.get(input.dataset.scope).value);
      input.placeholder = n ? n.toLocaleString() : "∞";
      if (row.dataset.destination) continue;
      const pair = input.parentElement;
      const output = pair.querySelector(".peak");
      const peak = values?.[i];
      const limit = input.value === "" ? n : Number(input.value);
      output.textContent = peak?.toLocaleString() ?? "—";
      output.classList.toggle("measured", peak != null);
      output.classList.toggle("exceeded", limit > 0 && peak > limit);
      output.ariaLabel = "Peak " + input.ariaLabel;
      const metered = peak != null && limit > 0;
      pair.classList.toggle("metered", metered);
      if (metered) pair.style.setProperty("--used", Math.min(100, 100 * peak / limit) + "%");
      pair.title = metered ? Math.round(100 * peak / limit) + "% of limit" : "";
    }
    const remove = row.querySelector(".remove-rule");
    if (remove) remove.hidden = observed(row);
  }
  function addRow(id, readOnly = true) {
    const row = $("new-rule").content.firstElementChild.cloneNode(true);
    const domain = row.querySelector("[data-scope=domain]");
    domain.value = id;
    if (id) {
      if (readOnly) row.dataset.observed = "";
      domain.readOnly = readOnly;
      for (const field of inputs(row)) field.ariaLabel += " for " + id;
      rules.append(row);
    } else defaults.after(row);
    update(row);
    return row;
  }
  function filter(start = 0) {
    // Keep edits in the form. Thousands of unedited domains would otherwise
    // leave four live number inputs each, even after changing the filter.
    for (const row of rules.querySelectorAll("[data-observed]")) {
      if (!hasValues(row) && !row.matches(":focus-within")) row.remove();
    }
    const query = $("domain-search").value.trim().toLowerCase();
    const pinned = new Set();
    for (const row of rules.children) {
      const id = name(row);
      row.hidden = row !== defaults && (!id.includes(query) || (onlyOverrides && !hasValues(row)));
      if (!row.hidden && row !== defaults) pinned.add(id);
    }
    // Page by observation order so editing a limit cannot shift the next page.
    const matches = onlyOverrides ? [] : [...peaks.keys()].filter(id => id.includes(query));
    const page = matches.slice(start, start + 100);
    for (const id of page) if (!pinned.has(id)) addRow(id);
    $("domain-count").textContent = new Set([...pinned, ...matches]).size.toLocaleString();
    $("domain-pages").hidden = matches.length <= 100;
    $("domain-page").textContent = `${start + 1}–${start + page.length} of ${matches.length.toLocaleString()}`;
    $("previous-domains").disabled = !start;
    $("next-domains").disabled = start + page.length >= matches.length;
    $("previous-domains").onclick = () => filter(start - 100);
    $("next-domains").onclick = () => filter(start + 100);
    $("all-domains").setAttribute("aria-pressed", !onlyOverrides);
    $("overrides").setAttribute("aria-pressed", onlyOverrides);
  }
  async function readStarts() {
    const status = $("peak-status");
    status.hidden = false;
    status.textContent = "Loading history…";
    try {
      const starts = Object.entries(await data("starts"));
      peaks = new Map(starts.sort(([, a], [, b]) => b[0] - a[0] || b[1] - a[1]));
      for (const row of rules.children) update(row);
      filter();
      status.hidden = true;
    } catch (error) {
      status.textContent = "History incomplete.";
      console.error(error);
    }
  }
  function dirty() {
    $("save-status").textContent = "Unsaved changes";
    if (!field) return;
    const limits = Object.create(null);
    for (const row of [...rules.children, ...transfer]) {
      const domain = row.dataset.destination || name(row);
      if (!domain) continue;
      const rule = limits[domain] ||= {};
      for (const input of inputs(row)) {
        if (input.value !== "") rule[input.dataset.scope] = Number(input.value);
      }
      // Editing request limits must preserve disconnected storage destinations.
      if (!transfer.some(r => r.dataset.destination === domain)) for (const scope of ["download:machine", "upload:machine"]) {
        if (saved[domain]?.[scope] != null) rule[scope] = saved[domain][scope];
      }
      if (!Object.keys(rule).length && domain !== "*") delete limits[domain];
    }
    limits["*"][inputs(defaults)[0].dataset.scope] ??= 0;
    field.value = JSON.stringify(limits);
    field.dispatchEvent(new Event("input", { bubbles: true }));
  }
  function unfilter() {
    onlyOverrides = false;
    $("domain-search").value = "";
    filter();
  }
  $("add-domain").onclick = () => {
    const row = addRow("");
    unfilter();
    row.querySelector("input").focus();
    dirty();
  };
  $("domain-search").oninput = () => filter();
  $("domain-search").onkeydown = (e) => { if (e.key === "Enter") e.preventDefault(); };
  $("overrides").onclick = $("all-domains").onclick = (e) => {
    onlyOverrides = e.currentTarget === $("overrides");
    filter();
  };
  rules.onclick = (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    const row = b.closest(".limit-rule");
    row.remove();
    dirty();
    filter();
  };
  form.addEventListener("input", (e) => {
    const row = e.target.closest(".limit-rule");
    if (!row) return;
    dirty();
    if (row.classList.contains("default")) [...rules.children, ...transfer].forEach(update);
    else update(row);
  });
  form.addEventListener("invalid", unfilter, true);
  form.closest("form").addEventListener("submit", (e) => {
    const names = new Map();
    for (const row of rules.children) {
      const id = name(row);
      if (observed(row)) continue;
      const domain = row.querySelector("[data-scope=domain]");
      if (!id || names.has(id) || (domain.type === "text" && /[\s/@?#]/.test(id))) {
        e.preventDefault();
        unfilter();
        // Either duplicate can be corrected or removed. A persistent error
        // on the other input would prevent the next submit from reaching us.
        const input = domain.readOnly || domain.type === "hidden" ? names.get(id) : domain;
        input.setCustomValidity("Enter a unique domain.");
        input.reportValidity();
        input.setCustomValidity("");
        return;
      }
      names.set(id, domain);
    }
    if (field) return;
    // Keep the payload proportional to edited rules even after Show more.
    for (const row of rules.querySelectorAll("[data-observed]")) if (!hasValues(row)) row.remove();
  });
  if (field) {
    const known = new Set([...rules.children].map(name));
    for (const id of Object.keys(saved)) if (!known.has(id)) addRow(id, false);
    for (const row of [...rules.children, ...transfer]) {
      const rule = saved[row.dataset.destination || name(row)];
      for (const input of inputs(row)) input.value = rule?.[input.dataset.scope] ?? "";
    }
  }
  [...rules.children, ...transfer].forEach(update);
  filter();
  readStarts().finally(() => rules.setAttribute("aria-busy", "false"));
  form.querySelector("[autofocus]")?.select();
  const outputs = form.querySelectorAll("output[data-direction]");
  if (outputs.length) poll(async () => {
    try {
      const storage = await data("storage");
      for (const output of outputs) {
        const { rate } = storage[output.dataset.direction];
        output.value = "Live " + transferRate({ rate });
      }
    } catch {
      for (const output of outputs) output.value = "—";
    }
  });
}
const field = root.closest(".plugin-config-control")?.querySelector("textarea.plugin-config-input");
if (field) {
  // Only the fragment is fetched. Saving belongs to the parent Machine form.
  const response = await fetch(root.dataset.index + "?tab=limits&embedded=1");
  if (!response.ok || response.redirected) throw new Error(response.status);
  root.innerHTML = await response.text();
  field.hidden = true;
}
for (const node of root.querySelectorAll("[data-icon]")) node.replaceWith(icon(node.dataset.icon));
if ($("dashboard")) dashboard();
else limitsEditor($("domain-limits"), field);
