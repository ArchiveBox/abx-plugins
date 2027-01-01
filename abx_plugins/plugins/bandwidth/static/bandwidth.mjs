const root = document.getElementById("bandwidth-ui");
const $ = selector => root.querySelector(selector);
const { index = "", range, seconds, metric } = root.dataset;
const field = root.parentElement.querySelector("textarea.plugin-config-input");
async function get(path, json = true) {
  const response = await fetch(index + path);
  if (!response.ok || response.redirected) throw Error(response.status);
  return json ? response.json() : response.text();
}
const data = (source, params) => get("data/?" + new URLSearchParams({ source, range, ...params }));
const number = n => n?.toLocaleString(undefined, { maximumFractionDigits: 1 }) ?? "—";
function bytes(n) {
  const i = Math.min(4, Math.floor(Math.log10(Math.max(n, 1)) / 3));
  return number(n / 1000 ** i) + " " + ["B", "KB", "MB", "GB", "TB"][i];
}

async function dashboard() {
  // Disk and hook counts require different aggregates. Read only the selected metric.
  const sources = metric === "bytes" ? ["transfers"] : metric === "hits" ? ["disk"] : ["disk","plugins"];
  const groups = Object.assign({}, ...await Promise.all(sources.map(s => data(s))));
  const key = metric === "bytes" ? "bandwidth" : metric;
  const format = ["disk","bytes"].includes(metric) ? bytes : number;
  const end = Date.now() / 1000;
  const start = +seconds ? end - seconds : Object.keys(groups.events).reduce((a,t) => +t ? Math.min(a,t) : a,end-60);
  // Anchor chart bins to the UTC boundaries used by the server, even between ticks.
  const width = Math.max(60,(end-start)/96), first = Math.floor(start/width);
  const bins = Array(Math.floor(end/width)-first+1).fill(0);
  let total = 0;
  for (const [t,row] of Object.entries(groups.events)) {
    total += row[metric];
    if (+t) bins[Math.max(0,Math.min(bins.length-1,Math.floor(t/width)-first))] += row[metric];
  }
  $("#metrics strong").textContent = format(total);
  const max = Math.max(1,...bins);
  for (const [i,n] of bins.entries()) {
    const bar = document.createElement("i");
    bar.style.height = 100*n/max+"%";
    bar.title = new Date((first+i)*width*1000).toLocaleString()+" · "+format(n);
    $("#chart").append(bar);
  }
  if (!total) $("#chart").textContent = "No "+(metric === "bytes" ? "transfers" : "results")+" recorded";
  for (const table of root.querySelectorAll("table")) {
    const kind = table.id, section = table.parentElement, search = section.querySelector("input"), more = section.lastElementChild;
    const keys = [...table.querySelectorAll("button")];
    let sort = 1, direction = -1, limit = 100;
    function render() {
      const rows = Object.entries(groups[kind]).filter(([id,r]) => (r.name || id).toLowerCase().includes(search.value.toLowerCase()));
      const name = ([id,r]) => r.name || id;
      rows.sort((a,b) => direction * (sort ? a[1][key]-b[1][key] : name(a).localeCompare(name(b))));
      for (const [i,b] of keys.entries()) b.parentNode.ariaSort = i === sort ? direction < 0 ? "descending" : "ascending" : "none";
      section.querySelector("small").textContent = number(rows.length);
      more.hidden = rows.length <= limit;
      const body = table.tBodies[0];
      body.replaceChildren();
      for (const [id,r] of rows.slice(0,limit)) {
        const tr = body.insertRow(), link = document.createElement(kind === "plugins" ? "button" : "a");
        link.textContent = link.title = r.name || id;
        if (kind === "sites") link.href = "?tab=limits&range="+range+"&domain="+encodeURIComponent(id);
        if (kind === "crawls") link.href = "../crawls/crawl/"+id+"/change/";
        tr.insertCell().append(link);
        tr.insertCell().textContent = format(r[key]);
        tr.onclick = async e => {
          if (e.target.closest("a")) return;
          $("dialog h2").textContent = r.name || id;
          $("dialog div").replaceChildren();
          $("dialog").showModal();
          for (const [pk,url] of Object.entries(await data("links",{kind,id,metric}))) {
            const a = document.createElement("a");
            a.href = "../core/snapshot/"+pk+"/change/";
            a.textContent = url;
            $("dialog div").append(a);
          }
        };
      }
    }
    for (const [i,b] of keys.entries()) b.onclick = () => {
      direction = sort === i ? -direction : i ? -1 : 1;
      sort = i;
      render();
    };
    more.onclick = () => { limit += 100; render(); };
    search.oninput = render;
    render();
  }
  $("#history-status").textContent = "";
}

async function editor() {
  if (field) {
    root.innerHTML = await get("?tab=limits&embedded=1",false);
    field.hidden = true;
  }
  const rules = $("#rules"), filter = $("#filter"), more = $("#more"), storage = [...root.querySelectorAll("[data-storage]")];
  const rows = () => [...rules.querySelectorAll(".grid")];
  const clear = () => rules.querySelectorAll("[data-observed]:has(button[hidden])").forEach(row => row.remove());
  const name = row => row.dataset.storage || row.firstElementChild.value.trim().toLowerCase().replace(/\.$/,"");
  const inputs = row => [...row.querySelectorAll("input[type=number]")];
  const saved = field ? JSON.parse(field.value || field.placeholder || "{}") : {};
  let peaks = {}, limit = 100;
  function add(id, observed=false) {
    const row = $("template").content.firstElementChild.cloneNode(true);
    row.firstElementChild.value = id;
    row.firstElementChild.readOnly = !!id;
    if (observed) row.dataset.observed = "";
    for (const input of inputs(row)) input.ariaLabel += id;
    if (id) rules.append(row); else rules.firstElementChild.after(row);
    return row;
  }
  // The Machine form posts its one existing schema field via the toolbar.
  for (const id of Object.keys(saved)) if (!rows().some(row => name(row) === id)) add(id);
  if (field) for (const row of [...rows(),...storage]) for (const input of inputs(row)) input.value = saved[name(row)]?.[input.dataset.scope] ?? "";
  function update(row) {
    const id = name(row);
    for (const [i,input] of inputs(row).entries()) {
      const base = row.dataset.storage ? storage[0] : rules.firstElementChild;
      const inherited = row === base ? 0 : +inputs(base)[i].value;
      input.placeholder = inherited ? number(inherited) : "∞";
      if (row.dataset.storage) continue;
      const peak = peaks[id]?.[i], cap = Number(input.value || inherited);
      const out = input.previousElementSibling;
      out.textContent = peak == null ? "" : number(peak)+" /";
      out.classList.toggle("over", cap > 0 && peak > cap);
    }
    if (row.hasAttribute("data-observed")) row.lastElementChild.hidden = !inputs(row).some(i => i.value);
  }
  function show() {
    clear();
    const known = new Set(rows().map(name)), q = filter.value.toLowerCase();
    for (const row of rows()) row.hidden = name(row) !== "*" && !name(row).includes(q);
    const matches = Object.keys(peaks).filter(id => !known.has(id) && id.includes(q));
    for (const id of matches.slice(0,limit)) add(id,true);
    more.hidden = matches.length <= limit;
    [...rows(),...storage].forEach(update);
  }
  function dirty() {
    $("#save-status").textContent = "Unsaved changes";
    const values = Object.create(null);
    for (const row of [...rows(),...storage]) {
      update(row);
      const id = name(row);
      if (!field || !id) continue;
      const rule = values[id] ??= {...saved[id]};
      for (const i of inputs(row)) {
        if (i.value) rule[i.dataset.scope] = +i.value; else delete rule[i.dataset.scope];
      }
      if (!Object.keys(rule).length && id !== "*") delete values[id];
    }
    if (field) {
      values["*"][inputs(rules.firstElementChild)[0].dataset.scope] ??= 0;
      field.value = JSON.stringify(values);
      field.dispatchEvent(new Event("input",{bubbles:true}));
    }
  }
  rules.onclick = e => { if (e.target.matches("button")) { e.target.parentElement.remove(); dirty(); show(); } };
  $("#domain-limits").oninput = e => { if (e.target !== filter) dirty(); };
  filter.oninput = show;
  more.onclick = () => { limit += 100; show(); };
  $("#add-domain").onclick = () => { filter.value = ""; show(); add("").firstElementChild.focus(); dirty(); };
  root.closest("form")?.addEventListener("invalid", () => { filter.value = ""; show(); },true);
  $("#domain-limits").closest("form").addEventListener("submit", clear);
  show();
  peaks = await data("starts");
  show();
  rules.ariaBusy = "false";
}
const prior = new Map();
async function poll() {
  try {
    const { interfaces, running, storage } = await data("downloads");
    const rates = storage?.download ? " · Storage ↓ "+number(storage.download.rate/1024)+" ↑ "+number(storage.upload.rate/1024)+" KiB/s" : "";
    const now = performance.now();
    const speed = interfaces.map(({id,rx}) => {
      const last = prior.get(id);
      prior.set(id,{rx,now});
      return last ? " · "+id+" ↓ "+bytes(Math.max(0,rx-last.rx)*1000/(now-last.now))+"/s" : "";
    });
    $("#connection").textContent = running+" running"+speed.join("")+rates;
    $("#connection").ariaLabel = "Connected";
  } finally { setTimeout(poll,2000); }
}
if ($("#dashboard")) poll();
($("#dashboard") ? dashboard() : editor()).catch(error => {
  ($("#history-status") || $("#save-status")).textContent = "History unavailable";
  console.error(error);
});
