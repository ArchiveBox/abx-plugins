"use strict";
const dialog = document.querySelector("dialog"),
  input = dialog.querySelector("input"),
  main = document.querySelector("main");
const rows = [],
  hosts = [],
  icons = [],
  saved = Object.create(null),
  all = [];
let scope,
  focus,
  communities,
  depth,
  showAux,
  zo = 1,
  dx = 0,
  dy = 0,
  layout;
const byID = new Map(),
  children = new Map(),
  referenced = new Map();
const url = (i) => (actualHosts[i] || hosts[rows[i][1]]) + rows[i][7],
  name = (i) => rows[i][5] || url(i),
  formatSize = (n) =>
    n >= 1e9 ? (n / 1e9).toFixed(1) + " GB" : n >= 1e6 ? Math.round(n / 1e6) + " MB" : Math.round(n / 1e3) + " KB";
// Count distinct pages before zooming in, so recaptures stay together
// and a page keeps its label as the surrounding community narrows.
function distinguishPages(nodes) {
  const titles = new Map();
  for (const p of nodes) push(titles, name(p.lead ?? p.i), p);
  for (const matches of titles.values()) {
    if (matches.length < 2) continue;
    const dates = new Map(),
      paths = new Map();
    for (const p of matches) {
      const i = p.lead ?? p.i;
      const path = rows[i][7];
      if (!paths.has(path)) paths.set(path, actualHosts[i]);
      if (paths.get(path) !== actualHosts[i]) paths.set(path, null);
      if (urlGroup[i].includes("?")) inc(dates, url(i) + " " + rows[i][6]);
    }
    for (const p of matches) {
      const i = p.lead ?? p.i;
      const [id, , , , , title, date, path] = rows[i];
      // Keep the plain path for the canonical URL. Dates and short IDs
      // distinguish query variants without exposing private parameters.
      const query = urlGroup[i].includes("?");
      const label = paths.get(path) && path ? path : url(i);
      const suffix = query && dates.get(url(i) + " " + date) > 1 ? id.slice(-6) : "";
      p.caption = [urlGroup[i].startsWith("http:") ? "http://" + url(i) : label, query && date, suffix, title]
        .filter(Boolean)
        .join(" · ");
    }
  }
}
function snapshotInfo(i) {
  const row = rows[i];
  return [url(i), typeName[statusOf(i)], row[6], row[3] ? formatSize(row[3]) : "", row[5]].filter(Boolean).join(" · ");
}
const iconVisibility = new Map(),
  loadedIcons = new Map();
function visibleIcon(img) {
  const src = img.src;
  // Transparent favicons and white marks on white backgrounds decode
  // successfully. Check contrast once per URL before hiding its initial.
  if (!iconVisibility.has(src)) {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 16;
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "#fff";
    ctx.fillRect(0, 0, 16, 16);
    ctx.drawImage(img, 0, 0, 16, 16);
    let pixels;
    try {
      pixels = ctx.getImageData(0, 0, 16, 16).data;
    } catch {
      // A replay subdomain can display the icon but does not grant
      // pixel access. Cache that outcome too, across redraws.
      iconVisibility.set(src, true);
      return true;
    }
    let ink = 0;
    for (let j = 0; j < pixels.length; j += 4) if (Math.min(pixels[j], pixels[j + 1], pixels[j + 2]) < 206) ink++;
    iconVisibility.set(src, ink > 11);
  }
  return iconVisibility.get(src);
}
const icon = (parent, d) => {
  // Keep the letter under the image so a failed or delayed decode never
  // leaves an empty node. Only archived icons are used during a review.
  const badge = el(parent, "b", "favicon"),
    host = hosts[d] || "";
  badge.setAttribute("aria-hidden", "true");
  badge.textContent = (host.replace(/^www\./i, "").match(/[\p{L}\p{N}]/u)?.[0] || "?").toUpperCase();
  badge.dataset.domain = d;
  loadIcon(badge);
  return true;
};
function loadIcon(badge) {
  const d = Number(badge.dataset.domain);
  if (badge.firstElementChild) return;
  const src = icons[d]?.find((url) => iconVisibility.get(url) !== false);
  if (!src) {
    queueIcons();
    return;
  }
  // Archived replay responses can be private and uncached. Move an
  // already decoded icon across redraws instead of downloading it again.
  const existing = loadedIcons.get(src)?.deref();
  if (existing && !existing.isConnected) {
    badge.append(existing);
    return;
  }
  const img = el(badge, "img");
  img.alt = "";
  img.hidden = true;
  img.onerror = () => {
    iconVisibility.set(src, false);
    img.remove();
    if (badge.isConnected) loadIcon(badge);
  };
  img.onload = () => {
    if (img.naturalWidth <= 1 || img.naturalHeight <= 1 || !visibleIcon(img)) return img.onerror();
    img.hidden = false;
    // Do not retain a discarded button and its layout through the handler.
    img.onload = img.onerror = null;
    if (loadedIcons.size >= 256) loadedIcons.delete(loadedIcons.keys().next().value);
    loadedIcons.set(src, new WeakRef(img));
  };
  img.src = src;
}
const rowsFor = (i) => saved[i] || [];
// Matching a script URL to an archived file does not make it an editorial link.
const background = (u) =>
  u[4] ||
  // Text extraction also sees embedded images (e.g. every equation
  // in a paper). Keep actual anchors to those files as page links.
  (u[5] === "parse_txt_urls" && /\.(?:png|jpe?g|gif|webp|avif|svg|ico)$/i.test(u[2])) ||
  /^(parse_html_urls|parse_jsonl_urls)$/.test(u[5]) ||
  /^(?:accounts?|ads|analytics|metrics|consent|cdn)\.|(?:^|\.)(ethyca|newrelic|onetrust|doubleclick|adobe|adobedtm)\.(com|net)$/i.test(
    u[1]
  ) ||
  /\/(?:subscriptions?|account|sign-up|log-in|privacy-policy|cookie-policy|terms-of-use)(?:[/.]|$)/i.test(u[2]);

const pairKey = (a, b) => a + ":" + b;
function scopeOf() {
  const items = all,
    keep = new Set(items),
    byHost = new Map(),
    crawl = new Map(),
    links = new Map(),
    sourcePages = [],
    cross = [];
  let local = 0;
  for (const i of items) {
    const d = rows[i][1],
      a = rows[i][2];
    push(byHost, d, i);
    if (keep.has(a)) {
      const from = rows[a][1];
      if (from !== d) {
        push(crawl, pairKey(from, d), [a, i]);
        cross.push(i);
      } else local++;
    }
    if (saved[i] || scanned.has(i)) sourcePages.push(i);
  }
  // Group repeated exact destinations within the source domain. Only
  // indexed URLs count in the denominator, even for a folder selection.
  const indexedPages = new Map(),
    targets = new Map();
  const destination = (u) => u[7] ?? (u[3] >= 0 ? family(u[3]) : u[6] || null);
  for (const i of sourcePages) {
    const from = rows[i][1],
      k = family(i);
    if (!indexedPages.has(from)) {
      indexedPages.set(from, new Set());
      targets.set(from, new Map());
    }
    indexedPages.get(from).add(k);
    // Single repeated destinations are frequently navigation. Multiple
    // distinct URLs into the same site are a different kind of evidence.
    for (const u of rowsFor(i)) {
      const key = destination(u);
      if (key == null || background(u) || !domLink(u)) continue;
      const map = targets.get(from);
      if (!map.has(key)) map.set(key, new Set());
      map.get(key).add(k);
    }
  }
  const repeated = (i, u) => {
    const from = rows[i][1],
      n = targets.get(from)?.get(destination(u))?.size || 0;
    return n >= 5 && n * 2 >= indexedPages.get(from).size;
  };

  for (const i of sourcePages) {
    const sources = new Set();
    for (const item of rowsFor(i)) {
      const d = item[0];
      if (d !== rows[i][1] && !background(item) && domLink(item) && !repeated(i, item)) {
        if (!sources.has(d)) push(links, pairKey(rows[i][1], d), i);
        sources.add(d);
      }
    }
  }

  // Navigation follows the full selection, independent of which link
  // extractions have already been read.
  const ordered = items;
  for (const d of counts.keys()) if (!byHost.has(d)) byHost.set(d, []);
  const domains = [...byHost.keys()].sort((a, b) => domainSize(b) - domainSize(a));
  // One URL gets one unit of layout weight, divided among the domains
  // it reaches. Recapturing a page or extracting many anchors adds no votes.
  for (const records of [crawl, links]) {
    const degree = new Map();
    for (const entries of records.values()) {
      entries.sources = new Set(entries.map((v) => family(records === crawl ? v[0] : v)));
      for (const k of entries.sources) inc(degree, k);
    }
    for (const entries of records.values()) {
      entries.strength = 0;
      for (const k of entries.sources) entries.strength += 1 / degree.get(k);
    }
  }
  // Combine crawl evidence and confirmed DOM links once per source URL.
  const combined = new Map();
  for (const [k, list] of crawl) combined.set(k, new Set(list.sources));
  for (const [k, list] of links) {
    const [, b] = k.split(":").map(Number);
    if (!byHost.has(b)) continue;
    if (!combined.has(k)) combined.set(k, new Set());
    for (const id of list.sources) combined.get(k).add(id);
  }
  const degree = new Map();
  for (const set of combined.values()) for (const id of set) inc(degree, id);
  for (const [k, set] of combined) {
    let strength = 0;
    for (const id of set) strength += 1 / degree.get(id);
    combined.set(k, { length: set.size, strength, sources: set });
  }
  // A large selection already has complete crawl aggregates, even if
  // only the handful of snapshots in a zoomed domain are in memory.
  if (summaryData && !catalogDone) {
    crawl.clear();
    for (const edge of summaryData.links) {
      const key = pairKey(hostId(edge.source), hostId(edge.target));
      const aggregate = { length: edge.value, strength: edge.strength };
      crawl.set(key, aggregate);
      // Crawl and extracted hyperlinks can describe the same event. Use
      // the stronger observation until exact page IDs are available.
      if (!(combined.get(key)?.strength > edge.strength)) combined.set(key, aggregate);
    }
  }
  return {
    total: summaryData?.sampled ?? items.length,
    items,
    keep,
    byHost,
    crawl,
    links,
    combined,
    repeated,
    local,
    cross,
    sourcePages,
    ordered,
    domains,
  };
}
function domainSize(d) {
  return counts.get(d)?.count ?? scope?.byHost?.get(d)?.length ?? 0;
}
function snapshotCount(d) {
  const n = domainSize(d);
  return num(n) + (n === 1 ? " snapshot" : " snapshots");
}
function scopeName() {
  // Sidebar selections already carry their display names alongside the
  // filter. Sorting, pagination and opening a sidebar do not limit the set.
  const labels = [];
  let filtered = false;
  for (const [key, value] of listParams) {
    if (!value || ["viewer", "o", "p", "page", "sidebar", "sidebar_sort", "search_mode"].includes(key)) continue;
    if (key.endsWith("_label")) {
      if (listParams.has(key.slice(0, -6))) labels.push(value);
    } else filtered = true;
  }
  return labels.join(" · ") || (filtered ? "Matching snapshots" : "Entire collection");
}
// The path follows committed navigation, never transient hover. Reuse the
// same graph routes as node clicks so breadcrumbs retain the folder/query.
const story = $("story");
story.remove();
function breadcrumbs() {
  const bar = $("scope"),
    opts = options(),
    v = openingDomain || domainView;
  bar.replaceChildren();
  bar.setAttribute("role", "navigation");
  bar.setAttribute("aria-label", "Breadcrumb");
  const add = (text, action, title = text, node = null) => {
    if (bar.childElementCount) el(bar, "span", "separator", "›").setAttribute("aria-hidden", "true");
    const item = node || (action ? btn(bar, text, action) : el(bar, "span", "", text));
    if (node) {
      node.hidden = false;
      node.textContent = text;
      node.onclick = action;
      bar.append(node);
    }
    item.title = title;
    return item;
  };
  const root = graphRoute() === route() && !inDetail() && !v;
  add(scopeName(), root ? null : () => navigate(route()));
  if (inDetail()) {
    add(hosts[focusDomain()], () => navigate(route() + "?zoom=" + encodeURIComponent(hosts[focusDomain()])));
    if (aggregate != null) add("All URLs", branch ? () => focusLinks(null) : null);
    else add(name(focus), branch ? () => focusLinks(null) : stories, url(focus) + " · " + rows[focus][6], story);
    if (branch) {
      const direction = branch.redirect
        ? "Redirects"
        : branch.dir === "in"
        ? "Incoming"
        : branch.dir === "out"
        ? "Outgoing"
        : "";
      add([direction, hosts[branch.d]].filter(Boolean).join(" · "));
    }
  } else {
    const cluster = opts.get("cluster");
    if (cluster)
      add(
        cluster + " cluster",
        v ? () => navigate(graphRoute().split("?")[0] + "?cluster=" + encodeURIComponent(cluster)) : null
      );
    if (v) {
      const badge = add(hosts[v.d], v.levels.length || v.selected ? () => focusGroup(v, []) : null);
      badge.classList.add("domainFocus");
      badge.prepend(el(badge, "small", "", openingDomain ? "Opening" : "Focused on"));
      el(badge, "small", "", snapshotCount(v.d));
      for (let j = 0; j < v.levels.length; j++) {
        const i = byID.get(v.levels[j]);
        add(
          short(v.pages.get(family(i))?.caption || name(i), 28) + " · " + num(v.sizes[j]) + " pages",
          j + 1 < v.levels.length || v.selected ? () => focusGroup(v, v.levels.slice(0, j + 1)) : null
        );
      }
      if (v.selected) add(v.selected.caption || name(v.selected.i), () => page(v.selected.i), url(v.selected.i));
    } else if (opts.has("center")) add(opts.get("center"));
  }
  story.removeAttribute("aria-current");
  bar.lastElementChild.setAttribute("aria-current", "page");
  $("metrics").hidden = inDetail() || !!v;
}
// A domain has its own graph address even when its home page was never saved.
let aggregate;
const inDetail = () => aggregate != null || focus >= 0;
const focusDomain = () => aggregate ?? rows[focus][1];
const focusName = () => (aggregate == null ? name(focus) : hosts[aggregate]);
const focusInfo = () => (aggregate == null ? snapshotInfo(focus) : hosts[aggregate] + " · " + snapshotCount(aggregate));
const domainRoute = (d) => route() + "/domain/" + encodeURIComponent(hosts[d]);
function route(s = -1) {
  return "#collection" + (s >= 0 ? "/snapshot/" + rows[s][0] : "");
}
// The viewer runs in a same-origin srcdoc. Its own hash is invisible in
// the address bar. Keep the list query (including smart folders) intact.
function graphRoute() {
  const hash = parent.location.hash;
  return /^#collection(?:[/?]|$)/.test(hash) ? hash : snapshot ? "#collection/snapshot/" + snapshot : route();
}
function options(hash = graphRoute()) {
  return new URLSearchParams(hash.split("?")[1]);
}
function writeRoute(hash, push = false) {
  if (!frameElement?.isConnected || hash === graphRoute()) return;
  const { history, location } = parent;
  const state = { ...history.state };
  if (push) state.networkgraph = graphRoute();
  history[push ? "pushState" : "replaceState"](state, "", location.pathname + location.search + hash);
}
function navigate(h, zooming = false) {
  if (graphRoute() === h) return;
  writeRoute(h, true);
  return render(zooming);
}
function page(i) {
  if (rows[i]) navigate(route(i));
}
function goBack() {
  if (inDetail() && branch) return focusLinks(null);
  if (parent.history.state?.networkgraph) return parent.history.back();
  if (domainView || (!inDetail() && zo > 1)) return fitMap();
  writeRoute(route());
  render();
}
let returnMap,
  renderID = 0,
  reading = false;
async function render(zooming = false) {
  const id = ++renderID;
  updateActions(null);
  $("caption").textContent = "";
  $("pages").replaceChildren();
  discovery = null;
  if ($("pause")) clearTimeout(expandTimer);
  $("pause").hidden = true;
  reading = false;
  const hash = graphRoute();
  // Hold just the layout we drilled through. Repartitioning the whole
  // library on the way back would change every landmark under the cursor.
  if (domainView && hash.startsWith("#collection/"))
    returnMap = { layout, domainView, clusterIndex, hash: layout.hash };
  else if (!zooming) returnMap = null;
  resetZoom(zooming);
  $("menu").hidePopover();
  const [path, query = ""] = hash.slice(1).split("?"),
    opts = new URLSearchParams(query),
    parts = path.split("/");
  const root = parts[1] === "snapshot" ? parts[2] : null;
  // A pasted snapshot link can refer to a row far beyond the first catalog page.
  if (root && !byID.has(root) && /^[a-f0-9]{32}$/i.test(root)) {
    reading = true;
    await loadRoot(root);
    if (id !== renderID) return;
    reading = false;
  }
  if (!scope || scope.dirty) {
    scope = scopeOf();
  }
  focus = byID.get(root) ?? -1;
  if (!scope.keep.has(focus)) focus = -1;
  aggregate = parts[1] === "domain" ? scope.domains.find((d) => encodeURIComponent(hosts[d]) === parts[2]) : null;
  if (inDetail()) {
    const i = focus;
    // ResizeObserver and late worker responses can otherwise render the
    // previous snapshot's graph while the new archive read is in flight.
    reading = true;
    layout = null;
    cachedLinks = null;
    $("find").disabled = true;
    $("scope").replaceChildren();
    $("metrics").hidden = true;
    $("detail").hidden = true;
    $("points").replaceChildren();
    $("direct").replaceChildren();
    $("caption").replaceChildren();
    blank("Reading archived links…");
    try {
      if (aggregate == null) await openSnapshot(i);
      else if (!catalogDone) await domainPage(aggregate);
    } catch {
      if (i >= 0) linkCounts[i] = null;
    }
    if (id !== renderID || hash !== graphRoute()) return;
    reading = false;
  }
  $("find").disabled = false;
  if (inDetail()) {
    discovery = {
      done: aggregate == null && (finished || incomingSearches.get(focusDomain()) === true),
      hadLinks: focusedLinks().some((e) => e.kind === "links" && !background(e.u)),
    };
  }
  depth = 1;
  targetDepth = [1, 2, 3].includes(+opts.get("hops")) ? +opts.get("hops") : 3;
  paused = false;
  resumeScan?.();
  showAux = opts.has("all");
  $("actions").hidden = !inDetail();
  $("navigate").hidden = focus < 0;
  $("back").disabled = !inDetail() && hash === route() && !parent.history.state?.networkgraph;
  $("views").replaceChildren();
  $("filter").hidden = !inDetail();
  $("direct").hidden = !inDetail();
  clusterIndex = null;
  linkFilter = "all";
  resetLinks();
  if (inDetail())
    for (const n of [1, 2, 3])
      btn(
        $("views"),
        n + (n === 1 ? " hop" : " hops"),
        () => {
          targetDepth = n;
          depth = Math.min(depth, n);
          paused = false;
          resumeScan?.();
          rebuild();
        },
        targetDepth === n ? "active" : ""
      );
  $("views").hidden = $("hopLabel").hidden = !inDetail();
  $("metrics").hidden = inDetail();
  $("find").title = !inDetail() ? "Find a domain" : "Find a page or URL";
  $("prev").title = inDetail() ? "Previous snapshot" : "Previous folder";
  $("next").title = inDetail() ? "Next snapshot" : "Next folder";
  $("shuffle").title = inDetail() ? "Random snapshot" : "Random folder";
  document.title = (inDetail() ? short(focusName(), 56) : scopeName()) + " · ArchiveBox Graph";
  if (inDetail()) {
    if (Object.hasOwn(typeName, opts.get("status"))) linkFilter = opts.get("status");
    const dir = ["in", "out"].includes(opts.get("dir")) ? opts.get("dir") : undefined;
    const d = opts.has("host") ? hostId(opts.get("host")) : undefined;
    if (dir || d != null)
      branch = {
        dir,
        d,
        redirect: opts.has("redirect") || undefined,
        offset: Math.max(0, Number(opts.get("offset")) || 0),
      };
  }
  rebuild(false, zooming);
  if (inDetail()) loadIncoming(focusDomain()).catch(reportReadError);
  if (aggregate != null) loadDomainLinks(aggregate, id).catch(reportReadError);
  if (zooming) await layout?.ready;
}
function rebuild(sync = true, zooming = false) {
  if (sync && inDetail()) {
    const opts = new URLSearchParams();
    if (showAux) opts.set("all", "1");
    if (targetDepth !== 3) opts.set("hops", targetDepth);
    if (linkFilter !== "all") opts.set("status", linkFilter);
    if (branch?.dir) opts.set("dir", branch.dir);
    if (branch?.d != null) opts.set("host", hosts[branch.d]);
    if (branch?.redirect) opts.set("redirect", "1");
    if (branch?.offset) opts.set("offset", branch.offset);
    writeRoute((aggregate == null ? route(focus) : domainRoute(aggregate)) + (opts.size ? "?" + opts : ""));
  }
  if (reading) return;
  if (inDetail())
    Array.from($("views").children).forEach((b, i) => b.classList.toggle("active", i === targetDepth - 1));
  $("filter").textContent = showAux ? "Hide noise" : "Show all URLs";
  $("filter").classList.toggle("active", showAux);
  $("filter").title = "Include assets, account links and trackers";
  resetZoom(zooming);
  if (inDetail()) layout = null;
  summary();
  breadcrumbs();
  if (zooming && !inDetail() && returnMap && hosts[returnMap.domainView.d] === options().get("zoom")) {
    ({ layout, domainView, clusterIndex } = returnMap);
    returnMap = null;
    domainView.hot = domainView.selected = null;
    selectPage(domainView, byID.get(options().get("selected")));
    zo = domainView.base;
    dx = layout.w / 2 - domainView.x * zo;
    dy = layout.h / 2 - domainView.y * zo;
    $("points").replaceChildren();
    $("empty").hidden = true;
    caption("");
    prepareZoom();
    breadcrumbs();
    expandDomain(domainView.d, requestNumber).catch(reportReadError);
  } else if (zooming) draw();
  else requestAnimationFrame(draw);
}
function step(n) {
  if (focus < 0) return;
  const a = scope.ordered;
  if (a.length)
    page(a[n ? (Math.max(0, a.indexOf(focus)) + n + a.length) % a.length : Math.floor(Math.random() * a.length)]);
}
function result(p, label, aux, tag, fn, d = -1) {
  const b = btn(p, "", fn, "result");
  if (d >= 0) icon(b, d);
  el(b, "span", "", label);
  if (aux) el(b, "span", "aux", aux);
  if (tag) el(b, "small", "", tag);
  if (!fn) b.disabled = true;
  b.title = [label, aux].filter(Boolean).join(" · ");
  return b;
}
function browse(title, placeholder, items, entry, match) {
  dialog.querySelector("strong").textContent = title;
  input.hidden = !placeholder;
  input.value = "";
  input.placeholder = placeholder || "";
  const box = $("options");
  box.onscroll = null;
  const refresh = async () => {
    const query = input.value.trim().toLowerCase();
    const filtered = query ? items.filter((x) => match(x).toLowerCase().includes(query)) : items;
    box.replaceChildren();
    box.scrollTop = 0;
    let index = 0;
    const append = () => {
      for (const v of filtered.slice(index, index + 80)) entry(box, v);
      index += 80;
    };
    append();
    if (!filtered.length) el(box, "p", "", "No matches");
    box.onscroll = () => {
      if (index < filtered.length && box.scrollTop + box.clientHeight > box.scrollHeight - 80) append();
    };
  };
  input.oninput = refresh;
  refresh();
  if (!dialog.open) dialog.showModal();
  if (!input.hidden) input.focus();
}
function storyRow(p, i) {
  const n = linkCounts[i] > 0 ? linkCounts[i] : rowsFor(i).filter(domLink).length,
    c = children.get(i)?.length || 0;
  const b = result(
    p,
    name(i),
    short(url(i), 78),
    n ? num(n) + " links" : c ? num(c) + " children" : rows[i][6],
    () => {
      dialog.close();
      page(i);
    },
    iconDomain(i)
  );
  return b;
}
async function stories() {
  if (!catalogDone) {
    // Page search is an explicit drill-down. Reuse the keyset cursor from
    // the graph instead of fetching all captures just to open the menu.
    await morePages();
  }
  const a = scope.items;
  browse(
    num(scope.items.length) + " snapshots · " + scopeName(),
    "Find by title, URL or domain",
    a,
    storyRow,
    (i) => name(i) + " " + url(i)
  );
  if (!catalogDone) btn($("options"), "More snapshots", stories);
}
function domainsMenu(specific = null, title = "Find domain") {
  const ids = specific || [...new Set([...layout.groups.keys(), ...scope.domains])];
  browse(
    title + " · " + num(ids.length),
    "Search domains",
    ids,
    (p, d) => {
      const n = domainSize(d),
        g = layout.groups.get(d);
      result(
        p,
        hosts[d],
        n ? num(n) + " snapshots" : "Linked destination",
        g?.links.length ? num(g.links.length) + " connections" : "",
        () => {
          dialog.close();
          if (!inDetail() && scope.byHost.has(d)) zoomDomain(d);
          else select(d);
        },
        d
      );
    },
    (d) => hosts[d]
  );
}
function metrics(entries) {
  $("metrics").replaceChildren();
  for (const [n, name] of entries) {
    const e = el($("metrics"), "span");
    el(e, "b", "", num(n));
    e.append(" " + (n === 1 ? name.replace(/s$/, "") : name));
  }
}
function caption(summary, more) {
  $("commands").replaceChildren();
  $("pages").replaceChildren();
  $("caption").textContent = summary;
  if (more) btn($("commands"), more[0], more[1]);
}
function summary() {
  const info = $("summary");
  info.replaceChildren();
  const l = el(info, "div", "line"),
    h = el(l, "div", "label");
  if (aggregate != null) {
    el(h, "strong", "", focusInfo());
    btn(l, "Same domain", zoomFromSnapshot);
  } else if (focus >= 0) {
    const r = rows[focus];
    el(h, "strong", "", name(focus)).title = name(focus);
    el(h, "div", "sub", [url(focus), r[6], r[4], formatSize(r[3])].join("  ·  ")).title = url(focus);
    btn(l, "Same domain", zoomFromSnapshot);
    const a = el(l, "a", "", "Admin ↗");
    a.href = "../core/snapshot/" + r[0] + "/change/";
    a.target = "_blank";
    a.rel = "noreferrer";
  } else {
    el(h, "strong", "", scopeName());
    const line = scope.combined.size
      ? num(scope.combined.size) + " domain pairs"
      : num(scope.total) + " snapshots grouped by domain";
    el(h, "div", "sub", line).title = line;
    btn(l, "Browse all domains", () => domainsMenu(scope.domains));
    if (!scanCollection && !catalogDone && searchAvailable) {
      const scan = btn(info, "Load page links", () => {
        scanCollection = true;
        scan.remove();
        resumeScan?.();
      });
    }
  }
}

function select(d) {
  if (inDetail()) {
    focusLinks({ d });
    return;
  }
  if (scope.byHost.has(d)) {
    zoomDomain(d);
    return;
  }
  domainsMenu();
}
const tone = { main: "#96264c", blue: "#295f9e", teal: "#10877d", gold: "#b8791a", gray: "#869bb3" };
function draw() {
  if (reading) return;
  if ($("pause")) clearTimeout(expandTimer);
  if ($("pause")) $("pause").hidden = true;
  const map = $("plot"),
    w = map.clientWidth,
    h = map.clientHeight;
  if (w < 10 || h < 10) return;
  if ((domainView || openingDomain) && layout) {
    // The iframe changes size when the library sidebars open or close.
    // Preserve the camera center in the new plot.
    dx += (w - layout.w) / 2;
    dy += (h - layout.h) / 2;
    Object.assign(layout, { w, h, small: w < 740 });
    paint();
    return;
  }
  const previous = layout?.graph?.detail ? layout.graph : null;
  layout = { hash: graphRoute(), w, h, small: w < 740, groups: new Map() };
  $("points").replaceChildren();
  $("empty").hidden = true;
  if (inDetail()) {
    const scene = layout;
    scene.graph = previous;
    detailGraph(previous);
    scene.ready = scene.ready
      .then(() => {
        if (layout !== scene) return;
        if (!previous) restorePosition(scene);
        prepareZoom();
      })
      .catch(reportReadError);
  } else {
    $("detail").hidden = true;
    sprites.clear();
    $("detail").replaceChildren();
    const scene = layout;
    const timer = setTimeout(() => {
      if (layout === scene) blank("Arranging graph…");
    }, 160);
    scene.arranging = true;
    scene.ready = overview()
      .then(() => {
        if (layout === scene) {
          if (scene.graph) $("empty").hidden = true;
          if (!domainView && !openingDomain) return restorePosition(scene);
        }
      })
      .catch((e) => {
        if (layout === scene) blank(e.message);
        throw e;
      })
      .finally(() => {
        scene.arranging = false;
        clearTimeout(timer);
      });
  }
}
function blank(text) {
  $("empty").hidden = false;
  $("empty").textContent = text;
}
const measure = document.createElement("canvas").getContext("2d");
function* domainEdges(records) {
  for (const [key, entries] of records) {
    const [a, b] = key.split(":").map(Number);
    yield {
      a,
      b,
      n: entries.length,
      strength: entries.strength ?? entries.length,
      sources: entries.sources?.size ?? entries.length,
    };
  }
}
async function overview(refresh = false) {
  const scene = layout;
  // Keep the last complete graph interactive while the worker partitions
  // newly indexed links. Never mix two sets of community indices.
  const groups = refresh ? new Map() : scene.groups;
  const records = scope.combined;
  const graphEdges = [];
  function ensure(d) {
    if (!groups.has(d)) groups.set(d, { d, id: d, n: domainSize(d), links: [], out: 0, weight: 0 });
    return groups.get(d);
  }
  if (!scope.total) {
    metrics([[0, "snapshots"]]);
    blank("No matching snapshots");
    return;
  }
  if (!records.size) for (const d of scope.domains) ensure(d);
  for (const l of domainEdges(records)) {
    const { a, b } = l;
    graphEdges.push(l);
    const source = ensure(a),
      target = ensure(b);
    source.out++;
    source.links.push(l);
    target.links.push(l);
    source.weight += Math.log2(1 + l.strength);
    target.weight += Math.log2(1 + l.strength);
  }
  // A domain without recorded edges still needs a landing point when returning from a page.
  const center = hostIndex.get(options().get("center") || options().get("zoom"));
  if (scope.byHost.has(center)) ensure(center);
  let partition = null;
  if (graphEdges.length) {
    // Recompute communities from the selected graph as the stream grows.
    const ids = [...groups.keys()],
      index = new Map(ids.map((d, i) => [d, i]));
    // The worker receives numeric features only. The two evidence counts
    // overlap when one page supplies both a DOM link and a crawl parent.
    const observed = graphEdges.map((e) => {
      const k = pairKey(e.a, e.b);
      const crawl = scope.crawl.get(k)?.sources?.size ?? scope.crawl.get(k)?.length ?? 0;
      const links = scope.links.get(k)?.sources.size || 0;
      return [index.get(e.a), index.get(e.b), e.strength, e.sources, crawl, links];
    });
    const diversity = ids.map((d) => counts.get(d)?.hosts || 1);
    const data = await solve({ count: ids.length, edges: observed, hosts: diversity });
    if (scene !== layout) return;
    const parts = new Map();
    graphEdges.forEach((e, i) => (e.strength = data.direct[i]));
    ids.forEach((d, i) => {
      const group = groups.get(d);
      group.satellite = !!data.satellite[i];
      group.sub = data.fine[i];
      group.power = data.power[i];
      group.local = data.local[i];
      group.rank = data.rankWeight[i];
      if (!parts.has(data.primary[i])) parts.set(data.primary[i], []);
      if (!group.satellite) parts.get(data.primary[i]).push(d);
      group.parent = data.primary[i];
    });
    partition = [...parts.values()].map((a) => a.sort((a, b) => groups.get(b).power - groups.get(a).power));
    const weights = new Map(
      partition.map((p) => [
        p,
        p
          .map((d) => groups.get(d).rank)
          .sort((a, b) => b - a)
          .slice(0, 5)
          .reduce((sum, w) => sum + w, 0),
      ])
    );
    partition.sort((a, b) => weights.get(b) - weights.get(a));
    const order = new Map(partition.map((ids, k) => [groups.get(ids[0]).parent, k]));
    for (const [i, d] of ids.entries()) {
      const g = groups.get(d);
      g.parent = order.get(g.parent);
      g.mix = data.mix[i].map(([k, share]) => ({
        k: order.get(k),
        share,
      }));
    }
    // Resolve a bookmarked domain against the current scope after
    // partitioning. A ResizeObserver may replace the first scene before
    // its layout finishes, so a callback tied to that scene can be lost.
    const target = new URLSearchParams(scene.hash.split("?")[1]).get("cluster");
    if (target) {
      const g = groups.get(hosts.indexOf(target));
      if (g && !g.satellite) {
        clusterIndex = g.parent;
        $("back").disabled = false;
      }
    }
    if (!refresh) communities = partition;
  }
  return mapDomains(groups, graphEdges, partition, refresh, records);
}
function bind() {
  for (const field of Object.values(linkFields)) field.oninput = filterLinks;
  $("back").onclick = goBack;
  $("shuffle").onclick = () => step(0);
  $("prev").onclick = () => step(-1);
  $("next").onclick = () => step(1);
  $("pause").onclick = () => {
    paused = !paused;
    if (!paused) {
      resumeScan?.();
      if (inDetail()) loadIncoming(focusDomain()).catch(reportReadError);
      if (aggregate != null) loadDomainLinks(aggregate, renderID).catch(reportReadError);
      cachedLinks = null;
    }
    draw();
  };
  $("filter").onclick = () => {
    if (domainView) {
      const opts = options();
      if (showAux) opts.delete("all");
      else opts.set("all", "1");
      opts.delete("urlcluster");
      opts.delete("selected");
      return navigate(route() + "?" + opts);
    }
    branch = null;
    showAux = !showAux;
    rebuild();
  };
  $("find").onclick = () =>
    inDetail()
      ? linkList(cachedLinks, "All indexed connections")
      : domainsMenu(clusterIndex != null ? communities[clusterIndex] : null);

  $("menu").addEventListener("click", (e) => {
    if (e.target.closest("button,a")) $("menu").hidePopover();
  });
  $("menu").addEventListener("beforetoggle", (e) => {
    if (e.newState === "open") $("menu").scrollTop = 0;
  });
  $("zoom").hidden = false;
  bindZoom();
  $("close").onclick = () => dialog.close();
  dialog.addEventListener("click", (e) => {
    if (e.target === dialog && e.target.getBoundingClientRect().left > e.clientX) dialog.close();
  });
  $("how").onclick = () => {
    const lines = [
      "Leiden groups domains by their link patterns. Ring colors show the share of a domain’s weighted connections in each cluster.",
      "Larger domains have more connections. Incoming and outgoing counts include each source page once per destination domain.",
      "The collection includes queued, paused and unfinished snapshots. Folders use ArchiveBox’s folder rules.",
      "Dotted arrows show pages discovered by following a link during a crawl.",
      "Page links include " +
        num(scope.sourcePages.length) +
        " indexed sources in this scope. A hollow node represents a linked destination without a snapshot in scope. Queries are removed for display.",
      "Incoming and outgoing page links include links in HTML and URLs in saved text. Crawl records show parent and child relationships.",
      "Incoming links include recorded redirects to the selected URL. Hover over a connection to see its original URL and redirect.",
      "Archived means a matching sealed snapshot has stored output. A record without confirmed output and a URL found only in the index are shown separately. URL keys include queries and omit fragments. ",
      "Shading groups domains by link patterns, including common sources, destinations and host diversity. Reciprocal links count more and widespread destinations count less. Arrows follow recorded links or crawl paths. Each arrow count gives the number of distinct source pages. Zoom for smaller groups and nearby domains in gray.",
      "The default view hides common assets, sign-in and tracking URLs. Show all URLs restores these in the snapshot graph. Long lists are searchable.",
    ];
    browse("Data & coverage", "", lines, (p, s) => el(p, "p", "", s));
  };
  // The admin replaces this iframe when the search changes. Release its
  // parent listener so discarded workers and handlers aren't retained.
  const list = parent.location.pathname + parent.location.search;
  const change = () => {
    if (!frameElement?.isConnected) return;
    // The admin streams a new search into the same document. History
    // across searches must restore its queryset before resolving a node.
    if (list !== parent.location.pathname + parent.location.search) parent.location.reload();
    else render();
  };
  parent.addEventListener("popstate", change);
  window.addEventListener("pagehide", () => parent.removeEventListener("popstate", change));
  window.addEventListener("keydown", (e) => {
    if (
      dialog.open ||
      $("menu").matches(":popover-open") ||
      e.target.closest("input,select,textarea") ||
      e.ctrlKey ||
      e.metaKey ||
      e.altKey
    )
      return;
    if (e.key === "Escape") goBack();
    if (e.key === "ArrowLeft") step(-1);
    if (e.key === "ArrowRight") step(1);
    if (e.key === "/") {
      e.preventDefault();
      $("find").click();
    }
  });
  let oldw = 0,
    oldh = 0;
  new ResizeObserver(() => {
    const box = $("plot");
    if (oldw !== box.clientWidth || oldh !== box.clientHeight) {
      oldw = box.clientWidth;
      oldh = box.clientHeight;
      draw();
    }
  }).observe($("plot"));
}

// Only the collection explorer has routes and domain navigation. Keep these
// actions out of the zoom code embedded in standalone paper previews.
function resetZoom(zooming = false) {
  if (!zooming) cancelZoom();
  requestNumber++;
  openingDomain = false;
  $("plot").removeAttribute("aria-busy");
  clearTimeout(panTimer);
  stopMotion();
  domainView = null;
  zo = 1;
  dx = dy = 0;
  $("detail").replaceChildren();
  sprites.clear();
  $("morePages").hidden = true;
  $("detail").hidden = true;
  $("plot").classList.remove("closeup");
}
function prepareZoom() {
  initDrag();
  $("resetNodes").hidden = !pins().size;
  if (inDetail()) {
    paint();
    return;
  }
  layout.back = $("back").disabled;
  paint();
}
function restorePosition(scene) {
  if (layout !== scene) return;
  const opts = options();
  const host = opts.get("zoom");
  const d = hostIndex.get(host);
  if (!inDetail() && d != null && scope.byHost.has(d)) {
    return zoomDomain(d, opts);
  }
  if (opts.has("center") || opts.has("map") || opts.has("x") || opts.has("y")) {
    zo = clamp(Number(opts.get("map")) || 1, inDetail() ? 0.65 : 1, inDetail() ? 3 : 40);
    const center = hostIndex.get(opts.get("center"));
    const anchor = inDetail() ? null : mapPoint(center);
    if (anchor && scene.graph) scene.graph.focused = scene.graph.nodes.get(center);
    dx = scene.w * (0.5 + clamp(Number(opts.get("x")) || 0, -zo / 2, zo / 2)) - (anchor?.x ?? scene.w / 2) * zo;
    dy = scene.h * (0.5 + clamp(Number(opts.get("y")) || 0, -zo / 2, zo / 2)) - (anchor?.y ?? scene.h / 2) * zo;
    paint();
  }
}
