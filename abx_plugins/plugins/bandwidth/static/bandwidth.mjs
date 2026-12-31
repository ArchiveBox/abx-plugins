const root = document.getElementById("bandwidth-ui");
const $ = (id) => root.querySelector(`#${id}`);
const processes = new Map(),
  previousProcesses = new Map(),
  crawls = new Map(),
  plugins = new Map(),
  interfaces = new Map(),
  sites = new Map();
let range = root.dataset.range;
let rangeSeconds = Number(root.dataset.rangeSeconds);
let rangeLabel = root.dataset.rangeLabel;
const bucketSeconds = 60;
const historyKey = `archivebox-bandwidth-v3:${root.dataset.monitorKey}`;
const columns = { crawls, plugins, interfaces, sites };
const completed = new Set();
const observed = new Set();
const resultSizes = new Map(),
  resultTimes = new Map(),
  snapshotURLs = new Map();
const histories = [
  ["downloads", root.dataset.historyEnabled],
  ["hits", root.dataset.hitHistoryEnabled],
  ["disk", root.dataset.diskHistoryEnabled],
  ["groups", root.dataset.groupHistoryEnabled],
]
  .filter(([, enabled]) => enabled === "true")
  .map(([source]) => ({
    source,
    cursor: source === "groups" && rangeSeconds ? null : "",
    request: null,
    loadedRange: 0,
  }));
const nearbyCards = new WeakSet();
const cardData = new WeakMap();
const cardObserver = new IntersectionObserver(
  (entries) => {
    for (const { target, isIntersecting } of entries) {
      if (isIntersecting && cardData.has(target)) {
        nearbyCards.add(target);
        renderRow(target, ...cardData.get(target));
      } else {
        nearbyCards.delete(target);
      }
    }
  },
  { rootMargin: "250px" }
);
let savedAt = 0;
let oldest = Date.now() / 1000;
let cursor = "",
  previous = null,
  busy = false,
  totalRate = 0;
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
const short = (id) => id.slice(-8);
const background = (p) => /\.bg(?:\.|$)/.test(p.hook);
function el(tag, text, className) {
  const n = document.createElement(tag);
  if (text != null) n.textContent = text;
  if (className) n.className = className;
  return n;
}
function group(map, id) {
  if (!map.has(id)) {
    map.set(id, {
      id,
      disk: 0,
      cpu: 0,
      fg: 0,
      active: 0,
      cpuLive: 0,
      cpuSamples: 0,
      ram: 0,
      ramSamples: 0,
      peak: 0,
      last: 0,
      seconds: new Map(),
      minutes: new Map(),
      buckets: new Map(),
      snapshots: new Map(),
      activity: new Map(),
      measured: false,
      rate: 0,
      history: [],
    });
  }
  return map.get(id);
}
function emptyBucket() {
  return { bytes: 0, measured: false, hits: 0, observations: 0, rtt: null };
}
function appendBucket(bucket, amount) {
  bucket.bytes += amount.bytes ?? 0;
  bucket.measured ||= amount.measured ?? amount.bytes > 0;
  bucket.hits += amount.hits ?? 0;
  bucket.observations += amount.observations ?? 0;
  if (amount.rtt != null) bucket.rtt = Math.min(bucket.rtt ?? Infinity, amount.rtt);
}
function addTraffic(group, now, amount, seconds = 0) {
  group.measured ||= amount.measured ?? amount.bytes > 0;
  if (seconds > 0) group.rate = amount.bytes / seconds;
  group.peak = Math.max(group.peak, group.rate);
  if (!amount.measured && !amount.bytes && !amount.hits && !amount.observations && amount.rtt == null) return;
  oldest = Math.min(oldest, now);
  const age = Date.now() / 1000 - now;
  for (const [buckets, period] of [
    [group.buckets, bucketSeconds],
    ...(age < 3600 ? [[group.minutes, 60]] : []),
    ...(age < 60 ? [[group.seconds, 1]] : []),
  ]) {
    const key = Math.floor(now / period);
    if (!buckets.has(key)) buckets.set(key, emptyBucket());
    appendBucket(buckets.get(key), amount);
  }
}
function trafficWindows(group, now) {
  const recent = emptyBucket(),
    hour = emptyBucket(),
    selected = emptyBucket();
  for (const [second, amount] of group.seconds) {
    if (now - second >= 60) group.seconds.delete(second);
    else appendBucket(recent, amount);
  }
  const minute = Math.floor(now / 60);
  for (const [time, amount] of group.minutes) {
    const age = minute - time;
    if (age >= 60) group.minutes.delete(time);
    else appendBucket(hour, amount);
  }
  for (const [time, amount] of group.buckets) {
    if (!rangeSeconds || (time + 1) * bucketSeconds > now - rangeSeconds) appendBucket(selected, amount);
  }
  return [recent, hour, selected];
}
function restoreHistory() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(historyKey) || "{}");
    const now = Date.now() / 1000;
    oldest = saved.oldest ?? oldest;
    for (const id of saved.completed || []) completed.add(id);
    for (const id of saved.observed || []) observed.add(id);
    for (const [kind, map] of Object.entries(columns)) {
      for (const { id, seconds, minutes, buckets, hostnames, ...meta } of saved[kind] || []) {
        const g = group(map, id);
        Object.assign(g, meta, {
          seconds: new Map(seconds),
          minutes: new Map(minutes),
          buckets: new Map(buckets),
          hostnames: new Set(hostnames),
        });
        trafficWindows(g, now);
        if (!g.buckets.size) map.delete(id);
      }
    }
  } catch {
    // The dashboard also works when storage is unavailable.
  }
}
function saveHistory() {
  try {
    const saved = { oldest, completed: [...completed], observed: [...observed] };
    for (const [kind, map] of Object.entries(columns)) {
      saved[kind] = [...map.values()]
        .filter((g) => g.buckets.size)
        .map(
          ({ id, label, href, favicon, seconds, minutes, buckets, hostnames, peak, last, local, wan }) => ({
            id,
            label,
            href,
            favicon,
            peak,
            last,
            local,
            wan,
            seconds: [...seconds],
            minutes: [...minutes],
            buckets: [...buckets],
            hostnames: [...(hostnames || [])],
          })
        );
    }
    sessionStorage.setItem(historyKey, JSON.stringify(saved));
  } catch {
    // Storage limits do not affect live measurements.
  }
}
function ifaceFor(flow, process) {
  if (!flow.interface) return null;
  const nic = group(interfaces, flow.interface);
  nic.local = flow.local;
  nic.wan = flow.interface === process.interface && flow.local === process.local_ip ? process.wan_ip : "";
  return nic;
}
function workGroups(process) {
  const groups = [group(plugins, process.name)];
  if (process.crawl) {
    const crawl = group(crawls, process.crawl);
    crawl.label ||= process.crawl_label;
    crawl.href = `../crawls/crawl/${process.crawl}/change/`;
    groups.push(crawl);
  }
  return groups;
}
// Live polls and historical pages overlap. Apply only changes to each
// result so a running hook finishing during pagination isn't counted twice.
function recordResult(groups, id, stamp, { size, snapshot, elapsed, cpu = 0 }) {
  const minute = Math.floor(stamp / bucketSeconds);
  if (stamp) oldest = Math.min(oldest, stamp);
  const diskDelta = size == null ? 0 : size - (resultSizes.get(id) || 0);
  if (size != null && (size || resultSizes.has(id))) resultSizes.set(id, size);
  const last = resultTimes.get(id) || 0;
  const delta = Math.max(0, (elapsed || 0) - last);
  if (delta) resultTimes.set(id, elapsed);
  for (const g of groups) {
    g.last = Math.max(g.last, stamp);
    if (snapshot) g.snapshots.set(snapshot, Math.max(stamp, g.snapshots.get(snapshot) || 0));
    if (!g.activity.has(minute)) g.activity.set(minute, { disk: 0, time: 0, cpu: 0 });
    const bucket = g.activity.get(minute);
    bucket.disk += diskDelta;
    bucket.time += delta;
    bucket.cpu += cpu;
  }
}
function ingestSizes(data) {
  for (const [id, url] of Object.entries(data.snapshots)) snapshotURLs.set(id, url);
  for (const [id, [label, source]] of Object.entries(data.labels)) {
    const crawl = group(crawls, id);
    crawl.label = label;
    if (URL.canParse(source) && /^https?:/.test(source)) {
      const url = new URL(source);
      crawl.source = url.host + url.pathname;
    }
  }
  for (const [id, stamp, crawl, name, size] of data.sizes) {
    recordResult(workGroups({ crawl, name }), id, stamp, { size });
  }
  for (const [id, stamp, crawl, name, snapshot, elapsed] of data.activity) {
    recordResult(workGroups({ crawl, name }), id, stamp, { snapshot, elapsed });
  }
}
function ingestGroups(data) {
  for (const [id, label] of data.crawls) {
    const crawl = group(crawls, id);
    crawl.label ||= label;
    crawl.href = `../crawls/crawl/${id}/change/`;
    crawl.hasHistory = true;
  }
  for (const name of data.plugins) group(plugins, name).hasHistory = true;
  for (const [name, { local, wan }] of Object.entries(data.interfaces)) {
    const nic = group(interfaces, name);
    nic.local ||= local;
    nic.wan ||= wan;
    nic.hasHistory = true;
  }
}
function ingestDownloads(data, owners) {
  for (const report of data.downloads || []) {
    const owner = owners.get(report.process);
    if (!owner || completed.has(report.process)) continue;
    completed.add(report.process);
    const groups = workGroups(owner);
    if (owner.interface) {
      const nic = ifaceFor({ interface: owner.interface, local: owner.local_ip }, owner);
      groups.push(nic);
    }
    for (const entry of report.entries) {
      const site = group(sites, entry.site);
      site.href ||= entry.site_url;
      site.favicon ||= data.favicons?.[entry.site];
      site.hostnames ||= new Set();
      if (site.hostnames.size < 12) site.hostnames.add(entry.hostname);
      const amount = { bytes: entry.bytes, hits: entry.hits, measured: true };
      for (const g of [site, ...groups]) {
        g.last = Math.max(g.last, report.time);
        addTraffic(g, report.time, amount);
      }
    }
  }
}
function ingestObservations(data) {
  for (const row of data.observations) {
    const key = `${row.snapshot}/${row.site}`;
    if (observed.has(key)) continue;
    observed.add(key);
    const site = group(sites, row.site);
    site.href ||= row.site_url;
    site.hostnames ||= new Set();
    if (site.hostnames.size < 12) site.hostnames.add(row.hostname);
    addTraffic(site, row.time, { observations: 1 });
  }
}
function transferRate({ rate, limit }) {
  const value = (rate / 1024).toLocaleString(undefined, { maximumFractionDigits: 1 });
  return value + (limit ? " / " + limit.toLocaleString() : "") + " KiB/s";
}
function ingest(data) {
  if (previous && data.time <= previous.time) return;
  const now = data.time,
    delta = previous ? now - previous.time : 0,
    present = new Set();
  for (const site of sites.values()) site.limits = null;
  for (const limit of data.limits || []) {
    const site = group(sites, limit.domain);
    (site.limits ||= []).push(limit);
  }
  for (const row of data.processes) {
    const old = previousProcesses.get(row.id),
      fg = !background(row);
    const p = { ...processes.get(row.id), ...row };
    // Keep the last observed cumulative CPU value after the OS process exits.
    if (row.cpu == null && old?.cpu != null) p.cpu = old.cpu;
    const elapsed = row.started ? Math.max(0, (row.ended || now) - row.started) : 0;
    const cpuDelta = fg ? Math.max(0, (p.cpu || 0) - (old?.cpu || 0)) : 0;

    p.cpuPercent =
      fg && old?.cpu != null && row.cpu != null && delta > 0
        ? Math.max(0, ((row.cpu - old.cpu) / delta) * 100)
        : null;
    recordResult(workGroups(p), p.result || p.id, p.result_start ?? p.started ?? now, {
      size: p.disk,
      snapshot: p.snapshot,
      elapsed: fg ? elapsed : 0,
      cpu: cpuDelta,
    });
    previousProcesses.set(row.id, { cpu: p.cpu });
    if (p.status === "running" || now - (p.ended || 0) < 45) {
      processes.set(p.id, p);
      present.add(p.id);
    }
  }
  for (const [id, p] of processes) {
    if (!present.has(id) && p.status === "running") {
      p.status = "exited";
      p.ended = now;
    }
    if (p.status === "exited" && now - (p.ended || 0) > 45) processes.delete(id);
  }
  while (processes.size > 256) processes.delete(processes.keys().next().value);
  while (previousProcesses.size > 8192) previousProcesses.delete(previousProcesses.keys().next().value);
  for (const map of [plugins, crawls, interfaces, sites])
    for (const g of map.values()) {
      g.active = 0;
      g.cpuLive = 0;
      g.cpuSamples = 0;
      g.ram = 0;
      g.ramSamples = 0;
    }
  for (const p of processes.values())
    if (p.status === "running") {
      for (const g of workGroups(p)) {
        g.active++;
        g.last = now;
        if (p.cpuPercent != null) {
          g.cpuLive += p.cpuPercent;
          g.cpuSamples++;
        }
        if (p.rss != null) {
          g.ram += p.rss;
          g.ramSamples++;
        }
      }
    }
  const previousFlows = new Map(previous?.flows.map((flow) => [flow.id, flow]));
  const owners = new Map(data.processes.map((process) => [process.id, process]));
  const amounts = new Map();
  const liveRates = new Map();
  let liveBytes = 0;
  for (const flow of data.flows) {
    const owner = owners.get(flow.process);
    if (!owner) continue;
    const site = group(sites, flow.site || "");
    site.last = now;
    site.active++;
    site.href ||= flow.site_url;
    site.favicon ||= data.favicons?.[flow.site];
    const nic = ifaceFor(flow, owner);
    if (nic) {
      nic.active++;
      nic.last = now;
    }
    if (delta <= 0) continue;
    const old = previousFlows.get(flow.id);
    const bytes = old ? Math.max(0, flow.rx - old.rx) : 0;
    const amount = {
      bytes: owner.reports_downloads ? 0 : bytes,
      measured: Boolean(old && !owner.reports_downloads),
      hits: !owner.reports_downloads && flow.site && (!old || !old.site) ? 1 : 0,
      rtt: Number.isFinite(flow.rtt) && flow.rtt > 0 ? flow.rtt : null,
    };
    const related = [site, ...workGroups(owner)];
    if (nic) related.push(nic);
    for (const g of related) {
      liveRates.set(g, (liveRates.get(g) || 0) + bytes / delta);
      if (!amounts.has(g)) amounts.set(g, emptyBucket());
      appendBucket(amounts.get(g), amount);
    }
    liveBytes += bytes;
  }
  for (const map of [plugins, crawls, sites, interfaces]) for (const g of map.values()) g.rate = 0;
  for (const [g, amount] of amounts) addTraffic(g, now, amount, delta);
  for (const [g, rate] of liveRates) {
    g.rate = rate;
    g.peak = Math.max(g.peak, rate);
  }
  if (data.storage) {
    const storage = data.storage;
    const site = group(sites, storage.domain);
    site.storage = storage;
    if ($("upload-rate")) $("upload-rate").textContent = bytes(storage.upload.rate) + "/s";
    // Storage runs outside capture hooks. Add only bytes transferred between
    // polls so the first page load never imports an older session's totals.
    if (previous?.storage?.domain === storage.domain) {
      const change = (key) => Math.max(0, storage[key].bytes - previous.storage[key].bytes);
      addTraffic(site, now, { bytes: change("download") + change("upload"), measured: true });
      liveBytes += change("download");
    }
  }
  ingestDownloads(data, owners);
  totalRate = delta > 0 ? liveBytes / delta : 0;

  const counters = new Map(data.interfaces.map((counter) => [counter.id, counter]));
  const previousCounters = new Map(previous?.interfaces.map((counter) => [counter.id, counter]));
  for (const g of interfaces.values()) {
    g.tx = 0;
    const current = counters.get(g.id);
    const old = previousCounters.get(g.id);
    if (!current || !old || delta <= 0) continue;
    const tx = Math.max(0, current.tx - old.tx);
    g.tx = tx / delta;
  }
  for (const map of [plugins, crawls, interfaces, sites]) {
    for (const group of map.values()) {
      if (!group.measured) continue;
      group.history.push(group.rate);
      if (group.history.length > 30) group.history.shift();
    }
  }
  previous = data;
  cursor = data.cursor || cursor;
  render();
  if (now - savedAt >= 30) {
    saveHistory();
    savedAt = now;
  }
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
  cpu: "M7 7h10v10H7zM10 3v4m4-4v4m-4 10v4m4-4v4M3 10h4m-4 4h4m10-4h4m-4 4h4",
  disk: "M5 4h14l2 12v4H3v-4zM3 16h18m-5 2h2",
  memory: "M3 7h18v10H3zM7 10v3m5-3v3m5-3v3M7 17v3m5-3v3m5-3v3",
  snapshots: "M7 3h12v14H7zM4 7v13h12M10 7h6m-6 4h6",
  pulse: "M2 12h5l3-7 4 14 3-7h5",
  peak: "M3 19 10 7l4 6 3-4 4 10z",
  receive: "M12 4v11m-4-4 4 4 4-4M5 18v2h14v-2",
  send: "M12 15V4m-4 4 4-4 4 4M5 18v2h14v-2",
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
function metric(label, value) {
  const item = el("div", null, "metric");
  item.append(el("dt", label), el("dd", value));
  item.title = label;
  return item;
}
function chip(symbol, label, value) {
  const item = el("span", null, "metric-chip");
  item.title = label;
  item.append(icon(symbol), el("span", value));
  return item;
}
function sparkline(history) {
  if (history.length < 2) return null;
  const max = Math.max(...history);
  if (!max) return null;
  const chart = svg("svg");
  chart.classList.add("sparkline");
  chart.setAttribute("viewBox", "0 0 72 28");
  chart.setAttribute("role", "img");
  chart.setAttribute("aria-label", "Recent traffic rate");
  const bars = svg("path");
  const step = 72 / history.length;
  bars.setAttribute(
    "d",
    history
      .map((rate, i) => {
        const height = Math.max(1, (27 * rate) / max);
        return `M${i * step} 28v-${height}h${step * 0.7}v${height}z`;
      })
      .join("")
  );
  chart.append(bars);
  return chart;
}
function historyBins(g, now) {
  const bins = Array.from({ length: 96 }, () => 0);
  const start = rangeSeconds ? now - rangeSeconds : oldest;
  const width = Math.max(1, (now - start) / bins.length);
  for (const [bucket, amount] of g.buckets) {
    if ((bucket + 1) * bucketSeconds <= start) continue;
    const bin = Math.min(bins.length - 1, Math.max(0, Math.floor((bucket * bucketSeconds - start) / width)));
    bins[bin] += amount.bytes;
  }
  return bins;
}
function historyChart(bins, maximum) {
  const panel = el("div", null, "day-chart");
  const plot = svg("svg");
  plot.setAttribute("viewBox", "0 0 96 28");
  plot.setAttribute("preserveAspectRatio", "none");
  plot.setAttribute("role", "img");
  plot.setAttribute("aria-label", `Downloads · ${rangeLabel}`);
  if (maximum) {
    const bars = svg("path");
    bars.setAttribute(
      "d",
      bins
        .map((amount, i) => {
          if (!amount) return "";
          const height = (26 * amount) / maximum;
          return `M${i} 28v-${height}h.85v${height}z`;
        })
        .join("")
    );
    plot.append(bars);
  }
  panel.append(plot);
  return panel;
}
function renderCard(card, g, kind, chartMaximum) {
  const work = kind === "plugins" || kind === "crawls";
  const sort = work && ranks[kind].key;
  const nic = kind === "interfaces";
  const site = kind === "sites";
  card.className = `bandwidth-card ${kind}-card`;

  const header = el("header");
  const name = el(
    g.href ? "a" : "strong",
    kind === "crawls"
      ? g.label || `Crawl #${short(g.id)}`
      : g.hostnames?.size === 1
      ? g.hostnames.values().next().value
      : g.id
  );
  if (g.href) name.href = g.href;
  name.title = name.textContent;
  const emblem = el("span", null, "card-icon");
  if (site && g.favicon) {
    const favicon = el("img");
    favicon.alt = "";
    favicon.src = g.favicon;
    favicon.onerror = () => emblem.replaceChildren(icon(kind));
    emblem.append(favicon);
  } else emblem.append(icon(kind));
  header.append(emblem, name);
  if (site && $("limits-tab")) {
    const edit = editLink(g);
    edit.append(" Edit limit");
    header.append(edit);
  }
  card.replaceChildren(header);
  const stats = site ? el("div", null, "site-stats") : header;
  if (g.active) {
    const label = work ? "running" : g.active === 1 ? "socket" : "sockets";
    stats.append(el("span", `${g.active} ${label}`, "status-badge started"));
  }
  if (site) {
    if (g.rate > 0) {
      const badge = chip("receive", "Live download rate", `${bytes(g.rate)}/s`);
      badge.classList.add("site-rate");
      stats.append(badge);
    }
    if (g.peak > 0)
      stats.append(chip("peak", "Peak download rate", `${Math.round((g.peak * 8) / 1e6) || "<1"} Mbps`));
    const latency = g.windows[2].rtt;
    if (latency != null)
      stats.append(chip("pulse", "Minimum observed RTT", `${Math.round(latency) || "<1"} ms`));
    if (stats.childElementCount) card.append(stats);
    if (g.storage) {
      const row = el("div", null, "site-stats");
      row.append(
        el("strong", "django-storages"),
        chip("receive", "Storage download rate", transferRate(g.storage.download)),
        chip("send", "Storage upload rate", transferRate(g.storage.upload))
      );
      card.append(row);
    }
    for (const { ip, persona, usage } of g.limits || []) {
      const row = el("div", null, "site-stats");
      if (ip) row.append(chip("interfaces", "Public IP", ip));
      if (persona && persona !== "Default") row.append(el("span", persona));
      for (const { scope, count, limit } of usage) {
        const [unit, group] = scope.split(":");
        row.append(
          chip(
            "pulse",
            "Hook starts / request limit",
            `${count} / ${limit || "∞"} per ${unit}${group === "global" ? " global" : ""}`
          )
        );
      }
      const seconds = Math.ceil(Math.max(...usage.map((u) => u.retry)) - Date.now() / 1000);
      if (seconds > 0) row.append(el("span", `Next in ${seconds}s`, "status-badge"));
      card.append(row);
    }
  }

  const traffic = el("div", null, "traffic-strip");
  const metrics = el("dl", null, "traffic-values");
  const averaged = !g.rate && g.windows[0].bytes > 0;
  const rate = averaged ? g.windows[0].bytes / 60 : g.rate;
  // The prominent number should explain the ranking, even on a card
  // without measured traffic. Keep the transfer values alongside it.
  if (sort === "disk") metrics.append(metric("Disk", bytes(g.disk)));
  if (sort === "cpu") metrics.append(metric("Observed foreground CPU", g.cpu ? duration(g.cpu) : "—"));
  if (!site && (g.measured || g.windows[2].measured)) {
    metrics.append(
      metric(averaged ? "1-minute average" : "Download rate", g.measured ? `${bytes(rate)}/s` : "—"),
      metric("Total transferred", g.measured || g.windows[2].bytes ? bytes(g.windows[2].bytes) : "—")
    );
  }
  if (metrics.childElementCount) {
    traffic.append(metrics);
    const chart = sparkline(g.history);
    if (chart) traffic.append(chart);
    card.append(traffic);
  }
  if (site && g.windows[2].bytes) card.append(historyChart(g.bins, chartMaximum));

  const details = el("div", null, "detail-strip");
  if (!site && g.peak > 0)
    details.append(chip("peak", "Peak traffic", `${Math.round((g.peak * 8) / 1e6) || "<1"} Mbps`));
  if (work) {
    if (g.disk && sort !== "disk") details.append(chip("disk", "Disk", bytes(g.disk)));
    if (g.fg) details.append(chip("clock", "Foreground elapsed time", duration(g.fg)));
    if (g.cpu && sort !== "cpu") details.append(chip("cpu", "Observed foreground CPU", duration(g.cpu)));
    if (g.snapshotCount) details.append(chip("snapshots", "Snapshots", g.snapshotCount.toLocaleString()));
    if (g.active && g.cpuSamples && g.cpuLive > 0)
      details.append(chip("cpu", "Average live CPU", `${Math.round(g.cpuLive / g.cpuSamples) || "<1"}%`));
    if (g.active && g.ramSamples && g.ram > 0)
      details.append(chip("memory", "Average live RAM", bytes(g.ram / g.ramSamples)));
  }
  if (nic) {
    if (card !== $("details")) header.append(el("small", "View details ›"));
    if (g.tx) details.append(chip("send", "Upload rate", `${bytes(g.tx)}/s ↑`));
    if (card === $("details") && g.local) details.append(chip("interfaces", "Local IP", g.local));
    if (card === $("details") && g.wan) details.append(chip("sites", "WAN IP", g.wan));
  }
  if (details.childElementCount) card.append(details);

  const windowsToShow = g.windows
    .map((amount, index) => ({ ...amount, index }))
    .filter(
      ({ bytes, hits, measured, observations, index }) =>
        !(range === "1h" && index === 1) &&
        (site ? measured || hits || observations : index < 2 && (bytes || hits))
    );
  if (windowsToShow.length) {
    const windows = el("div", null, site ? "window-tiles" : "window-strip");
    if (!site) windows.append(icon("clock"));
    for (const { bytes: value, hits, measured, observations, index } of windowsToShow) {
      const item = el("span", null, "rate-badge");
      const label = ["1m", "1h", range === "all" ? "All time" : range][index];
      item.title = ["Downloads in the last minute", "Downloads in the last hour", rangeLabel][index];
      item.append(el("b", label));
      if (value || (site && measured)) item.append(el("strong", bytes(value)));
      if (site && hits) {
        const estimate = el("span", `${hits.toLocaleString()} req`, "hit-estimate");
        estimate.title = "Completed downloads and observed connections";
        item.append(estimate);
      }
      if (site && observations) {
        const count = el(
          "span",
          `${observations.toLocaleString()} ${observations === 1 ? "hit" : "hits"}`,
          "hit-estimate"
        );
        count.title = "Captures with a browser response";
        item.append(count);
      }
      windows.append(item);
    }
    card.append(windows);
  }
  if (site && g.hostnames?.size) {
    card.append(el("strong", "Hosts"));
    for (const host of g.hostnames) card.append(el("span", host));
  }
  if (kind === "crawls" && g.snapshotCount) {
    card.append(el("strong", "Snapshots"));
    const since = rangeSeconds ? Date.now() / 1000 - rangeSeconds : 0;
    // Keep the dialog bounded for large crawls. Its heading opens the full crawl.
    let shown = 0;
    for (const [id, t] of g.snapshots) {
      if (t < since) continue;
      if (shown++ === 20) {
        const all = el("a", "Open all snapshots in crawl →");
        all.href = g.href;
        card.append(all);
        break;
      }
      const link = el("a", snapshotURLs.get(id) || id);
      link.href = "../core/snapshot/" + id + "/change/";
      card.append(link);
    }
  }
}

const ranks = {
  crawls: { key: "disk", direction: -1 },
  plugins: { key: "disk", direction: -1 },
  sites: { key: "bandwidth", direction: -1 },
};
const labels = {
  disk: "Disk",
  time: "Time",
  cpu: "CPU",
  snapshots: "Snaps",
  bandwidth: "Transfer",
  hits: "Req.",
  observations: "Hits",
};
let chartKey = "bytes",
  frame,
  detail;
function scheduleRender() {
  // The three history sources can finish pages together. Layout only once
  // per frame, even when the network is faster than rendering.
  if (!frame)
    frame = requestAnimationFrame(() => {
      frame = null;
      render();
    });
}
function value(g, key) {
  const window = g.windows[2];
  switch (key) {
    case "name":
      return g.source || g.label || g.id;
    case "bandwidth":
      return window.measured || window.bytes ? window.bytes : null;
    case "hits":
    case "observations":
      return window[key] || null;
    case "snapshots":
      return g.snapshotCount || null;
    case "time":
      return g.fg || null;
    case "cpu":
      return g.cpu || null;
    default:
      return g.disk;
  }
}
function fields(kind) {
  if (kind === "sites") return ["name", "hits", "observations", "bandwidth"];
  const key = ranks[kind].key;
  const secondary = kind === "plugins" ? "time" : "bandwidth";
  return ["name", key === "name" || key === "disk" ? secondary : key, "disk"];
}
function headers(kind) {
  const rank = ranks[kind];
  const head = $(kind + "-head");
  head.replaceChildren();
  for (const key of fields(kind)) {
    const button = el(
      "button",
      labels[key] || { sites: "Domain", plugins: "Plugin", crawls: "Crawl" }[kind],
      "bare"
    );
    button.title = "Sort by " + button.textContent;
    if (key === rank.key) {
      button.classList.add("selected");
      button.append(rank.direction === -1 ? " ↓" : " ↑");
    }
    button.onclick = () => {
      rank.direction = key === rank.key ? -rank.direction : key === "name" ? 1 : -1;
      rank.key = key;
      if (kind !== "sites") $(kind + "-sort").value = key;
      headers(kind);
      render();
      $(kind).scrollTop = 0;
    };
    head.append(button);
  }
}
function editLink(g) {
  const a = el("a", null, "edit-limit");
  a.href = `?tab=limits&range=${range}&domain=${encodeURIComponent(g.id)}`;
  a.ariaLabel = a.title = `Edit rate limit for ${g.id}`;
  a.append(icon("pencil"));
  return a;
}
function renderRow(card, g, kind, max) {
  if (kind === "interfaces") {
    renderCard(card, g, kind);
    return;
  }
  const site = kind === "sites",
    rank = ranks[kind];
  const name = el("div", null, "row-name");
  const emblem = el("span", null, "card-icon");
  if (site && g.favicon) {
    const img = el("img");
    img.alt = "";
    img.src = g.favicon;
    img.onerror = () => emblem.replaceChildren(icon(kind));
    emblem.append(img);
  } else emblem.append(icon(kind));
  const text = el("div");
  const title = el(
    g.href ? "a" : "strong",
    g.source || g.label || (kind === "crawls" ? "Crawl #" + short(g.id) : g.id)
  );
  if (g.href) title.href = g.href;
  title.title = g.source && g.label ? g.label : title.textContent;
  text.append(title);
  const info = [];
  if (kind === "crawls") info.push("#" + short(g.id));
  if (g.snapshotCount) info.push(g.snapshotCount + (g.snapshotCount === 1 ? " snap" : " snaps"));
  if (kind === "crawls" && g.fg) info.push(duration(g.fg));
  if (kind === "plugins" && g.windows[2].bytes) info.push("↓ " + bytes(g.windows[2].bytes));
  if (g.active) info.push(g.active + (site ? " sockets" : " running"));
  if (g.rate) info.push(bytes(g.rate) + "/s");
  if (g.storage)
    info.push(
      "django-storages · ↓ " + transferRate(g.storage.download) + " ↑ " + transferRate(g.storage.upload)
    );
  for (const limit of g.limits || []) {
    const wait = Math.ceil(Math.max(...limit.usage.map((u) => u.retry)) - Date.now() / 1000);
    if (wait > 0) info.push("Next in " + wait + "s");
  }
  if (info.length) {
    const sub = el("small", info.join(" · "));
    sub.title = sub.textContent;
    text.append(sub);
  } else if (site && g.windows[2].bytes) text.append(historyChart(g.bins, Math.max(...g.bins)));
  name.append(emblem, text);
  card.replaceChildren(name);
  for (const key of fields(kind).slice(1)) {
    const n = value(g, key);
    const formatted =
      n == null
        ? "—"
        : key === "disk" || key === "bandwidth"
        ? bytes(n)
        : key === "time" || key === "cpu"
        ? duration(n)
        : n.toLocaleString();
    const cell = el("span", formatted, "value");
    cell.title = labels[key];
    cell.dataset.value = n ?? "";
    if (key === rank.key && n != null) {
      cell.classList.add("ranked");
      cell.style.setProperty("--share", (100 * n) / max + "%");
    }
    card.append(cell);
  }
  if (site) card.append(editLink(g));
}
function renderGroups(kind, items) {
  const rank = ranks[kind],
    parent = $(kind);
  if (rank)
    items.sort((a, b) => {
      const x = value(a, rank.key),
        y = value(b, rank.key);
      // Missing measurements remain last even when the user reverses order.
      return (
        Number(x == null) - Number(y == null) ||
        rank.direction * (rank.key === "name" ? x.localeCompare(y) : x - y) ||
        a.id.localeCompare(b.id)
      );
    });
  const max = rank && rank.key !== "name" ? items.reduce((n, g) => Math.max(n, value(g, rank.key)), 1) : 1;
  const existing = new Map([...parent.children].map((n) => [n.dataset.key, n]));
  let next = parent.firstElementChild;
  for (const g of items) {
    let card = existing.get(g.id);
    if (!card) {
      card = el("article", null, "line");
      card.dataset.key = g.id;
      card.tabIndex = 0;
      cardObserver.observe(card);
    }
    card.ariaLabel = "Details for " + value(g, "name");
    cardData.set(card, [g, kind, max]);
    if ((nearbyCards.has(card) || !rank) && !card.querySelector(":focus")) renderRow(card, g, kind, max);
    if (card === next) next = next.nextElementSibling;
    else parent.insertBefore(card, next);
    existing.delete(g.id);
  }
  for (const card of existing.values()) {
    cardObserver.unobserve(card);
    card.remove();
  }
  $(kind + "-count").textContent = items.length.toLocaleString();
}
function chart(now, totals, snapshots) {
  const start = rangeSeconds ? now - rangeSeconds : Math.min(oldest, now - 60);
  const bins = Array(Math.max(1, Math.min(96, Math.ceil((now - start) / 60)))).fill(0);
  const width = (now - start) / bins.length;
  const add = (stamp, n) => {
    const index = Math.min(bins.length - 1, Math.max(0, Math.floor((stamp - start) / width)));
    bins[index] += n;
  };
  if (chartKey === "snapshots") {
    for (const t of snapshots.values()) add(t, 1);
  } else {
    const disk = chartKey === "disk";
    // Download records appear in several columns. Sum sites once for traffic
    // and plugins once for saved output, including unlabelled connections.
    for (const g of (disk ? plugins : sites).values())
      for (const [minute, bucket] of disk ? g.activity : g.buckets)
        if ((minute + 1) * 60 > start && minute) add(minute * 60, bucket[chartKey]);
  }
  const panel = $("traffic-chart"),
    max = Math.max(3, ...bins);
  const format = (n) =>
    chartKey === "bytes" || chartKey === "disk" ? bytes(n) : Math.round(n).toLocaleString();
  const date = (t) =>
    new Date(t * 1000).toLocaleString(
      undefined,
      now - start > 86400
        ? { month: "short", day: "numeric" }
        : { hour: "2-digit", minute: "2-digit", hour12: false }
    );
  const graph = svg("svg");
  graph.setAttribute("viewBox", "0 0 1000 100");
  graph.setAttribute("preserveAspectRatio", "none");
  graph.setAttribute("role", "img");
  graph.setAttribute("aria-label", $("total-" + chartKey).parentNode.textContent + " · " + rangeLabel);
  const line = bins.map((n, i) => `L${(1000 * (i + 0.5)) / bins.length} ${100 - (96 * n) / max}`).join(" ");
  const area = svg("path");
  area.setAttribute("d", "M0 100 " + line + " L1000 100Z");
  area.setAttribute("fill", "currentColor");
  area.setAttribute("opacity", ".13");
  const edge = svg("path");
  edge.setAttribute("d", "M0 100 " + line + " L1000 100");
  edge.setAttribute("fill", "none");
  edge.setAttribute("stroke", "currentColor");
  edge.setAttribute("stroke-width", "2");
  edge.setAttribute("vector-effect", "non-scaling-stroke");
  graph.append(area, edge);
  panel.dataset.metric = chartKey;
  const tip = el("span", null, "tip");
  tip.hidden = true;
  panel.replaceChildren(graph, tip);
  for (let i = 0; i <= 3; i++) {
    const label = el("span", format((max * i) / 3), "axis");
    label.style.bottom = (96 * i) / 3 + "%";
    panel.append(label);
  }
  for (let i = 0; i <= 6; i++) {
    const label = el("span", date(start + ((now - start) * i) / 6), "tick");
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
    tip.textContent = new Date((start + i * width) * 1000).toLocaleString() + " · " + format(bins[i]);
    tip.style.left =
      Math.max(0, Math.min(bounds.width - tip.offsetWidth, e.clientX - bounds.left + 8)) + "px";
  };
  panel.onpointerleave = () => (tip.hidden = true);
  for (const [key, n] of Object.entries(totals)) {
    const out = $("total-" + key);
    out.textContent = key === "disk" || key === "bytes" ? bytes(n) : n.toLocaleString();
    out.dataset.value = n;
  }
}
function render() {
  const now = Date.now() / 1000,
    start = rangeSeconds ? now - rangeSeconds : 0;
  const snapshots = new Map(),
    totals = { bytes: 0, disk: 0, hits: 0, snapshots: 0 };
  for (const [kind, map] of Object.entries(columns)) {
    const items = [];
    for (const g of map.values()) {
      g.windows = trafficWindows(g, now);
      const selected = g.windows[2];
      g.disk = g.fg = g.cpu = g.snapshotCount = 0;
      for (const [minute, b] of g.activity) {
        if ((minute + 1) * 60 <= start) continue;
        g.disk += b.disk;
        g.fg += b.time;
        g.cpu += b.cpu;
      }
      for (const [id, t] of g.snapshots)
        if (t >= start) {
          g.snapshotCount++;
          if (kind === "plugins") snapshots.set(id, Math.max(t, snapshots.get(id) || 0));
        }
      if (kind === "plugins") totals.disk += g.disk;
      if (kind === "sites") {
        totals.bytes += selected.bytes;
        totals.hits += selected.hits;
        if (!g.id || !g.id.includes($("site-search").value.toLowerCase())) continue;
        if (selected.bytes) g.bins = historyBins(g, now);
      }
      if (
        (!rangeSeconds && g.hasHistory) ||
        g.active ||
        g.storage ||
        g.limits ||
        g.disk ||
        selected.measured ||
        selected.hits ||
        selected.observations ||
        (["crawls", "plugins"].includes(kind) && g.last >= start)
      )
        items.push(g);
    }
    renderGroups(kind, items);
  }
  totals.snapshots = snapshots.size;
  chart(now, totals, snapshots);
  $("history-status").textContent = histories.some((s) => s.error)
    ? "History incomplete"
    : histories.some((s) => s.cursor != null)
    ? "Loading history…"
    : "";
  $("total-rate").textContent = bytes(totalRate) + "/s";
  $("process-count").textContent = [...processes.values()].filter((p) => p.status === "running").length;
  if (detail && $("detail").open && !$("details").contains(document.activeElement))
    renderCard($("details"), ...detail);
}
function dashboard() {
  for (const kind of Object.keys(columns)) {
    const rank = ranks[kind];
    if (rank) headers(kind);
    const select = $(kind + "-sort");
    if (select)
      select.onchange = () => {
        rank.key = select.value;
        rank.direction = rank.key === "name" ? 1 : -1;
        headers(kind);
        render();
        $(kind).scrollTop = 0;
      };
    const panel = $(kind).closest(".panel");
    if (rank)
      panel.querySelector(".expand").onclick = (e) => {
        const expanded = panel.classList.toggle("expanded");
        e.currentTarget.setAttribute("aria-pressed", expanded);
        e.currentTarget.ariaLabel = (expanded ? "Restore " : "Expand ") + kind;
        for (const other of root.querySelectorAll(".column")) other.hidden = expanded && other !== panel;
      };
    $(kind).onclick = (e) => {
      const card = e.target.closest("article");
      if (!card || e.target.closest("a")) return;
      const g = columns[kind].get(card.dataset.key);
      detail = [g, kind, Math.max(1, ...(g.bins || []))];
      $("detail").querySelector("h2").textContent =
        { sites: "Site", crawls: "Crawl", plugins: "Plugin", interfaces: "Interface" }[kind] + " details";
      renderCard($("details"), ...detail);
      $("detail").showModal();
    };
    $(kind).onkeydown = (e) => {
      if (e.key === "Enter" && e.target.matches("article")) e.target.click();
    };
  }
  $("detail").querySelector("button").onclick = () => $("detail").close();
  $("site-search").oninput = () => {
    render();
    $("sites").scrollTop = 0;
  };
  $("metrics").onclick = (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    chartKey = b.dataset.metric;
    for (const button of $("metrics").children) button.setAttribute("aria-pressed", button === b);
    render();
  };
}
async function loadHistory(stream) {
  if (stream.request || stream.cursor === null || document.hidden) return;
  const controller = new AbortController();
  stream.request = controller;
  try {
    const response = await fetch(
      `data/?${new URLSearchParams({ history: stream.cursor, source: stream.source, range })}`,
      {
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]),
      }
    );
    if (!response.ok) throw new Error(String(response.status));
    const data = await response.json();
    if (stream.request !== controller) return;
    if (stream.source === "hits") ingestObservations(data);
    else if (stream.source === "disk") ingestSizes(data);
    else if (stream.source === "groups") ingestGroups(data);
    else ingestDownloads(data, new Map(data.processes.map((process) => [process.id, process])));
    stream.error = false;
    stream.cursor = data.cursor;
    if (stream.cursor !== null) setTimeout(() => loadHistory(stream), 0);
    else {
      stream.loadedRange = rangeSeconds || Infinity;
      saveHistory();
    }
  } catch (error) {
    if (!controller.signal.aborted) {
      stream.error = true;
      console.error(error);
    }
  } finally {
    if (stream.request === controller) {
      stream.request = null;
      scheduleRender();
    }
  }
}
async function poll() {
  if (document.hidden || busy) return;
  histories.forEach(loadHistory);
  busy = true;
  try {
    const params = new URLSearchParams({ range });
    if (cursor) params.set("after", cursor);
    const tracked = [...processes.values()]
      .sort((a, b) => (b.status === "running") - (a.status === "running"))
      .slice(0, 128)
      .map((p) => p.id);
    if (tracked.length) params.set("ids", tracked.join(","));
    const response = await fetch(`data/?${params}`, {
      signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) throw new Error(String(response.status));
    ingest(await response.json());
    $("connection").className = "";
    $("connection").ariaLabel = "Connected";
  } catch (error) {
    $("connection").className = "error";
    $("connection").ariaLabel = "Error";
    console.error(error);
  } finally {
    busy = false;
  }
}
const rangeLinks = [...root.querySelectorAll(".range-bar a")];
function selectRange(key) {
  const link = rangeLinks.find((item) => item.dataset.range === key);
  if (!link || key === range) return;
  range = key;
  if ($("limits-tab")) $("limits-tab").href = `?tab=limits&range=${key}`;
  rangeSeconds = Number(link.dataset.seconds);
  rangeLabel = link.title;
  root.dataset.range = key;
  root.dataset.rangeSeconds = link.dataset.seconds;
  root.dataset.rangeLabel = rangeLabel;
  for (const item of rangeLinks) item.removeAttribute("aria-current");
  link.setAttribute("aria-current", "true");
  for (const stream of histories) {
    stream.request?.abort();
    stream.request = null;
    stream.cursor =
      (stream.source !== "groups" || !rangeSeconds) && (rangeSeconds || Infinity) > stream.loadedRange
        ? ""
        : null;
  }
  render();
  histories.forEach(loadHistory);
}
for (const link of rangeLinks) {
  link.onclick = (event) => {
    if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (link.dataset.range === range) return;
    history.pushState(null, "", link.href);
    selectRange(link.dataset.range);
  };
}
window.addEventListener("popstate", () => {
  selectRange(new URLSearchParams(location.search).get("range") || "24h");
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && $("dashboard")) {
    previous = null;
    poll();
  }
});
function limitsEditor(form) {
  const rules = $("rules"),
    defaults = rules.querySelector(".default");
  const name = (row) => row.querySelector("[name=domain]").value.trim().toLowerCase().replace(/\.$/, "");
  const inputs = (row) => [...row.querySelectorAll("input[type=number]")];
  const hasValues = (row) => inputs(row).some((i) => i.value !== "");
  const peaks = new Map(),
    seen = new Set();
  let ranked = [];
  const transfer = [...form.querySelectorAll(".storage .limit-rule:not(.headings)")];
  const labels = [
    "Per minute per IP",
    "Per minute globally",
    "Per day per IP",
    "Per day globally",
    "Download (KiB/s)",
    "Upload (KiB/s)",
  ];
  let selected = [...rules.children].find((row) => name(row) === form.dataset.selected) || defaults;
  let onlyOverrides = false,
    visibleLimit = 100;
  const display = (n) => (Number(n) ? Number(n).toLocaleString() : "Unlimited");
  function inherited(input) {
    return form.querySelector('.default input[name="' + input.name + '"]').value;
  }
  function update(row) {
    const id = row.dataset.destination || name(row);
    const values = peaks.get(id);
    for (const [i, input] of inputs(row).entries()) {
      const n = row.classList.contains("default") ? 0 : Number(inherited(input));
      input.placeholder = n ? n.toLocaleString() : "∞";
      if (row.dataset.destination) continue;
      const pair = input.parentElement;
      const output = pair.querySelector(".peak");
      const peak = values?.[i];
      const limit = input.value === "" ? n : Number(input.value);
      output.textContent = peak?.toLocaleString() ?? "—";
      output.classList.toggle("measured", peak != null);
      output.classList.toggle("exceeded", limit > 0 && peak > limit);
      output.ariaLabel = "Peak " + labels[i] + " for " + id;
      const ratio = peak != null && limit > 0 ? peak / limit : null;
      // Unlimited and unmeasured cells have no meaningful percentage.
      pair.classList.toggle("metered", ratio !== null);
      if (ratio === null) {
        pair.style.removeProperty("--used");
        pair.title = peak == null ? "No peak observed" : "Unlimited";
      } else {
        pair.style.setProperty("--used", Math.min(100, 100 * ratio) + "%");
        pair.title =
          ratio > 1
            ? (peak - limit).toLocaleString() + " over limit"
            : Math.round(100 * ratio) + "% of limit";
      }
    }
    const button = row.querySelector(".remove-rule");
    if (button) {
      const edit = row.hasAttribute("data-observed") && !hasValues(row);
      button.title = (edit ? "Edit " : "Remove ") + name(row);
      button.ariaLabel = button.title;
      button.replaceChildren(edit ? icon("pencil") : "×");
    }
  }
  function showEffective() {
    const id = name(selected);
    for (const row of rules.children) row.classList.toggle("selected", row === selected);
    for (const button of $("usage").children)
      button.setAttribute("aria-pressed", button.dataset.domain === id);
    const box = $("effective");
    box.replaceChildren(el("strong", id === "*" ? "Default (*)" : id || "New domain"));
    const fields = inputs(selected);
    for (const row of transfer) if (row.dataset.destination === id) fields.push(...inputs(row));
    fields.forEach((input, i) => {
      const line = el("div", null, "pair");
      line.append(
        el("span", labels[i]),
        el("b", display(input.value || inherited(input)), input.value ? "" : "inherited")
      );
      box.append(line);
    });
  }
  function addRow(id) {
    const row = $("new-rule").content.firstElementChild.cloneNode(true);
    const domain = row.querySelector("[name=domain]");
    domain.value = id;
    if (id) {
      row.dataset.observed = "";
      domain.readOnly = true;
      for (const field of inputs(row)) field.ariaLabel += " for " + id;
      rules.append(row);
    } else defaults.after(row);
    update(row);
    return row;
  }
  function filter() {
    const query = $("domain-search").value.trim().toLowerCase();
    const rows = new Map([...rules.children].map((row) => [name(row), row]));
    // Only materialize visible observations. In a large collection rendering
    // thousands of empty number inputs makes even typing in the filter lag.
    let count = 0,
      hidden = 0;
    for (const row of rules.children) {
      const id = name(row);
      row.hidden = row !== defaults && (!id.includes(query) || (onlyOverrides && !hasValues(row)));
      if (!row.hidden && row !== defaults) count++;
    }
    for (const id of seen) {
      if (onlyOverrides || rows.has(id) || !id.includes(query)) continue;
      if (count < visibleLimit) addRow(id);
      else hidden++;
      count++;
    }
    $("more-domains").hidden = !hidden;
    $("domain-count").textContent = count.toLocaleString();
    $("all-domains").setAttribute("aria-pressed", !onlyOverrides);
    $("overrides").setAttribute("aria-pressed", onlyOverrides);
  }
  function focus(id) {
    $("domain-search").value = "";
    onlyOverrides = false;
    filter();
    const row = [...rules.children].find((r) => name(r) === id) || addRow(id);
    inputs(row)[0].focus();
  }
  function usage() {
    const box = $("usage");
    const byName = new Map([...rules.children].map((row) => [name(row), row]));
    const base = inputs(defaults)[0].value;
    box.replaceChildren();
    for (const [id, count] of ranked) {
      const limit = Number(inputs(byName.get(id) || defaults)[0].value || base);
      const button = el("button", null, "usage");
      button.type = "button";
      button.dataset.domain = id;
      button.setAttribute("aria-pressed", name(selected) === id);
      const line = el("span", null, "pair");
      line.append(el("b", id), el("b", count.toLocaleString() + " / " + (limit ? display(limit) : "∞")));
      const track = el("span", null, "track"),
        bar = el("span");
      bar.style.width = (limit ? Math.min(100, (100 * count) / limit) : 0) + "%";
      track.append(bar);
      const over = limit && count > limit;
      button.classList.toggle("exceeded", !!over);
      button.append(line);
      if (limit) button.append(track);
      button.append(
        el(
          "small",
          over
            ? (count - limit).toLocaleString() + " over limit"
            : limit
            ? ((100 * count) / limit).toFixed(1) + "% of limit"
            : "Unlimited"
        )
      );
      button.onclick = () => focus(id);
      box.append(button);
    }
    if (!ranked.length) box.textContent = "No hook starts with a known public IP in this period.";
  }
  async function readStarts() {
    if (root.dataset.startsEnabled !== "true") {
      $("usage").textContent = "Hook history unavailable.";
      return;
    }
    // Use only the newest page, even for All time. A single sample feeds
    // every row and the sidebar without a query per domain or per scope.
    $("usage").textContent = "Loading history…";
    try {
      const r = await fetch("data/?" + new URLSearchParams({ source: "starts", range, history: "" }));
      if (!r.ok) throw new Error(String(r.status));
      const { starts, cursor } = await r.json();
      const windows = new Map();
      // Starts arrive newest first. Advance one index per window so each
      // event enters and leaves each rolling count at most once.
      function record(key, time, counts, offset) {
        let w = windows.get(key);
        if (!w) windows.set(key, (w = { times: [], minute: 0, day: 0 }));
        w.times.push(time);
        while (w.times[w.minute] >= time + 60) w.minute++;
        while (w.times[w.day] >= time + 86400) w.day++;
        counts[offset] = Math.max(counts[offset] ?? 0, w.times.length - w.minute);
        counts[offset + 2] = Math.max(counts[offset + 2] ?? 0, w.times.length - w.day);
      }
      for (const [time, ip, id] of starts) {
        seen.add(id);
        if (!peaks.has(id)) peaks.set(id, []);
        const counts = peaks.get(id);
        if (ip) record(ip + "/" + id, time, counts, 0);
        record(id, time, counts, 1);
      }
      ranked = [...peaks]
        .filter(([, counts]) => counts[0])
        .map(([id, counts]) => [id, counts[0]])
        .sort((a, b) => b[1] - a[1])
        .slice(0, 10);
      $("peak-status").hidden = !cursor;
      $("peak-status").textContent = cursor
        ? "Partial history · latest " + starts.length.toLocaleString() + " hook starts."
        : "";
      for (const row of rules.children) update(row);
      filter();
      usage();
    } catch (error) {
      $("peak-status").hidden = false;
      $("peak-status").textContent = "History incomplete.";
      usage();
      console.error(error);
    }
  }
  function dirty() {
    $("save-status").textContent = "Unsaved changes";
  }
  function unfilter() {
    onlyOverrides = false;
    $("domain-search").value = "";
    filter();
  }
  $("add-domain").onclick = () => {
    unfilter();
    const row = addRow("");
    row.querySelector("input").focus();
    dirty();
    filter();
  };
  $("more-domains").onclick = () => {
    visibleLimit += 100;
    filter();
  };
  $("domain-search").oninput = filter;
  $("domain-search").onkeydown = (e) => {
    if (e.key === "Enter") e.preventDefault();
  };
  $("overrides").onclick = () => {
    onlyOverrides = true;
    filter();
  };
  $("all-domains").onclick = () => {
    onlyOverrides = false;
    filter();
  };
  rules.onclick = (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    const row = b.closest(".limit-rule");
    if (row.hasAttribute("data-observed") && !hasValues(row)) {
      inputs(row)[0].focus();
      return;
    }
    if (row === selected) selected = defaults;
    row.remove();
    dirty();
    filter();
    usage();
    showEffective();
  };
  form.addEventListener("focusin", (e) => {
    const row = e.target.closest(".limit-rule");
    if (!row) return;
    selected = row.dataset.destination
      ? [...rules.children].find((r) => name(r) === row.dataset.destination)
      : row;
    showEffective();
  });
  form.addEventListener("input", (e) => {
    const row = e.target.closest(".limit-rule");
    if (!row) return;
    dirty();
    if (row.classList.contains("default")) [...rules.children, ...transfer].forEach(update);
    else update(row);
    if (e.target.name === "domain") e.target.setCustomValidity("");
    usage();
    showEffective();
  });
  form.addEventListener("invalid", unfilter, true);
  form.onsubmit = (e) => {
    const names = new Set(),
      skip = [];
    for (const row of rules.children) {
      const id = name(row);
      if (row.hasAttribute("data-observed") && !hasValues(row)) {
        skip.push(row);
        continue;
      }
      if (!id || names.has(id)) {
        e.preventDefault();
        unfilter();
        const field = row.querySelector("[name=domain]");
        field.setCustomValidity("Enter a unique domain.");
        field.reportValidity();
        return;
      }
      names.add(id);
    }
    // Do not submit inherited rows. Django caps the field count per POST.
    for (const row of skip) for (const field of row.querySelectorAll("input")) field.disabled = true;
  };
  [...rules.children, ...transfer].forEach(update);
  restoreHistory();
  for (const id of sites.keys()) if (id) seen.add(id);
  filter();
  showEffective();
  readStarts().finally(() => $("usage").setAttribute("aria-busy", "false"));
  form.querySelector("[autofocus]")?.select();
  const outputs = form.querySelectorAll("output[data-direction]");
  async function pollStorage() {
    if (document.hidden || busy) return;
    busy = true;
    try {
      const response = await fetch("data/?source=storage", { signal: AbortSignal.timeout(10000) });
      if (!response.ok) throw new Error(String(response.status));
      const storage = await response.json();
      for (const output of outputs) {
        const { rate } = storage[output.dataset.direction];
        output.value = "Live " + transferRate({ rate });
      }
    } catch {
      for (const output of outputs) output.value = "—";
    } finally {
      busy = false;
    }
  }
  if (outputs.length) {
    setInterval(pollStorage, Number(root.dataset.pollMs));
    document.addEventListener("visibilitychange", pollStorage);
    pollStorage();
  }
}
for (const node of root.querySelectorAll("[data-icon]")) node.replaceWith(icon(node.dataset.icon));
if ($("dashboard")) {
  dashboard();
  window.addEventListener("pagehide", saveHistory);
  restoreHistory();
  render();
  setInterval(poll, Number(root.dataset.pollMs));
  poll();
} else limitsEditor($("domain-limits"));
