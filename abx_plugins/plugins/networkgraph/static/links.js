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
const pageLink = (method) => method === "parse_dom_outlinks" || method.endsWith(".html");
const domLink = (u) => pageLink(u[5]);
const scanned = new Set(),
  linkCounts = [];
function resetLinks() {
  branch = null;
  cachedLinks = null;
  relation = "links";
}
function directLinks(i) {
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
  for (const { i: s, u } of reverseLinks.get(family(i)) || [])
    if (scope.keep.has(s) && s !== i && family(s) !== u[7]) add(s, i, u, "in", domLink(u) ? "links" : "other");
  const parent = rows[i][2];
  if (scope.keep.has(parent)) add(parent, i, null, "in", "crawl");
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
  if (!key) {
    branch = { d: e.d, dir: e.dir };
    rebuild();
    return;
  }
  highlight(key);
  connectionText(e);
}
function connectionText(e, title) {
  $("edgeText")?.remove();
  if (!e && !title) return;
  let line = title;
  if (e) {
    const original = e.u ? e.u[1] + e.u[2] : url(e.t);
    const redirect = e.u?.[7] != null ? proofs[e.u[7]].find((p) => p[3] === e.u[6] || p[4] === e.u[6]) : null;
    line = redirect ? redirect[1] + " → " + redirect[2] : url(e.s) + " → " + original;
    line += " · " + typeName[e.status];
    if (e.u?.[5].endsWith(".html")) line += " · " + e.u[5];
    if (e.other >= 0) line += " · " + rows[e.other][6] + (rows[e.other][3] ? " · " + formatSize(rows[e.other][3]) : "");
  }
  const text = el($("caption"), "span", "edgeText", line);
  text.id = "edgeText";
  text.title = line;
}
function trackLink(node, e, key, title) {
  const enter = () => {
    highlight(key);
    connectionText(e, title);
  };
  const leave = () => {
    highlight(null);
    connectionText(null);
  };
  node.addEventListener("pointerenter", enter);
  node.addEventListener("focus", enter);
  node.addEventListener("pointerleave", leave);
  node.addEventListener("blur", leave);
}
let branch = null;
function zoomFromSnapshot() {
  if (parent.history.state?.networkgraph) return goBack();
  navigate(route(-1, "domains") + "?zoom=" + encodeURIComponent(domain(focus)));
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
function linkList(list, title) {
  browse(
    title + " · " + num(list.length),
    "Find a URL, title or extraction method",
    list,
    linkRow,
    (e) =>
      e.text +
      " " +
      (e.variants || []).map((u) => u[1] + u[2]).join(" ") +
      " " +
      (e.other >= 0 ? name(e.other) : "") +
      " " +
      (e.u?.[5] || "Crawl")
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
        cachedLinks = directLinks(focus);
      }
      depth = level;
      draw();
    },
    depth === 1 ? 1350 : 650
  );
}
let discovery;
function detailGraph() {
  const { w, h, small, groups } = layout,
    top = $("direct");
  if (!cachedLinks) {
    cachedLinks = directLinks(focus);
    if (!options().has("relation") && !cachedLinks.some((e) => e.kind === "links")) {
      relation = cachedLinks.some((e) => e.kind === "crawl")
        ? "crawl"
        : cachedLinks.some((e) => e.kind === "other")
        ? "other"
        : "links";
      if (relation === "other") showAux = true;
    }
  }
  const valid = (e) => showAux || !e.u || !background(e.u);
  const direct = cachedLinks.filter((e) => e.kind === relation);
  const visible = direct.filter(valid);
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
  $("filter").hidden = !direct.some((e) => !valid(e) || (e.u && background(e.u)));
  $("filter").textContent = showAux ? "Hide noise" : "Show all URLs";
  top.replaceChildren();
  const type = $("layer");
  type.replaceChildren();
  for (const [key, title] of [
    ["links", "Page links"],
    ["other", "Other references"],
    ["crawl", "Crawl history"],
  ]) {
    const n = cachedLinks.filter(
      (e) => e.kind === key && (key === relation ? valid(e) : key !== "links" || !background(e.u))
    ).length;
    const option = el(type, "option", "", title + " (" + num(n) + ")");
    option.value = key;
    option.selected = relation === key;
    option.disabled = !cachedLinks.some((e) => e.kind === key) && key !== relation;
  }
  type.onchange = () => {
    branch = null;
    relation = type.value;
    linkFilter = "all";
    showAux = relation === "other";
    rebuild();
  };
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
    if (!groups.has(e.d)) groups.set(e.d, { items: [], urls: [] });
    const g = groups.get(e.d);
    g.items.push(e);
    if (e.u) g.urls.push({ i: e.s, u: e.u });
  };
  for (const e of items) add(e, 1, "root");
  // Breadth-first expansion uses only observed references in the matching
  // direction. Counts above always describe the selected page itself.
  const visited = new Set([focus]);
  let frontier = items,
    examined = 0;
  for (let lev = 2; !branch && lev <= targetDepth; lev++) {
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
            e.kind !== relation ||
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
  const colors = (group) =>
    group.items.some((e) => e.status === "archived")
      ? "archived"
      : group.items.some((e) => e.status === "record")
      ? "record"
      : "indexed";
  const both = lanes.every((l) => l.size),
    singleSide = !both && items.length;
  const one = singleSide && !small;
  // The selected page, domain groups and URL nodes form a directed
  // acyclic graph. Dagre determines ranks, order and alignment from
  // the edges. Both sides share the same measured node dimensions.
  const graph = new dagre.graphlib.Graph()
    .setGraph({ rankdir: "LR", nodesep: 7, ranksep: 32, ranker: "tight-tree" })
    .setDefaultEdgeLabel(() => ({}));
  const rootSize = small ? 30 : 45;
  graph.setNode("root", {
    width: small ? 112 : 285,
    height: rootSize + 55,
    size: rootSize,
    text: name(focus),
    color: tone.main,
    cls: "source root",
    d: iconDomain(focus),
    open: () => (branch ? focusLinks(null) : zoomFromSnapshot()),
  });
  const max = Math.max(1, Math.floor((h - 106) / (small ? 36 : 31)));
  let drawn = 0;
  const svgNS = "http://www.w3.org/2000/svg";
  function connect(from, to, color, click, lev) {
    if (!layout.nodes.has(from) || !layout.nodes.has(to)) return;
    edge(from, to, lev === 1 ? "arrow" : "arrow hint", 1, 0);
    const path = layout.edges.at(-1).e;
    path.style.stroke = color;
    path.onclick = click;
    const arc = layout.edges.at(-1);
    const arrow = document.createElementNS(svgNS, "path");
    arrow.setAttribute("d", "M-6 -3 L0 0 L-6 3 Z");
    arc.arrow = arrow;
    positionEdge(arc);
    arrow.style.cssText = "fill:" + color + ";stroke:none;opacity:.8;pointer-events:none";
    $("net").append(arrow);
  }
  for (const [side, lane] of lanes.entries()) {
    const sign = side ? 1 : -1;

    if (branch?.dir && branch.dir !== (side ? "out" : "in")) continue;
    const list = side ? outgoing : incoming;
    const direction = side ? "Outgoing" : "Incoming";
    let count = num(list.length) + " " + direction.toLowerCase();
    const total = direct.filter((e) => e.dir === (side ? "out" : "in")).length;
    if (relation === "links" && !branch && linkFilter === "all") {
      // A compact collection record verifies some destinations even if
      // the complete outgoing list cannot be read from archive storage.
      const label = side ? (linkCounts[focus] == null ? "known outgoing" : "outgoing") : "indexed incoming";
      count = (total > list.length ? num(list.length) + " of " : "") + num(total) + " " + label;
    }
    if (!list.length && relation === "links" && !branch && linkFilter === "all") {
      if (!side)
        count = total ? "Incoming hidden" : !discovery?.done && !paused ? "Checking incoming…" : "No indexed incoming";
      else if (linkCounts[focus] == null) count = "Outgoing unavailable";
      else if (direct.some((e) => e.dir === "out")) count = "Outgoing hidden";
    }
    // A source URL can have multiple captures of the same link. Preserve
    // each as evidence, but give the URL a single path in the overview.
    const sources = !side ? new Set(list.map((e) => urlGroup[e.s])).size : 0;
    if (!side && relation === "links" && sources < list.length && (branch || total === list.length))
      count = num(sources) + " incoming · " + num(list.length) + " captures";
    const title = btn($("points"), count, () => focusLinks(branch ? null : { dir: side ? "out" : "in" }), "laneTitle");
    title.disabled = !list.length;
    title.title =
      direction +
      " · " +
      num(list.filter((e) => e.status === "archived").length) +
      " archived · " +
      num(list.filter((e) => e.status === "indexed").length) +
      " index only";
    title.style.left = (side ? 0.77 : 0.23) * w + "px";
    if (small) title.style.cssText += ";width:max-content;max-width:45%;white-space:normal";
    if (!lane.size) continue;
    if (!side && relation === "links" && branch?.d == null)
      for (const group of lane.values()) {
        const unique = new Map();
        for (const edge of group.items) {
          const k = urlGroup[edge.s],
            old = unique.get(k);
          if (!old || rows[old.s][6] < rows[edge.s][6]) unique.set(k, edge);
        }
        group.captures = group.items.length;
        group.items = [...unique.values()];
      }
    const sorted = [...lane.values()].sort(
      (a, b) =>
        a.level - b.level ||
        Number(colors(b) === "archived") - Number(colors(a) === "archived") ||
        b.items.length - a.items.length
    );
    const offset = branch?.offset || 0;
    const current = sorted.slice(offset, offset + max);
    if (branch && sorted.length > max) branch.total = sorted.length;
    if (branch && sorted.length === 1 && sorted[0].items.length > max) {
      branch.total = sorted[0].items.length;
      current.splice(0, current.length, { ...sorted[0], items: sorted[0].items.slice(offset, offset + max) });
    }
    const prefix = side ? "o" : "i";
    if (depth > 1 && sorted.length > max && max > 3) {
      // Keep the parent of every second- and third-hop group on screen.
      const extra = sorted.filter((g) => g.level > 1 && current.slice(0, max - 2).some((c) => g.via === prefix + c.d));
      if (extra.length && !current.some((g) => g.level > 1)) current.splice(max - 1, 1, extra[0]);
    }
    // When several hundred pages collapse into one domain, distribute spare
    // rows across the domains. Round-robin keeps smaller destinations visible.
    const showPaths = (!small && (one || current.length <= max * 0.89)) || (small && branch?.d != null);
    const sizes = current.map(() => 1);
    let used = sizes.length;
    if (showPaths) {
      for (let pass = 1; pass <= max && used < max; pass++)
        for (const [j, g] of current.entries()) {
          if (used < max && g.items.length > pass) {
            sizes[j]++;
            used++;
          }
        }
    }
    for (const [j, g] of current.entries()) {
      const key = prefix + g.d;
      const color = colors(g),
        size = small ? 17 : 23;
      const open = () =>
        g.items.length === 1 && !(g.captures > 1) && g.items[0].other >= 0
          ? followLink(g.items[0], key)
          : g.level > 1
          ? followLink(g.items[0], key)
          : focusLinks({ dir: side ? "out" : "in", d: g.d });
      graph.setNode(key, {
        width: small ? 155 : 208,
        height: size,
        size,
        color: typeColor[color],
        cls: "destination " + color,
        text: hosts[g.d],
        open,
        d: g.d,
        sign,
        count: g.items.length,
        title:
          hosts[g.d] +
          " · " +
          g.items.length +
          (g.captures ? " URLs · " + g.captures + " captures" : !side ? " captures" : " URLs"),
        e: g.items.length === 1 ? g.items[0] : null,
      });
      if (showPaths) {
        const byState = ["archived", "record", "indexed"].map((state) => g.items.filter((e) => e.status === state));
        const titles = new Map();
        for (const e of g.items) if (e.other >= 0) inc(titles, name(e.other));
        const ordered = [];
        for (let idx = 0; ordered.length < sizes[j]; idx++)
          for (const group of byState) if (group[idx]) ordered.push(group[idx]);
        for (const e of ordered.slice(0, sizes[j])) {
          const leaf = key + "-" + e.s + "_" + (e.u?.[6] || e.t);
          const text =
            !side && branch?.d != null
              ? rows[e.s][6] + " · " + e.text
              : small
              ? e.text
              : e.other >= 0 && rows[e.other][5] && titles.get(name(e.other)) === 1
              ? name(e.other)
              : e.text.replace(/^[^/]+/, "") === "/"
              ? e.text
              : e.text.replace(/^[^/]+/, "");
          graph.setNode(leaf, {
            width: small ? 198 : 282,
            height: 22,
            size: 10,
            color: typeColor[e.status],
            cls: "destination path " + e.status,
            text,
            sign,
            e,
            open: () => followLink(e, leaf),
            title: e.text + " · " + typeName[e.status],
          });
          graph.setEdge(side ? key : leaf, side ? leaf : key, { key: leaf, level: 1 });
        }
      }
      graph.setEdge(side ? g.via : key, side ? key : g.via, { key, level: g.level });
      drawn++;
    }
  }
  // The budget is shared by all hops. Omit unreachable groups when
  // their parent didn't fit, so no placeholder nodes enter the solver.
  for (const key of graph.nodes()) if (!graph.node(key)) graph.removeNode(key);
  dagre.layout(graph);
  const bounds = graph.graph(),
    sx = (w - 20) / bounds.width,
    sy = Math.min(2.25, (h - 90) / bounds.height);
  for (const key of graph.nodes()) {
    const p = graph.node(key);
    const width = p.width * sx,
      root = key === "root",
      offset = root ? 0 : (p.sign * (width - p.size)) / 2;
    const x = 10 + p.x * sx - offset,
      y = h / 2 + (p.y - bounds.height / 2) * sy;
    const savedPosition = pins().get(key);
    const pt = point(
      key,
      savedPosition ? savedPosition[0] * w : x,
      savedPosition ? savedPosition[1] * h : y,
      p.size,
      p.color,
      p.cls,
      p.text,
      p.open,
      p.d
    );
    if (root) {
      label(pt, 0, p.size / 2 + 5, width, "under");
      if (!small) {
        const meta = el(
          pt.b,
          "em",
          "rootMeta",
          domain(focus) + " · " + rows[focus][6] + " · " + formatSize(rows[focus][3])
        );
        meta.title = url(focus);
      }
    } else {
      pt.b.title = p.title;
      label(pt, p.sign * (p.size / 2 + 3), 0, Math.max(12, width - p.size - 3), p.sign > 0 ? "right" : "left", p.count);
    }
    trackLink(pt.b, p.e, key, root ? snapshotInfo(focus) : p.title);
  }
  for (const arc of graph.edges()) {
    const { key, level } = graph.edge(arc),
      p = graph.node(key);
    connect(arc.v, arc.w, p.color, p.open, level);
    trackLink(layout.edges.at(-1).e, p.e, key, p.title);
  }
  if (!items.length) {
    blank(
      cachedLinks.length
        ? "No links under these filters"
        : !discovery?.done && !paused
        ? "Checking backlinks…"
        : "No indexed connections"
    );
    if (visible.length && linkFilter !== "all")
      btn($("empty"), "Clear filter", () => {
        linkFilter = "all";
        rebuild();
      });
    else if (direct.length)
      btn($("empty"), "Show all URLs", () => {
        showAux = true;
        rebuild();
      });
    else btn($("empty"), "Next snapshot", () => step(1));
  }
  caption([], num(drawn) + " / " + num(lanes[0].size + lanes[1].size) + " groups", [
    "All connections",
    () => (branch ? focusLinks(null) : zoomFromSnapshot()),
  ]);
  // Keep the focused capture in the same place as hover details, without
  // competing with the direction filters and pagination on small screens.
  const meta = el($("caption").querySelector(".spacer"), "span", "snapshotInfo", snapshotInfo(focus));
  meta.title = meta.textContent;
  if (!branch && direct.length > visible.length)
    btn($("caption"), "Show all URLs", () => {
      showAux = true;
      rebuild();
    });
  if (branch) btn($("caption"), "All connections", () => focusLinks(null), "redirectCount");
  else if (redirects.length)
    btn(
      $("caption"),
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
    btn($("caption"), "‹", () => jump(-max)).disabled = !start;
    el(
      $("caption"),
      "span",
      "",
      num(start + 1) + "–" + num(Math.min(branch.total, start + max)) + " / " + num(branch.total)
    );
    btn($("caption"), "›", () => jump(max)).disabled = start + max >= branch.total;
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
    const status = el($("caption"), "span", "checking", "Checking backlinks…");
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
  a.download = "archivebox-" + rows[focus][0] + "-" + relation + ".csv";
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 3000);
}
