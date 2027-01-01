"use strict";
// A srcdoc iframe can follow the OS instead of the embedding admin's
// explicit theme. Keep canvas labels in sync without resetting the graph.
const adminRoot = parent.document.documentElement;
function applyTheme() {
  document.documentElement.style.colorScheme = adminRoot.dataset.theme === "dark" ? "dark" : "light";
  if (layout) paint();
}
const themeObserver = new MutationObserver(applyTheme);
applyTheme();
themeObserver.observe(adminRoot, { attributes: true, attributeFilter: ["data-theme"] });
window.addEventListener("pagehide", (event) => {
  // A cached page still needs its observer when restored with Back.
  if (!event.persisted) themeObserver.disconnect();
});
// The enclosing viewer supplies the list URL, including the active folder and
// search. Every page, file lookup and drill-down uses that same selection.
const panel = $("networkgraph-ui").dataset;
const { searchUrl, snapshot } = panel;
const listParams = new URL(searchUrl || document.baseURI, document.baseURI).searchParams;
const queryField = $("query");
let pendingFilter, filterTimer, filterKey, matched, viewport;
queryField.oninput = () => paint();
$("mode").onchange = () => {
  paint();
  queryField.focus();
};

// Use the same viewport for search and the list link. Indexed URLs without
// a record have no admin row. The fixed root stays on the map for context.
function filterViewport(v, visible, w, h, cx, cy) {
  const inside = (x, y) => x >= 0 && y >= 0 && x <= w && y <= h;
  const domains = !!v.overview;
  const keys = new Map();
  const selection = new Set();
  const q = queryField.value.trim();
  for (const p of visible) {
    const captures = p.captures || p.list;
    const values = domains
      ? counts.get(p.host)?.scope
        ? [counts.get(p.host).scope]
        : []
      : Array.from(captures, (i) => rows[i][0]);
    if (inside(p.sx, p.sy)) for (const key of values) selection.add(key);
    if (q) keys.set(p, values);
  }
  if (v.detail && focus >= 0 && inside(cx, cy)) selection.add(rows[focus][0]);
  const field = domains ? "domains" : "ids";
  // Highlight and icon repaints don't change the selection. Cancel a stale
  // search on pan or typing, and never feed filtered nodes back into it.
  const signature = q && JSON.stringify([field, q, [...selection].sort()]);
  if (filterKey !== signature) {
    clearTimeout(filterTimer);
    pendingFilter?.abort();
    filterKey = signature;
    matched = q && !selection.size ? new Set() : null;
    $("matches").textContent = !q ? "" : selection.size ? "Filtering…" : "No matches";
    if (q && selection.size)
      filterTimer = setTimeout(async () => {
        const { signal } = (pendingFilter = new AbortController());
        try {
          const result = await readGraph(
            "filter",
            {},
            {
              method: "POST",
              signal,
              headers: { "X-CSRFToken": panel.csrf },
              body: new URLSearchParams({ q, [field]: [...selection].join(",") }),
            }
          );
          if (signal.aborted) return;
          matched = new Set(result.matches);
          $("matches").textContent = matched.size ? "" : "No matches";
          paint();
        } catch {
          if (!signal.aborted) $("matches").textContent = "Couldn’t apply filter";
        }
      }, 300);
  }
  // Highlight keeps the same hit targets and geometry. The list action
  // still opens exactly the matching snapshots in either mode.
  const highlight = $("mode").value === "highlight";
  v.matches = matched && highlight ? new Set() : null;
  if (matched) {
    for (const [p, values] of keys) {
      if (values.some((key) => matched.has(key))) v.matches?.add(p);
      else if (!highlight) visible.delete(p);
    }
    if (!highlight) v.visible = v.visible.filter((p) => visible.has(p));
    for (const key of selection) {
      if (!matched.has(key)) selection.delete(key);
    }
  }
  const listButton = $("visibleList");
  if (matched) {
    const unit = domains ? "domain" : "snapshot";
    $("matches").textContent = selection.size ? num(selection.size) + " " + unit + (selection.size === 1 ? "" : "s") : "No matches";
  }
  const label = q ? "View matches" : "View visible snapshots";
  if (listButton.lastChild.textContent !== label) listButton.lastChild.textContent = label;
  viewport = { domains, selection, q };
  $("visibleList").disabled = !selection.size || (!!q && !matched);
}
function adminList() {
  const list = new URL(panel.listUrl, document.baseURI);
  list.searchParams.set("view", "list");
  return list;
}
$("visibleList").onclick = () => {
  const { domains, selection, q } = viewport;
  const list = adminList(),
    params = list.searchParams;
  if (domains) {
    // Multiple domain filters intersect. Preserve a folder, crawl or search
    // used to seed the map, even if it already restricts these same sites.
    for (const [key, value] of listParams) if (!["view", "p", "page", "o"].includes(key)) params.append(key, value);
    params.append("domain", [...selection].join(","));
    if (q) {
      const seed = params.get("q");
      params.set("q", seed ? "(" + seed + ") AND (" + q + ")" : q);
      params.set("search_mode", "query");
    }
  } else {
    params.set("id__in", [...selection].join(","));
  }
  parent.location.assign(list.href);
};
let actionKey;
function updateActions(v) {
  if (!v) {
    // A previous request must not repaint the old map during navigation.
    clearTimeout(filterTimer);
    pendingFilter?.abort();
    filterKey = matched = null;
    $("matches").textContent = "";
    $("visibleList").disabled = true;
  }
  const selected = v?.selected;
  const i = selected?.i >= 0 && selected.host == null ? selected.i : v?.detail && !selected ? focus : -1;
  const d = i >= 0 ? rows[i][1] : selected?.host ?? selected?.entry?.d ?? v?.focused?.host ?? v?.d;
  const pattern = counts.get(d)?.scope;
  const onSite =
    v && v === domainView && !v.levels.length && !selected && (showAux || (!v.hasAssets && !domainCursors.get(d)));
  const centered = v?.overview && clusterIndex == null && zo === 1;
  const key = [i, d, pattern, onSite, centered].join("/");
  if (actionKey === key) return;
  actionKey = key;
  const open = $("openFocus");
  open.hidden = i < 0 && !pattern;
  if (i >= 0) {
    open.href = new URL(panel.snapshotUrl.replace("SNAPSHOT_ID", rows[i][0]), document.baseURI);
    open.textContent = "Open Snapshot";
    open.title = url(i);
  } else if (pattern) {
    const list = adminList();
    list.searchParams.set("sidebar", "domains");
    list.searchParams.set("domain", pattern);
    list.searchParams.set("domain_label", hosts[d]);
    open.href = list.href;
    open.textContent = "Open Domain";
    open.title = hosts[d];
  }
  $("collection").hidden = !pattern || centered;
  $("collection").onclick = () => navigate(route() + "?" + new URLSearchParams({ center: hosts[d] }));
  $("sitePages").hidden = !pattern || onSite;
  $("sitePages").onclick = () => {
    // Use the existing map immediately when possible, without repartitioning it.
    if (v.overview && clusterIndex == null) {
      showAux = true;
      return zoomDomain(d);
    }
    navigate(route() + "?" + new URLSearchParams({ zoom: hosts[d], all: "1" }));
  };
}
async function readGraph(scan, params = {}, init) {
  const url = new URL("data/", document.baseURI);
  url.searchParams.set("scan", scan);
  if (searchUrl) url.searchParams.set("search_url", searchUrl);
  for (const [k, value] of Object.entries(params)) {
    for (const v of [].concat(value)) if (v) url.searchParams.append(k, v);
  }
  const res = await fetch(url, init);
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
let scanCollection = false,
  finished = false,
  resumeScan,
  catalogDone = false;
const requests = new Map(),
  opened = new Set(),
  resolved = new Set();
const checkedHTML = new Set();
// Text references count as links but do not prove HTML was already read.
const hasAnchors = (i) => rowsFor(i).some((u) => domLink(u) && u[5] !== "parse_txt_urls");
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
    const compact = !resolve && !catalogDone && rows[i][1] !== aggregate;
    const external = new Set();
    const items = [];
    for (const [raw, domain, method] of targets) {
      const u = address(raw);
      if (!u || u.href === urlGroup[i]) continue;
      const d = hostId(domain || u.hostname);
      if (compact && !counts.has(d) && !byFamily.has(aliases[u.href] ?? u.href)) {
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
  if (scanned.has(i) && (catalogDone || resolved.has(i)) && (checkedHTML.has(i) || hasAnchors(i))) return;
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
  // Both requests are scoped to the same capture and independently
  // update the index. A cold URL should pay one round trip for them.
  await Promise.all([loadRoot(rows[i][0]), loadLinks(i)]);
}
// Search once per focused domain. The same reverse index serves its pages,
// so switching between the map and a snapshot needs no second lookup.
const incomingSearches = new Map();
let searchAvailable = true;
async function loadIncoming(d) {
  if (finished || !searchAvailable || catalogDone) return;
  if (!/^[\w.-]+$/.test(hosts[d])) {
    incomingSearches.set(d, true);
    refreshGraph();
    return;
  }
  if (incomingSearches.has(d)) return;
  incomingSearches.set(d, false);
  try {
    const page = await readGraph("search", { domain: hosts[d] });
    if (page.available === false) {
      searchAvailable = false;
      resumeScan?.();
      return;
    }
    addRecords(page.records);
    indexCatalog();
    scope = scopeOf();
    const batch = page.records.map((r) => byID.get(r.id)).filter((i) => !scanned.has(i) && !requests.has(i));
    await overviewReady;
    const size = summaryData.batch;
    for (let n = 0; n < batch.length; n += size) {
      await readSources(batch.slice(n, n + size));
      if (paused || (domainView?.d !== d && (!inDetail() || focusDomain() !== d))) {
        incomingSearches.delete(d);
        return;
      }
      if (n === 0) refreshGraph();
    }
    incomingSearches.set(d, true);
  } catch (error) {
    incomingSearches.delete(d);
    searchAvailable = false;
    resumeScan?.();
    throw error;
  } finally {
    if (domainView?.d === d || (inDetail() && focusDomain() === d)) refreshGraph();
  }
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
  if (!scope || reading || paused) return;
  if (dragging || dialog.open) {
    // A targeted search can be the last read. Deliver its result after
    // interaction, even when the collection scanner is suspended.
    const target = dialog.open ? dialog : window;
    target.addEventListener(dialog.open ? "close" : "pointerup", refreshAfterInteraction, { once: true });
    return;
  }
  if (inDetail()) {
    const done = !discovery?.loading && (finished || incomingSearches.get(focusDomain()) === true);
    const settled = done && !discovery?.done;
    if (discovery) discovery.done = done;
    if (scope.dirty) scope = scopeOf();
    if (!cachedLinks) {
      draw();
      return;
    }
    const next = focusedLinks();
    // An unrelated scan batch must not detach the currently inspected
    // arrow. Repaint when its links or their archive status actually change.
    if (
      !settled &&
      cachedLinks.length === next.length &&
      next.every((e, i) => {
        const old = cachedLinks[i];
        return e.s === old.s && e.t === old.t && e.u === old.u && e.status === old.status && e.u?.[7] === old.u?.[7];
      })
    )
      return;
    cachedLinks = next;
    if (!branch && !discovery?.hadLinks && cachedLinks.some((e) => e.kind === "links" && !background(e.u))) {
      relation = "links";
      showAux = false;
      discovery.hadLinks = true;
    }
    draw();
  } else if (domainView && !openingDomain && !anim) {
    refreshDomain(domainView).catch(reportReadError);
  } else if (canRefreshMap()) {
    const scene = layout;
    if (scene?.refreshing || scene?.arranging) return;
    if (scope.dirty) scope = scopeOf();
    // Page links can first become available after the initial crawl map.
    if (scene?.graph) {
      // Repartitioning even occasionally can move a pointer target across
      // the screen. Keep the fitted nodes and their hit boxes until Fit or
      // navigation. New evidence still updates arrows and incident counts.
      const records = scope.combined;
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
      graph.summary = null;
      graph.pairs = records.size;
      paintGraph(graph, true);
    } else if (scope.total) {
      render();
    }
  }
}
function refreshAfterInteraction() {
  refreshGraph();
}
async function continueScan() {
  // A focused view already has a scoped search. Reserve sequential
  // manifest reads for the overview and small, fully loaded selections.
  while (
    paused ||
    (searchAvailable && !catalogDone && (!scanCollection || inDetail() || options().has("zoom") || options().has("domain")))
  )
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
let summaryData, overviewReady, cursor, catalogRequest;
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
// Advance just this site's keyset and indexed manifests. A broad site
// must not delay the first graph or start a scan of every other site.
async function loadDomainLinks(d, id) {
  if (discovery.loading) return;
  discovery.loading = true;
  const active = () => renderID === id && !paused;
  let last = performance.now();
  try {
    while (active() && !catalogDone) {
      const ids = scope.byHost.get(d).filter((i) => pendingSources.has(i) && !requests.has(i));
      for (let n = 0; n < ids.length && active(); n += 8) {
        await readSources(ids.slice(n, n + 8));
        if (active() && (n === 0 || performance.now() - last > 2500)) {
          refreshGraph();
          last = performance.now();
        }
      }
      if (!active() || !domainCursors.get(d)) break;
      await domainPage(d, true);
    }
  } finally {
    if (renderID === id) {
      discovery.loading = false;
      refreshGraph();
    }
  }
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
  if (!summaryData || !active()) return;
  if (!catalogDone && !domainCursors.has(d)) {
    await domainPage(d);
    if (!active()) return;
    await refreshDomain(domainView);
  }
  // Paint the first catalog window immediately. Only an explicit request
  // for all URLs should keep reading the site's indexed pages on its own.
  if (showAux && domainCursors.get(d)) {
    while (active() && !paused && domainCursors.get(d)) await domainPage(d, true);
    if (!active()) return;
    await refreshDomain(domainView);
  }
  const ids = scope.byHost.get(d) || [];
  if (!ids.length) return;
  loadIncoming(d).catch(reportReadError);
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
  if (!active()) return;
  // One representative per URL first. Bound interactive reads even for
  // very large sites; the ongoing scan supplies the remaining references.
  const sources = new Set();
  for (const p of domainView.pages.values()) {
    if (p.list.some(hasAnchors)) continue;
    const i =
      p.list.find((i) => pendingSources.has(i) && !requests.has(i)) ??
      p.list.find((i) => stored(i) && !requests.has(i) && !checkedHTML.has(i));
    if (i != null) sources.add(i);
    if (sources.size >= batch * 3) break;
  }
  const queue = [...sources];
  for (let n = 0; active() && n < queue.length; n += batch) {
    const chunk = queue.slice(n, n + batch).filter((i) => !checkedHTML.has(i) && !requests.has(i) && !hasAnchors(i));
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
  // The first zoom out needs domain counts even if the snapshot is
  // already visible. Fetch both independently so neither waits for the other.
  const direct = graphRoute().startsWith("#collection/snapshot/");
  overviewReady = readGraph("overview").then((data) => {
    summaryData = data;
    for (const node of data.nodes) counts.set(hostId(node.id), node);
    if (scope) scope.dirty = true;
  });
  await Promise.all([overviewReady, direct && show()]);
  // The overview already covers every domain and crawl edge. Don't
  // stream an entire large library of manifests into every open tab.
  // Focused pages still read their own incoming and outgoing links.
  scanCollection = summaryData.sampled <= 1024;
  if (summaryData.sampled <= 128) await morePages();
  if (!started) await show();
  else refreshGraph();
  // Reuse the primary-key cursor. Asking for indexed pages across the
  // entire collection scans the file inventory before returning one page.
  // Each bounded result already identifies pages with saved URL data.
  let lastPaint = performance.now();
  do {
    await continueScan();
    if (!catalogDone) await morePages();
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
  } while (!catalogDone);
  finished = true;
  refreshGraph();
}
load().catch((error) => {
  if (main.hidden) $("loading").textContent = error.message;
  else $("caption").textContent = error.message;
  console.error(error);
});
