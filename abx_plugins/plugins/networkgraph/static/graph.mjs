"use strict";
// The enclosing viewer supplies the list URL, including the active folder and
// search. Every page, file lookup and drill-down uses that same selection.
const { searchUrl, snapshot } = $("networkgraph-ui").dataset;
const filteredList =
  searchUrl &&
  [...new URL(searchUrl, document.baseURI).searchParams.keys()].some((k) => !["view", "p", "o"].includes(k));
async function readGraph(scan, params = {}) {
  const url = new URL("data/", document.baseURI);
  url.searchParams.set("scan", scan);
  if (searchUrl) url.searchParams.set("search_url", searchUrl);
  for (const [k, value] of Object.entries(params)) {
    for (const v of [].concat(value)) if (v) url.searchParams.append(k, v);
  }
  const res = await fetch(url);
  if (!res.ok) throw Error("Could not read archive links");
  return res.json();
}
const actualHosts = [],
  urlGroup = [],
  parents = [],
  redirects = new Map(),
  pendingSources = new Set();
const hostIndex = new Map();
function hostId(host) {
  if (!hostIndex.has(host)) {
    hostIndex.set(host, hosts.length);
    hosts.push(host);
  }
  return hostIndex.get(host);
}
// A URL's query matters for matching. Fragments identify positions in the
// same document. Never put credentials or query strings in graph labels.
function address(raw) {
  if (!URL.canParse(raw)) return null;
  const u = new URL(raw);
  if (!["http:", "https:"].includes(u.protocol)) return null;
  u.hash = "";
  u.username = "";
  u.password = "";
  return u;
}
// A grouped domain can contain several sites. Ask the shared favicon
// provider for the capture's own host without splitting graph membership.
function iconDomain(i) {
  return actualHosts[i] ? hostId(actualHosts[i]) : rows[i][1];
}
function addRecords(records) {
  for (const record of records) {
    if (byID.has(record.id)) continue;
    const u = address(record.url),
      key = u?.href || record.id;
    const d = hostId(record.domain || u?.hostname || "(no domain)");
    const i = rows.length;
    byID.set(record.id, i);
    all.push(i);
    rows.push([record.id, d, -1, record.size, record.status, record.title, record.date, u?.pathname || ""]);
    actualHosts[i] = u?.host;
    if (record.favicon) addIcon(iconDomain(i), record.favicon);
    urlGroup[i] = key;
    parents[i] = record.parent;
    if (record.indexed) pendingSources.add(i);
    const final = record.final && address(record.final);
    if (final && u && final.href !== key) {
      if (!redirects.has(key)) redirects.set(key, new Map());
      redirects.get(key).set(final.href, i);
    }
  }
}
// A shared login, challenge or error page is poor evidence of identity.
// Exclude ambiguous destinations and cycles before merging redirect chains.
function mergeRedirects() {
  const counts = new Map(),
    dest = new Map();
  for (const targets of redirects.values()) for (const k of targets.keys()) inc(counts, k);
  for (const [k, targets] of redirects) {
    if (targets.size !== 1) continue;
    const [to] = targets.keys(),
      u = new URL(to);
    if (
      counts.get(to) > 8 ||
      /(^|[./_-])(auth|oauth2?|login|signin|register|captcha|challenge|checkpoint|consent|blocked|error|404|403|denied|sso|accounts?|verify|interstitial|parked|dialog)([./_-]|$)/i.test(
        u.hostname + u.pathname
      )
    )
      continue;
    if (u.pathname === "/" && new URL(k).pathname !== "/") continue;
    dest.set(k, to);
  }
  for (const key of Object.keys(aliases)) delete aliases[key];
  for (const key of Object.keys(proofs)) delete proofs[key];
  for (const [from, to] of dest) {
    let terminal = to;
    const seen = new Set([from]);
    while (dest.has(terminal) && !seen.has(terminal)) {
      seen.add(terminal);
      terminal = dest.get(terminal);
    }
    if (redirects.has(terminal)) continue;
    aliases[from] = terminal;
    const label = (k) => {
      const u = new URL(k);
      return u.origin + u.pathname;
    };
    (proofs[terminal] ??= []).push([redirects.get(from).get(to), label(from), label(to), from, to]);
  }
}
function indexLinks(i) {
  for (const u of rowsFor(i)) {
    const key = u[6],
      group = aliases[key] ?? key;
    u.exact = byURL.get(key) ?? -1;
    u[3] = byFamily.get(group) ?? -1;
    u[7] = proofs[group] ? group : null;
    if (u[3] >= 0) push(reverseLinks, group, { i, u });
    push(referenced, key, i);
  }
}
function indexCatalog() {
  mergeRedirects();
  children.clear();
  byURL.clear();
  byFamily.clear();
  reverseLinks.clear();
  referenced.clear();
  for (const i of all) {
    const parent = byID.get(parents[i]) ?? -1;
    rows[i][2] = parent;
    if (parent >= 0) push(children, parent, i);
    // Rank exact captures separately to retain the original link evidence.
    const key = urlGroup[i],
      group = family(i);
    const old = byFamily.get(group);
    const score = (j) => Number(stored(j)) * 2 + Number(urlGroup[j] === group);
    if (old == null || score(i) > score(old) || (score(i) === score(old) && rows[i][6] > rows[old][6]))
      byFamily.set(group, i);
    byURL.set(key, i);
  }
  for (const i of scanned) indexLinks(i);
  if (scope) scope.dirty = true;
}
let finished = false,
  resumeScan,
  catalogDone = false;
const requests = new Map(),
  opened = new Set(),
  resolved = new Set();
const checkedHTML = new Set();
async function readSources(batch, resolve = false, html = false) {
  const { sources, records, unavailable } = await readGraph("references", {
    id: batch.map((i) => rows[i][0]),
    resolve: resolve ? "1" : "",
    html: html ? "1" : "",
  });
  let reindex = !!records.length;
  if (reindex) addRecords(records);
  for (const [id, targets] of Object.entries(sources)) {
    const i = byID.get(id);
    if (scanned.has(i) && !resolve && (!html || checkedHTML.has(i))) continue;
    if (html) checkedHTML.add(i);
    if (scanned.has(i)) reindex = true;
    // On a large overview one vote per external domain is sufficient.
    // Keep exact targets in the collection for backlink and redirect matching.
    // Opening a source reads its complete set of unarchived URLs on demand.
    const compact = !resolve && !catalogDone;
    const external = new Set();
    const items = [];
    for (const [raw, domain, method] of targets) {
      const u = address(raw);
      if (!u || u.href === urlGroup[i]) continue;
      const d = hostId(domain || u.hostname);
      if (compact && !counts.has(d) && !aliases[u.href]) {
        if (external.has(d) || !pageLink(method)) continue;
        external.add(d);
      }
      items.push([d, u.host, u.pathname, -1, false, method, u.href]);
    }
    saved[i] = items;
    linkCounts[i] = unavailable.includes(id) ? null : items.length ? -1 : 0;
    if (resolve) resolved.add(i);
    scanned.add(i);
    pendingSources.delete(i);
    if (!reindex) indexLinks(i);
  }
  // Replacing several partial URL lists only needs one reverse-index pass.
  if (reindex) {
    indexCatalog();
    scope = scopeOf();
  } else if (scope) scope.dirty = true;
}
async function loadLinks(i) {
  if (scanned.has(i) && (catalogDone || resolved.has(i)) && (checkedHTML.has(i) || rowsFor(i).some(domLink))) return;
  if (!requests.has(i))
    requests.set(
      i,
      readSources([i], !catalogDone, true).finally(() => requests.delete(i))
    );
  await requests.get(i);
}
async function loadRoot(id) {
  if (opened.has(id) || catalogDone) return;
  const data = await readGraph("catalog", { root: id });
  const size = rows.length;
  addRecords(data.records);
  opened.add(id);
  // Nearby pages often have all of their parents and children in memory.
  // Rebuilding the whole link index in that case would delay each click.
  if (rows.length === size) return;
  indexCatalog();
  scope = scopeOf();
}
async function openSnapshot(i) {
  await loadRoot(rows[i][0]);
  await loadLinks(i);
}
function canRefreshMap() {
  return (
    !reading &&
    !dragging &&
    !dialog.open &&
    !paused &&
    !domainView &&
    !openingDomain &&
    !anim &&
    zo === 1 &&
    !dx &&
    !dy &&
    !pins().size &&
    clusterIndex == null &&
    !layout?.graph?.hot
  );
}
function refreshGraph(refit = false) {
  if (!scope || reading || dragging || dialog.open || paused) return;
  if (focus >= 0) {
    if (discovery) discovery.done = finished;
    if (scope.dirty) scope = scopeOf();
    if (!cachedLinks) {
      draw();
      return;
    }
    const next = directLinks(focus);
    // An unrelated scan batch must not detach the currently inspected
    // arrow. Repaint when its links or their archive status actually change.
    if (
      !finished &&
      cachedLinks.length === next.length &&
      next.every((e, i) => {
        const old = cachedLinks[i];
        return e.s === old.s && e.t === old.t && e.u === old.u && e.status === old.status && e.u?.[7] === old.u?.[7];
      })
    )
      return;
    cachedLinks = next;
    if (!options().has("relation") && !branch && !discovery?.hadLinks && cachedLinks.some((e) => e.kind === "links")) {
      relation = "links";
      showAux = false;
      discovery.hadLinks = true;
    }
    draw();
  } else if (domainView && !domainView.cluster && !anim) {
    refreshDomain(domainView);
  } else if (canRefreshMap()) {
    const scene = layout;
    if (scene?.refreshing || scene?.arranging) return;
    if (scope.dirty) scope = scopeOf();
    // Page links can first become available after the initial crawl map.
    $("layer").querySelector('[value="links"]').disabled = !scope.links.size;
    if (scene?.graph && (view === "combined" || view === "links")) {
      // Repartitioning even occasionally can move a pointer target across
      // the screen. Keep the fitted nodes and their hit boxes until Fit or
      // navigation. New evidence still updates arrows and incident counts.
      const records = view === "combined" ? scope.combined : scope.links;
      const graph = scene.graph;
      if (refit && (graph.changed || records !== graph.records)) {
        // Fit explicitly opts into the latest partition. Keep the current
        // scene interactive until the worker has a complete replacement.
        scene.refreshing = true;
        overview(true)
          .catch(reportReadError)
          .finally(() => (scene.refreshing = false));
        return;
      }
      if (records === graph.records) return;
      graph.records = records;
      graph.changed = true;
      connectDomains(graph.nodes, domainEdges(records));
      graph.pairs = records.size;
      paintGraph(graph, true);
    } else if (
      !scene?.graph ||
      (view === "domains" && !graphRoute().includes("/domains") && (scope.links.size || scope.combined.size))
    ) {
      render();
    }
  }
}
async function continueScan() {
  if (paused)
    await new Promise((resolve) => {
      resumeScan = resolve;
    });
  if (document.hidden)
    await new Promise((resolve) => document.addEventListener("visibilitychange", resolve, { once: true }));
  resumeScan = null;
}
// The overview scales with the number of sites and observed domain pairs.
// Individual snapshot pages use independent cursors for the selection and
// each domain, so zooming never walks unrelated captures.
const counts = new Map(),
  domainCursors = new Map(),
  loadingDomains = new Map();
let summaryData, cursor, catalogRequest;
function morePages() {
  if (catalogDone) return;
  if (!catalogRequest)
    catalogRequest = readGraph("catalog", { after: cursor })
      .then((page) => {
        addRecords(page.records);
        cursor = page.cursor;
        catalogDone = !cursor;
        indexCatalog();
        scope = scopeOf();
      })
      .finally(() => (catalogRequest = null));
  return catalogRequest;
}
let connectedPages;
async function loadConnected() {
  // Keyset through connected endpoints only. A selection with a million
  // independent captures needs no million-node partition or force simulation.
  let after;
  do {
    const page = await readGraph("catalog", { connected: 1, after });
    addRecords(page.records);
    after = page.cursor;
  } while (after);
  indexCatalog();
  scope = scopeOf();
}
function domainPage(d, more = false) {
  if (!counts.has(d) || (!more && domainCursors.has(d))) return;
  if (loadingDomains.has(d)) return loadingDomains.get(d);
  const request = readGraph("catalog", { domain: counts.get(d)?.scope, after: domainCursors.get(d) })
    .then((page) => {
      addRecords(page.records);
      domainCursors.set(d, page.cursor);
      indexCatalog();
      scope = scopeOf();
    })
    .finally(() => loadingDomains.delete(d));
  loadingDomains.set(d, request);
  return request;
}
// Domain rows contain scoped parent IDs, but the corresponding pages may
// be years apart in the catalog. Seek directly to those crawl neighborhoods
// and read local link manifests before the collection-wide scan catches up.
async function expandDomain(d, ticket, selected) {
  const active = () => ticket === requestNumber && domainView?.d === d;
  const ids = scope.byHost.get(d) || [];
  if (!summaryData || !ids.length || !active()) return;
  const batch = Math.min(8, summaryData.batch);
  const roots = new Map();
  if (selected != null) roots.set(selected, selected);
  for (const i of ids) {
    if (parents[i] && !byID.has(parents[i])) roots.set(parents[i], i);
  }
  // An outgoing crawl can have no DOM extraction. Use the recorded
  // domain pair to decide when to look for children, never as a page edge.
  if (!catalogDone && summaryData.links.some((e) => e.source === hosts[d])) {
    for (const i of ids) if (!children.has(i) && roots.size < batch) roots.set(i, i);
  }
  const targets = [...new Set(roots.values())].slice(0, batch);
  for (let n = 0; !catalogDone && active() && n < targets.length; n += 2) {
    await Promise.all(targets.slice(n, n + 2).map((i) => loadRoot(rows[i][0])));
    if (active()) await refreshDomain(domainView);
  }
  if (view === "crawl" || !active()) return;
  // One representative per URL first. Bound interactive reads even for
  // very large sites; the ongoing scan supplies the remaining references.
  const sources = new Set();
  for (const p of domainView.pages.values()) {
    if (p.list.some((i) => rowsFor(i).some(domLink))) continue;
    const i =
      p.list.find((i) => pendingSources.has(i) && !requests.has(i)) ??
      p.list.find((i) => stored(i) && !requests.has(i) && !checkedHTML.has(i));
    if (i != null) sources.add(i);
    if (sources.size >= batch * 3) break;
  }
  const queue = [...sources];
  for (let n = 0; active() && n < queue.length; n += batch) {
    const chunk = queue
      .slice(n, n + batch)
      .filter((i) => !checkedHTML.has(i) && !requests.has(i) && !rowsFor(i).some(domLink));
    if (!chunk.length) continue;
    await readSources(chunk, false, true);
    if (active()) await refreshDomain(domainView);
  }
}
const triedIcons = new Set();
let iconTimer;
function addIcon(d, src) {
  // On older replay subdomains this path serves ArchiveBox's own icon,
  // which would otherwise pass image decoding and mask the site icon.
  if (new URL(src, document.baseURI).pathname === "/favicon.ico") return;
  const urls = (icons[d] ??= []);
  if (iconVisibility.get(src) === false || urls.includes(src)) return;
  if (urls.length === 4) {
    const failed = urls.findIndex((url) => iconVisibility.get(url) === false);
    if (failed < 0) return;
    urls.splice(failed, 1);
  }
  urls.push(src);
  // A later catalog page may be the first usable capture of a domain.
  if (triedIcons.has(d)) queueIcons();
}
// Defer until the current paint has attached its badges. Reading the current
// DOM also skips nodes discarded during a pan and covers snapshot links,
// search results and small folders whose catalog is already complete.
function queueIcons() {
  if (iconTimer) return;
  iconTimer = setTimeout(async () => {
    const domains = [];
    for (const badge of document.querySelectorAll(".favicon[data-domain]")) {
      const d = Number(badge.dataset.domain);
      if (badge.firstElementChild || !hosts[d] || hosts[d] === "(no domain)") continue;
      if (triedIcons.has(d)) {
        loadIcon(badge);
        continue;
      }
      triedIcons.add(d);
      domains.push(hosts[d]);
      if (domains.length === 60) break;
    }
    if (!domains.length) {
      iconTimer = null;
      return;
    }
    try {
      // A slow lookup on a large site should not hold up every other
      // visible badge. Keep each request within the host's 30-domain limit.
      const batches = [domains.slice(0, 30), domains.slice(30)].filter((batch) => batch.length);
      await Promise.allSettled(
        batches.map(async (domain) => {
          const result = await readGraph("icons", { domain, fallbacks: "0" });
          for (const [name, urls] of Object.entries(result))
            for (const src of [].concat(urls)) addIcon(hostIndex.get(name), src);
          for (const badge of document.querySelectorAll(".favicon[data-domain]")) loadIcon(badge);
        })
      );
    } finally {
      iconTimer = null;
      queueIcons();
    }
  }, 65);
}
async function load() {
  let started = false;
  const show = async () => {
    $("loading").hidden = true;
    main.hidden = false;
    bind();
    await render();
    started = true;
  };
  if (graphRoute().startsWith("#collection/snapshot/")) await show();
  summaryData = await readGraph("overview");
  for (const node of summaryData.nodes) counts.set(hostId(node.id), node);
  if (summaryData.sampled <= 1024) await morePages();
  else if (scope) scope.dirty = true;
  if (!started) await show();
  else refreshGraph();
  // Start with recorded crawl edges. Only indexed source pages need
  // background reads to add DOM links or verify a backlink.
  let after,
    lastPaint = performance.now();
  do {
    await continueScan();
    if (!catalogDone) {
      const page = await readGraph("catalog", { indexed: 1, after });
      addRecords(page.records);
      after = page.cursor;
      if (page.records.length) {
        indexCatalog();
        scope = scopeOf();
      }
    } else after = null;
    if (catalogDone && all.length <= 32) for (const i of all) if (!scanned.has(i)) pendingSources.add(i);
    const sources = [...pendingSources].reverse();
    for (let start = 0; start < sources.length; start += summaryData.batch) {
      await continueScan();
      const batch = sources.slice(start, start + summaryData.batch).filter((i) => !scanned.has(i) && !requests.has(i));
      if (batch.length) await readSources(batch);
      if (performance.now() - lastPaint > 3000) {
        refreshGraph();
        lastPaint = performance.now();
      }
    }
  } while (after);
  finished = true;
  refreshGraph();
}
load().catch((error) => {
  if (main.hidden) $("loading").textContent = error.message;
  else el($("caption"), "span", "", error.message);
  console.error(error);
});
