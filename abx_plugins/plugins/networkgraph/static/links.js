"use strict";
let linkFilter = "all",
  relation = "links",
  cachedLinks,
  clusterIndex = null;
const aliases = Object.create(null),
  proofs = Object.create(null);
const family = (i) => aliases[urlGroup[i]] ?? urlGroup[i];
const byFamily = new Map();
const byURL = new Map(),
  reverseLinks = new Map();
const stored = (i) => i >= 0 && rows[i][4] === "sealed" && rows[i][3] > 0;
const typeName = { archived: "Archived", record: "Record only", indexed: "Index only" };
const typeColor = { archived: "#007769", record: "#bd6717", indexed: "#536da0" };
const statusOf = (i) => (i < 0 ? "indexed" : stored(i) ? "archived" : "record");
const pageLink = (method) => method === "parse_dom_outlinks" || method === "parse_txt_urls" || method.endsWith(".html");
const domLink = (u) => pageLink(u[5]);
const scanned = new Set(),
  linkCounts = [];
// Keep the inputs outside #points. Replacing that layer with each layout
// would drop the caret while typing or receiving another batch of links.
const linkFields = { in: document.getElementById("inlinks"), out: document.getElementById("outlinks") };
function filterLinks() {
  if (branch) branch.offset = 0;
  draw();
}
function resetLinks() {
  for (const field of Object.values(linkFields)) {
    field.value = "";
    field.hidden = true;
  }
  branch = null;
  cachedLinks = null;
  relation = "links";
}
function focusedLinks() {
  if (aggregate == null) return directLinks(focus);
  // Each capture contributes its own outgoing references. Look up the
  // incoming list only once per redirect family, even with many captures.
  const seen = new Set();
  const links = [];
  for (const i of scope.byHost.get(aggregate)) {
    const key = family(i);
    for (const e of directLinks(i, !seen.has(key))) links.push(e);
    seen.add(key);
  }
  return links;
}
function directLinks(i, incoming = true) {
  const items = [],
    seen = new Map();
  function add(s, t, u, dir, kind) {
    const other = dir === "in" ? s : t;
    // Multiple anchors to variants are one connection, but retain every
    // original target and extraction method for review and CSV export.
    const key = u && u[7] != null ? [s, u[7], kind, dir].join("/") : null;
    if (key && seen.has(key)) {
      const e = seen.get(key);
      e.variants.push(u);
      if (background(e.u) && !background(u)) {
        e.u = u;
        if (dir === "out") e.text = u[1] + u[2];
      }
      return;
    }
    const e = {
      s,
      t,
      u,
      dir,
      kind,
      other,
      status: statusOf(other),
      d: other >= 0 ? rows[other][1] : u[0],
      text: dir === "out" && u ? u[1] + u[2] : url(other),
    };
    if (key) {
      seen.set(key, e);
      e.variants = [u];
    }
    items.push(e);
  }
  for (const u of rowsFor(i)) if (u[7] !== family(i)) add(i, u[3], u, "out", domLink(u) ? "links" : "other");
  for (const { i: s, u } of (incoming && reverseLinks.get(family(i))) || [])
    if (scope.keep.has(s) && s !== i && family(s) !== u[7]) add(s, i, u, "in", domLink(u) ? "links" : "other");
  const parent = rows[i][2];
  // The parent can be the only incoming evidence even when a page has
  // many outgoing links. Prefer its saved link when both are present.
  if (scope.keep.has(parent) && !items.some((e) => e.dir === "in" && e.s === parent && e.kind === "links"))
    add(parent, i, null, "in", "crawl");
  for (const child of children.get(i) || []) if (scope.keep.has(child)) add(i, child, null, "out", "crawl");
  return items;
}
function redirected(e) {
  return e.u?.[7] != null && (e.variants || [e.u]).every((u) => u.exact < 0 || urlGroup[u.exact] !== urlGroup[e.t]);
}
// A click always follows an archived endpoint within the graph. An
// indexed-only URL has no capture to open, so keep its path highlighted.
function followLink(e, key) {
  if (dialog.open) dialog.close();
  const i = e.other ?? e.s;
  if (i >= 0 && i !== focus) {
    page(i);
    return;
  }
  if (key == null) {
    branch = { d: e.d, dir: e.dir };
    rebuild();
    return;
  }
  if (layout.graph) {
    layout.graph.selected = layout.graph.nodes.get(key);
    paint();
  }
}
let branch = null;
function zoomFromSnapshot() {
  if (parent.history.state?.networkgraph) return goBack();
  navigate(route() + "?zoom=" + encodeURIComponent(hosts[focusDomain()]));
}
function focusLinks(next) {
  branch =
    branch && next && branch.dir === next.dir && branch.d === next.d && branch.redirect === next.redirect ? null : next;
  rebuild();
}
function linkRow(p, e) {
  const sources = e.dir === "out" && e.u?.[6] ? referenced.get(e.u[6]).length - 1 : 0;
  const hint =
    e.variants?.length > 1
      ? num(e.variants.length) + " URL variants"
      : redirected(e)
      ? "Via redirect · " + e.u[1] + e.u[2]
      : sources
      ? num(sources) + " other source" + (sources === 1 ? "" : "s")
      : e.u?.[5] || "Crawl";
  const b = result(p, e.text, hint, typeName[e.status], () => followLink(e), e.d);
  b.classList.add(e.status);
  b.title = e.text + " · " + (e.u?.[5] || "Crawl");
}
function inspectEdge(v, edge) {
  // A summary arrow is a list of real ordered pairs. Drill into the
  // scoped source domain only on demand, never scan the archive on hover.
  const { a, b } = edge;
  if (edge.items) {
    const e = edge.items[0];
    // A later hop belongs to its own source, outside the two direct
    // counts. Open that neighborhood before filtering its references.
    if (a !== v.root && b !== v.root) return page(e.dir === "out" ? e.s : e.t);
    const field = linkFields[e.dir];
    field.value = v.pages ? e.text : hosts[e.d];
    filterLinks();
    field.focus();
    field.select();
    return;
  }
  if (a.host != null && b.host != null) {
    const pairs = edge.pairs || [edge];
    const label = (e) => hosts[e.a.host] + " → " + hosts[e.b.host];
    browse(pairs.length > 1 ? num(pairs.length) + " domain pairs" : "Connection", pairs.length > 1 ? "Search domains" : "", pairs,
      (box, e) => result(box, label(e), e.crawl ? "Crawl" : "Page links", num(e.sources) + (e.sources === 1 ? " page" : " pages"), () => {
        dialog.close();
        navigate(domainRoute(e.a.host) + "?" + new URLSearchParams({ dir: "out", host: hosts[e.b.host] }));
      }, e.a.host), label);
    return;
  }
  const source = edge.s ?? a.i;
  if (source == null || source < 0) return;
  const links = directLinks(source, false).filter(e =>
    b.host != null ? e.d === b.host : (e.t >= 0 ? family(e.t) : e.u?.[6]) === b.key
  );
  if (links.length) linkList(links, name(source));
}
function linkText(e) {
  // An incoming connection is searched by its source. Searching every
  // destination variant would match the focused URL on every inlink.
  const variants = e.dir === "out" && e.variants ? e.variants.map((u) => u[1] + u[2]) : [];
  return [e.text, hosts[e.d], e.other >= 0 ? name(e.other) : "", e.u?.[5] || "Crawl", ...variants].join(" ");
}
function linkList(list, title) {
  browse(
    title + " · " + num(list.length),
    "Find a URL, title or extraction method",
    list,
    linkRow,
    linkText
  );
}
let targetDepth = 3,
  paused = false,
  expandTimer;
// Read at most one archived extraction at a time. A navigation, filter
// or pause cancels the next read. No live destinations are contacted.
function expandLater(next, level) {
  const control = $("pause"),
    scene = layout,
    id = renderID;
  control.hidden = false;
  control.textContent = paused ? "Resume" : "Pause";
  control.title = (paused ? "Resume" : "Pause") + " graph expansion";
  if (paused) return;
  expandTimer = setTimeout(
    async () => {
      if (id !== renderID || scene !== layout || paused) return;
      if (next != null) {
        try {
          await loadLinks(next);
        } catch {
          linkCounts[next] = null;
        }
        if (id !== renderID || scene !== layout || paused) return;
        cachedLinks = focusedLinks();
      }
      depth = level;
      draw();
    },
    depth === 1 ? 1350 : 650
  );
}
let discovery;
// Build the induced neighborhood. The selected root touches everything,
// so including it in Leiden would drown out links between neighbors.
// Use the same worker, evidence weights and packing as the collection.
async function linkMap(scene, lanes, max, previous, matchingPages) {
  const { w, h } = scene;
  const nodes = new Map(),
    links = [],
    observations = [],
    index = new Map();
  // Changing from URLs to domains mid-stream replaces every hit target.
  // Only expand small, direct neighborhoods automatically. A later hop
  // must point at the referring page, even when its domain has many URLs.
  const pages = matchingPages ?? previous?.pages ?? (branch?.d != null || (aggregate == null && lanes.every((l) => l.size <= 8)));
  const root = { key: "root", r: 22, degree: 0, arcs: [] };
  const connect = (a, b, crawl, n = 1, weight = 1) => {
    if (!a || !b || a === b) return;
    const edge = { a, b, crawl, weight, sources: n };
    a.arcs.push(edge);
    b.arcs.push(edge);
    if (a !== root && b !== root) {
      links.push(edge);
      observations.push([index.get(a), index.get(b), weight, n, crawl ? n : 0, crawl ? 0 : n]);
    }
    return edge;
  };
  const contexts = new Map(),
    via = new Map([["root", root]]);
  for (const [side, lane] of lanes.entries()) {
    const endpoints = new Map();
    for (const g of lane.values()) {
      for (const e of g.items) {
        const key = pages ? (e.other >= 0 ? family(e.other) : e.u[6]) : g.d;
        if (!endpoints.has(key)) endpoints.set(key, { key, g, e, items: [], crawl: true, captures: new Set() });
        const endpoint = endpoints.get(key);
        endpoint.items.push(e);
        if (e.other >= 0) endpoint.captures.add(e.other);
        if (e.kind !== "crawl") endpoint.crawl = false;
        if (endpoint.e.other < 0 && e.other >= 0) endpoint.e = e;
      }
    }
    const ranked = [...endpoints.values()].sort(
      (a, b) =>
        a.g.level - b.g.level ||
        Number(previous?.nodes.has(b.key)) - Number(previous?.nodes.has(a.key)) ||
        Number(b.e.other >= 0) - Number(a.e.other >= 0) ||
        b.items.length - a.items.length
    );
    const offset = branch?.offset || 0;
    if (branch && ranked.length > max) branch.total = ranked.length;
    for (const { key, g, e, items, crawl, captures } of ranked.slice(offset, offset + max)) {
      const count = items.length;
      const parent = pages && g.level > 1 ? nodes.get(family(side ? e.s : e.t)) : via.get(g.via);
      if (!parent) continue;
      let p = nodes.get(key);
      if (!p) {
        p = {
          key,
          host: pages ? null : g.d,
          i: e.other,
          list: [],
          arcs: [],
          entry: e,
          via: parent === root ? null : parent.key,
          count: 0,
          path: pages && e.other < 0 ? e.text : null,
          community: -1,
        };
        nodes.set(key, p);
        index.set(p, index.size);
      }
      if (parent === root) p.via = null;
      p.count += count;
      p.list.push(...captures);
      p[side ? "out" : "in"] = count;
      via.set((side ? "o" : "i") + g.d, p);
      const edge = connect(side ? parent : p, side ? p : parent, crawl, count);
      if (edge) edge.items = items;
      // Shared source or target pages are evidence for grouping, not
      // arrows between the domains. Bound the projection at large hubs.
      if (aggregate != null && g.level === 1) {
        for (const item of pages ? [e] : g.items.slice(0, 32)) {
          const context = family(side ? item.s : item.t);
          if (!contexts.has(context)) contexts.set(context, new Set());
          contexts.get(context).add(p);
        }
      }
    }
  }
  const points = [...nodes.values()];
  if (pages) {
    distinguishPages(points.filter((p) => p.i >= 0));
    // Keep the full URL in the hover details. Repeating the same hostname
    // in every label cuts off the path that distinguishes adjacent links.
    const oneDomain = branch?.d != null || (matchingPages && new Set(points.map((p) => p.entry.d)).size === 1);
    for (const p of points)
      if (p.path && (oneDomain || p.entry.d === focusDomain())) p.caption = p.entry.u[2] || "/";
    for (const p of points)
      if (p.i >= 0)
        for (const u of rowsFor(p.i)) if (domLink(u) && !background(u)) connect(p, nodes.get(u[7] ?? u[6]), false);
  } else {
    // Same-domain links already run through the root. Drawing its
    // collection-wide edges again creates a misleading second hub.
    for (const e of domainEdges(scope.combined)) {
      if (e.a === focusDomain() || e.b === focusDomain()) continue;
      connect(nodes.get(e.a), nodes.get(e.b), !scope.links.has(pairKey(e.a, e.b)), e.sources, e.strength);
    }
  }
  const diversity = points.map((p) => counts.get(p.host)?.hosts || 1);
  if (pages)
    for (const members of pageTerms(points).values()) {
      const j = diversity.length;
      diversity.push(1);
      for (const p of members) observations.push([j, index.get(p), 0.3 / Math.sqrt(members.length), 1, 0, 1]);
    }
  for (const members of contexts.values()) {
    if (members.size < 2 || members.size > 32) continue;
    const j = diversity.length;
    diversity.push(1);
    for (const p of members) observations.push([j, index.get(p), 1 / members.size, 1, 0, 1]);
    if (diversity.length >= points.length + 256) break;
  }
  const data = observations.length && (await solve({ count: diversity.length, edges: observations, hosts: diversity }));
  if (scene !== layout) return;
  for (const [i, p] of points.entries()) {
    p.degree = p.arcs.length;
    p.priority = Math.log2(1 + p.count) + (data ? data.power[i] : 0);
    p.size = Math.min(2.35, 1.35 + p.priority / 10);
    p.community = data ? data.primary[i] : pages ? p.entry.d : Number(!!p.out);
    if (data) p.group = { mix: data.mix[i].map(([k, share]) => ({ k, share })) };
  }
  if (data) links.forEach((edge, i) => (edge.weight = data.direct[i]));
  const breadth =
    previous?.breadth ?? (aggregate != null && !branch ? Infinity : Math.max(500, Math.sqrt(nodes.size) * 156));
  const tree = points.length ? await layoutGraph(points, links, [w, h]) : d3.quadtree();
  if (scene !== layout) return;
  // The focus is deliberately absent from Leiden. Reserve it in the
  // physical layout instead, and keep later hops near their actual parent.
  const { forceSimulation, forceCollide, forceX, forceY } = await physics;
  if (scene !== layout) return;
  const width = Math.max(1, Math.min(w - 82, breadth * 1.4));
  const height = Math.max(1, Math.min(h - 194, breadth));
  const space = Math.min(width, height);
  const radius = Math.max(21, Math.min(64, Math.sqrt((width * height) / Math.max(1, points.length)) * 0.27));
  const positions = new Map();
  const particles = [];
  for (const p of points) {
    const old = previous?.nodes.get(p.key);
    let x = p.x * width,
      y = p.y * height;
    const via = positions.get(p.via);
    if (via) {
      // A late leaf belongs beside its hub even if that hub was pinned
      // far from the positions in the worker's fresh solution.
      const angle = Math.atan2(y - via.y, x - via.x);
      x = via.x + 2 * radius * Math.cos(angle);
      y = via.y + 2 * radius * Math.sin(angle);
      if (p.degree === 1) p.community = via.p.community;
    }
    const node = { p, x, y, r: radius };
    if (old) {
      node.fx = node.x = old.x * width;
      node.fy = node.y = old.y * height;
    }
    positions.set(p.key, node);
    particles.push(node);
  }
  if (particles.some((n) => n.fx == null)) {
    const center = { fx: 0, fy: 0, r: Math.max(45, Math.min(space * 0.22, 135)) };
    const sim = forceSimulation([...particles, center])
      .stop()
      .force("x", forceX((n) => n.x).strength(0.18))
      .force("y", forceY((n) => n.y).strength(0.18))
      .force("collide", forceCollide((n) => n.r).iterations(3));
    for (let tick = 0; tick < 32; tick++) {
      sim.tick();
      for (const n of particles)
        if (n.fx == null) {
          n.x = clamp(n.x, -width * 0.47, width * 0.47);
          n.y = clamp(n.y, -height * 0.47, height * 0.47);
        }
    }
    for (const { p, x, y, fx } of particles)
      if (fx == null) {
        tree.remove(p);
        p.x = x / width;
        p.y = y / height;
        tree.add(p);
      }
  }
  // Community indices are local to each Leiden run. Carry colors across
  // batches by matching the members, not the worker's numeric labels.
  const colors = new Map();
  let next = 0;
  for (const p of points) {
    const old = previous?.nodes.get(p.key);
    if (!old) continue;
    next = Math.max(next, old.community + 1);
    if (!colors.has(p.community)) colors.set(p.community, old.community);
  }
  // Keep existing hit targets fixed as more manifests arrive. Reuse the
  // same node objects because drag and hover listeners reference them.
  for (const p of points) {
    const old = previous?.nodes.get(p.key);
    if (!old) {
      if (!colors.has(p.community)) colors.set(p.community, next++);
      p.community = colors.get(p.community);
      continue;
    }
    tree.remove(p);
    const { x, y, community } = old;
    old.caption = p.caption;
    Object.assign(old, p, { x, y, community });
    for (const edge of p.arcs) {
      if (edge.a === p) edge.a = old;
      if (edge.b === p) edge.b = old;
    }
    tree.add(old);
    nodes.set(p.key, old);
  }
  for (const p of nodes.values()) {
    for (const band of p.group?.mix || []) band.k = colors.get(band.k) ?? band.k;
  }
  if (previous?.hot && !nodes.has(previous.hot.key)) previous.hot = previous.held = null;
  scene.graph = Object.assign(previous || {}, {
    d: focusDomain(),
    detail: true,
    searching: matchingPages != null,
    pages,
    nodes,
    tree,
    root,
    grouped: true,
    x: w / 2,
    y: h / 2,
    base: 1,
    breadth,
    px: 0,
    py: 0,
    total: nodes.size,
  });
}
function detailGraph(previous) {
  const { w, h, small } = layout,
    top = $("direct");
  if (!cachedLinks) {
    cachedLinks = focusedLinks();
    if (!cachedLinks.some((e) => e.kind === "links" && !background(e.u))) {
      relation = cachedLinks.some((e) => e.kind === "crawl")
        ? "crawl"
        : cachedLinks.some((e) => e.kind === "other")
        ? "other"
        : "links";
      if (relation === "other") showAux = true;
    }
  }
  const matches = (e) => e.kind === relation || (e.kind === "crawl" && e.dir === "in");
  const valid = (e) => (matches(e) ? showAux || !e.u || !background(e.u) : showAux && e.kind !== "crawl");
  const direct = cachedLinks.filter((e) => e.kind !== "crawl" || matches(e));
  const query = {
    in: branch?.dir === "out" ? "" : linkFields.in.value.trim().toLowerCase(),
    out: branch?.dir === "in" ? "" : linkFields.out.value.trim().toLowerCase(),
  };
  const searching = query.in || query.out;
  // Filter the underlying references before grouping. A matching path
  // inside a large domain must remain discoverable beyond the node cap.
  const visible = direct.filter((e) => {
    if (!valid(e)) return false;
    const q = query[e.dir];
    // An arrow represents an exact domain. Substring matching here
    // would also include unrelated domains with a common prefix.
    if (q && hostIndex.has(q)) return hosts[e.d] === q;
    return !q || linkText(e).toLowerCase().includes(q);
  });
  const filtered = visible.filter((e) => linkFilter === "all" || e.status === linkFilter);
  const redirects = filtered.filter((e) => e.dir === "in" && redirected(e));
  const items = branch
    ? filtered.filter(
        (e) =>
          (!branch.dir || e.dir === branch.dir) &&
          (branch.d == null || e.d === branch.d) &&
          (!branch.redirect || redirected(e))
      )
    : filtered;
  if (branch) $("back").disabled = false;
  const incoming = items.filter((e) => e.dir === "in"),
    outgoing = items.filter((e) => e.dir === "out");
  $("filter").hidden = !showAux && !direct.some((e) => !valid(e) || (e.u && background(e.u)));
  $("filter").textContent = showAux ? "Hide noise" : "Show all URLs";
  top.replaceChildren();
  for (const key of ["archived", "record", "indexed"]) {
    const list = visible.filter(
      (e) =>
        e.status === key &&
        (!branch ||
          ((!branch.dir || e.dir === branch.dir) &&
            (branch.d == null || branch.d === e.d) &&
            (!branch.redirect || redirected(e))))
    );
    const b = btn(
      top,
      typeName[key] + " " + num(list.length),
      () => {
        if (branch) branch.offset = 0;
        linkFilter = linkFilter === key ? "all" : key;
        rebuild();
      },
      "status " + key + (linkFilter === key ? " active" : "")
    );
    b.disabled = !list.length && linkFilter !== key;
    b.title = {
      archived: "Sealed captures with saved output",
      record: "Snapshot record without confirmed saved output",
      indexed: "Discovered URLs with no matching snapshot",
    }[key];
    b.setAttribute("aria-pressed", String(linkFilter === key));
  }
  if (branch) branch.total = 0;
  const lanes = [new Map(), new Map()];
  const add = (e, lev, via) => {
    const lane = lanes[e.dir === "in" ? 0 : 1];
    if (!lane.has(e.d)) lane.set(e.d, { d: e.d, items: [], level: lev, via });
    lane.get(e.d).items.push(e);
  };
  for (const e of items) add(e, 1, "root");
  // Breadth-first expansion uses only observed references in the matching
  // direction. Counts above always describe the selected page itself.
  const visited = new Set(aggregate == null ? [focus] : scope.byHost.get(aggregate));
  let frontier = items,
    examined = 0;
  for (let lev = 2; !branch && !searching && lev <= targetDepth; lev++) {
    // Alternate directions so a large inbound lane cannot exhaust the
    // whole budget before the first outgoing page has been considered.
    const ins = frontier.filter((e) => e.dir === "in"),
      outs = frontier.filter((e) => e.dir === "out");
    const next = [];
    let unread = null;
    for (let j = 0; j < Math.max(ins.length, outs.length) && examined < 36; j++) {
      for (const prior of [outs[j], ins[j]]) {
        if (!prior || examined >= 36) continue;
        const i = prior.other;
        if (i < 0 || !scope.keep.has(i) || visited.has(i)) continue;
        visited.add(i);
        examined++;
        if (prior.dir === "out" && relation === "links" && !scanned.has(i) && linkCounts[i] !== null) {
          unread ??= i;
          continue;
        }
        for (const e of directLinks(i)) {
          if (
            e.dir !== prior.dir ||
            !valid(e) ||
            visited.has(e.other) ||
            (linkFilter !== "all" && e.status !== linkFilter)
          )
            continue;
          if (lanes[e.dir === "in" ? 0 : 1].has(e.d)) continue;
          next.push(e);
          if (lev <= depth) add(e, lev, (prior.dir === "in" ? "i" : "o") + prior.d);
          else break;
        }
      }
    }
    if (unread != null || (lev > depth && next.length)) {
      expandLater(unread, lev);
      break;
    }
    if (!next.length) break;
    frontier = next;
  }
  const max = Math.min(105, Math.max(12, Math.floor((w * h) / 28000)));
  for (const side of lanes.keys()) {
    const dir = side ? "out" : "in";
    const field = linkFields[dir];
    field.hidden = !!branch?.dir && branch.dir !== dir;
    if (field.hidden) continue;
    const list = side ? outgoing : incoming;
    const direction = side ? "Outgoing" : "Incoming";
    // Match the active filters and count each referring URL once, even
    // if several captures contain the same link.
    const n = side ? list.length : new Set(list.map((e) => family(e.s))).size;
    const noun = side ? "outlink" : "inlink";
    const target = side ? "" : aggregate == null ? " to this URL" : " to this domain";
    let count = num(n) + " " + noun + (n === 1 ? "" : "s") + target + " found";
    if (relation === "crawl" && !showAux) count += " via crawl";
    if (!n && !query[dir] && relation === "links" && !branch && linkFilter === "all") {
      if (!side && !discovery?.done && !paused) count = "Checking inlinks…";
      if (side && aggregate == null && linkCounts[focus] == null) count = "Outlinks unavailable";
    }
    const title = btn($("points"), count, () => focusLinks(branch ? null : { dir: side ? "out" : "in" }), "laneTitle");
    title.disabled = !list.length;
    title.title =
      direction +
      (n < list.length ? " · " + num(list.length) + (aggregate == null ? " captures" : " links") : "") +
      " · " +
      num(list.filter((e) => e.status === "archived").length) +
      " archived · " +
      num(list.filter((e) => e.status === "indexed").length) +
      " index only";
    title.style.left = (side ? 0.77 : 0.23) * w + "px";
    if (small) title.style.cssText += ";width:max-content;max-width:45%;white-space:normal";
  }
  // Show the matching URLs themselves when they fit. Restore domain
  // grouping when clearing the query, without moving the camera.
  const pages = searching ? Math.max(incoming.length, outgoing.length) <= max : null;
  if (previous && (previous.searching !== !!searching || (searching && pages !== previous.pages))) {
    previous = null;
    sprites.clear();
    $("detail").replaceChildren();
  }
  layout.ready = linkMap(layout, lanes, max, previous, pages);
  if (!items.length) {
    blank(
      cachedLinks.length
        ? "No links under these filters"
        : !discovery?.done && !paused
        ? "Checking backlinks…"
        : "No indexed connections"
    );
    if (searching)
      btn($("empty"), "Clear filter", () => {
        linkFields.in.value = linkFields.out.value = "";
        filterLinks();
      });
    else if (visible.length && linkFilter !== "all")
      btn($("empty"), "Clear filter", () => {
        linkFilter = "all";
        rebuild();
      });
    else if (direct.length)
      btn($("empty"), "Show all URLs", () => {
        showAux = true;
        rebuild();
      });
    else if (aggregate != null) btn($("empty"), "Same domain", zoomFromSnapshot);
    else btn($("empty"), "Next snapshot", () => step(1));
  }
  caption(focusInfo());
  if (branch) btn($("commands"), "All connections", () => focusLinks(null));
  else if (redirects.length)
    btn(
      $("commands"),
      num(new Set(redirects.map((e) => urlGroup[e.s])).size) + " via redirect",
      () => focusLinks({ dir: "in", redirect: true }),
      "redirectCount"
    );
  if (branch?.total > max) {
    const start = branch.offset || 0;
    const jump = (n) => {
      branch.offset = start + n;
      rebuild();
    };
    const prev = btn($("pages"), "‹", () => jump(-max));
    prev.disabled = !start;
    prev.title = "Previous links";
    el(
      $("pages"),
      "span",
      "",
      num(start + 1) + "–" + num(Math.min(branch.total, start + max)) + " / " + num(branch.total)
    );
    const next = btn($("pages"), "›", () => jump(max));
    next.disabled = start + max >= branch.total;
    next.title = "Next links";
  }
  if (!discovery?.done) {
    $("pause").hidden = false;
    $("pause").textContent = paused ? "Resume" : "Pause";
  }
  if (
    incoming.length &&
    discovery &&
    !discovery.done &&
    !paused &&
    branch?.dir !== "out" &&
    (relation === "links" || !discovery.hadLinks)
  ) {
    const status = el($("commands"), "span", "checking", "Checking backlinks…");
    status.title = "Reading archived page links";
  }
  if (items.length) btn($("commands"), "Export CSV", () => exportLinks(items));
}
function exportLinks(items) {
  // Quote untrusted titles and paths before opening them in a spreadsheet.
  const quote = (value) => {
    const v = String(value);
    return '"' + (/^[\s\uFEFF]*[=+@-]/.test(v) ? "'" : "") + v.replaceAll('"', '""') + '"';
  };
  const fields = [
    "direction",
    "source_snapshot",
    "source_url_display",
    "source_title",
    "source_archive_date",
    "extraction_method",
    "destination_url_display",
    "destination_key",
    "matching_snapshot",
    "destination_status",
    "other_indexed_sources",
    "matching_url_display",
    "redirect_snapshot_ids",
  ];
  const lines = items
    .flatMap((e) => (e.variants || [e.u]).map((u) => ({ ...e, u })))
    .map(({ dir, s, u, t }) => [
      dir,
      rows[s][0],
      url(s),
      name(s),
      rows[s][6],
      u?.[5] || "parent_snapshot_id",
      u ? u[1] + u[2] : url(t),
      u?.[6] || "",
      t >= 0 ? rows[t][0] : "",
      typeName[statusOf(t)],
      u?.[6]
        ? referenced
            .get(u[6])
            .filter((i) => i !== s)
            .map((i) => rows[i][0])
            .join(" ")
        : "",
      t >= 0 ? url(t) : "",
      u?.[7] != null ? proofs[u[7]].map((p) => rows[p[0]][0]).join(" ") : "",
    ]);
  const csv = [fields, ...lines].map((r) => r.map(quote).join(",")).join("\r\n");
  const a = el(document.body, "a");
  a.href = URL.createObjectURL(new Blob(["\ufeff", csv], { type: "text/csv;charset=utf-8" }));
  a.download = "archivebox-" + (aggregate == null ? rows[focus][0] : hosts[aggregate]) + "-" + relation + ".csv";
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 3000);
}
