"use strict";
const clusterColors = [
  "#336cb4",
  "#087f78",
  "#985789",
  "#915f16",
  "#6650aa",
  "#398341",
  "#b94950",
  "#067991",
  "#676c36",
  "#4e699d",
  "#a24c75",
  "#5a7349",
  "#834424",
];

const $ = (id) => document.getElementById(id),
  el = (p, tag, cls = "", text = null) => {
    const n = document.createElement(tag);
    n.className = cls;
    if (text != null) n.textContent = text;
    p.append(n);
    return n;
  },
  btn = (p, text, fn, cls = "") => {
    const b = el(p, "button", cls, text);
    b.onclick = fn;
    return b;
  },
  num = (n) => n.toLocaleString("en-US"),
  inc = (m, k, n = 1) => m.set(k, (m.get(k) || 0) + n),
  push = (m, k, v) => {
    if (!m.has(k)) m.set(k, []);
    m.get(k).push(v);
  },
  short = (v, n) => (v.length > n ? v.slice(0, n - 1) + "…" : v);
let domainView,
  openingDomain = false,
  anim,
  aim,
  panTimer,
  requestNumber = 0;
const clamp = (x, a, b) => Math.max(a, Math.min(b, x));
const sprites = new Map();
// Pin coordinates in graph space, not screen pixels. Keep the scope
// and level in the key so a domain and one of its pages cannot collide.
const moved = new Map();
function pins(v = domainView || layout?.graph) {
  if (v?.onActivate) return v.pins;
  const id = [clusterIndex, aggregate, focus, relationKey(), v?.d, ...(v?.levels || [])].join("/");
  if (!moved.has(id)) moved.set(id, new Map());
  return moved.get(id);
}
function relationKey() {
  return inDetail() ? relation + "/" + (branch?.dir || "") + "/" + (branch?.d ?? "") : "";
}
function syncPins(v) {
  const map = pins(v);
  if (v.pins === map) return;
  v.pins = map;
  if (map.size) for (const p of v.tree.data()) if (map.has(p.key)) movePoint(v, p, ...map.get(p.key));
}
function movePoint(v, p, x, y) {
  // Keep spatial lookups correct for zoom, hit testing and culling.
  v.tree.remove(p);
  p.original ??= [p.x, p.y];
  p.x = x;
  p.y = y;
  v.tree.add(p);
}
// Use the visible links in either direction. Membership spokes are visual
// guides and reciprocal links should still count as a single neighbor.
function dragWeights(v, start) {
  const peers = new Map();
  for (const { a, b, member } of v.strokes) {
    if (member) continue;
    if (!peers.has(a)) peers.set(a, new Set());
    if (!peers.has(b)) peers.set(b, new Set());
    peers.get(a).add(b);
    peers.get(b).add(a);
  }
  const weights = new Map([[start, 1]]);
  // Cutting the hub out of the graph reveals branches that can move
  // intact, including chains and cycles. In a view without a fixed root,
  // leave the large side anchored so pulling a leaf can't tow the map.
  const seen = new Set([start]),
    branches = [];
  for (const neighbor of peers.get(start) || []) {
    if (seen.has(neighbor)) continue;
    const branch = new Set([neighbor]);
    for (const p of branch) {
      seen.add(p);
      for (const q of peers.get(p)) if (!seen.has(q)) branch.add(q);
    }
    branches.push(branch);
  }
  const limit = seen.has(v.root) ? Infinity : Math.max(2, seen.size / 2);
  for (const branch of branches) {
    if (branch.has(v.root) || branch.size > limit) continue;
    for (const p of branch) weights.set(p, 1);
  }

  // Along anchored paths, other links share the load and each further
  // hop transmits less motion. Compute this once per drag.
  let frontier = [start];
  for (let hop = 0; hop < 3 && frontier.length; hop++) {
    const next = new Map();
    for (const p of frontier)
      for (const q of peers.get(p) || []) {
        if (q === v.root || weights.has(q)) continue;
        inc(next, q, (weights.get(p) * (hop ? 0.55 : 1)) / peers.get(q).size);
      }
    for (const [q, w] of next) weights.set(q, w);
    frontier = [...next.keys()];
  }
  return weights;
}

// Keep simulation particles separate from graph coordinates so a drop
// can never invalidate the zoom quadtree.
let settling;
async function settleDrop(v, members) {
  const { forceSimulation, forceCollide } = await physics;
  if (dragging || v !== (domainView || layout?.graph)) {
    v.dragTargets = null;
    return;
  }
  const particles = [...v.drawn].map((p) => ({
    p,
    x: p.sx,
    y: p.sy,
    r: Math.max(23, p.r + 6),
    ...(members.has(p) ? {} : { fx: p.sx, fy: p.sy }),
  }));
  if (v.root) particles.push({ fx: v.root.sx, fy: v.root.sy, r: 54 });
  // A short collision-only pass leaves distant nodes and the focus fixed.
  // Don't wake the entire collection's layout on every pointer release.
  const sim = forceSimulation(particles)
    .velocityDecay(0.55)
    .alphaDecay(0.32)
    .force("collide", forceCollide((p) => p.r).iterations(3))
    .on("tick", () => {
      if (v !== (domainView || layout?.graph) || dragging) return stopSettling();
      let changed = false;
      for (const { p, x, y, fx } of particles) {
        if (fx != null || Math.hypot(x - p.sx, y - p.sy) < 0.1) continue;
        movePoint(v, p, p.x + (x - p.sx) / v.scaleX, p.y + (y - p.sy) / v.scaleY);
        v.pins.set(p.key, [p.x, p.y]);
        changed = true;
      }
      if (changed) paint();
      else stopSettling();
    })
    .on("end", stopSettling);
  function stopSettling() {
    sim.stop();
    v.dragTargets = null;
    settling = null;
  }
  settling = stopSettling;
}
function resetNodes() {
  settling?.();
  const v = domainView || layout.graph;
  const map = pins();
  if (v) {
    const changed = v.tree.data().filter((p) => p.original);
    for (const p of changed) {
      movePoint(v, p, ...p.original);
      delete p.original;
    }
    v.hot = null;
  }
  map.clear();
  paint();
}
function mapPoint(d) {
  const p = layout?.graph?.nodes?.get(d);
  return p && { x: layout.w / 2 + p.x * (layout.w - 82), y: layout.h / 2 + p.y * (layout.h - (layout.w <= 860 ? 160 : 86)) };
}
function sprite(key, create) {
  if (!sprites.has(key)) sprites.set(key, create());
  const b = sprites.get(key);
  b.used = true;
  return b;
}
async function snapshotView(d, x, y, base, previous, levels = [], parentView = null) {
  // Mixed crawls can include a capture for every font and thumbnail.
  // Keep explicit selections and asset-only domains browsable.
  const allIDs = scope.byHost.get(d);
  const content = allIDs.filter(
    (i) =>
      !/(?:\.(?:css|m?js|woff2?|ttf|eot|ico|jpe?g|png|webp|gif|svg|avif)|\/manifest\.json)$/i.test(rows[i][7]) &&
      !/^static\.[^/]+\/(fonts|icons)\//i.test(url(i))
  );
  const selected = byID.get(options().get("selected"));
  const hasAssets = content.length > 0 && content.length < allIDs.length;
  const ids = !hasAssets || showAux || (selected != null && !content.includes(selected)) ? allIDs : content,
    pages = new Map(),
    outside = new Map(),
    edges = new Map();
  // Keep the same objects while streaming. The spatial index, selection,
  // drag handles and button listeners all refer to those exact objects.
  const prior = new Map(previous?.tree.data().map((p) => [p.key, p]));
  const node = (key, i, host) => {
    const p = prior.get(key) || { key, i, host };
    p.list = [];
    p.captures = null;
    p.degree = 0;
    p.arcs = [];
    p.paths = p.repeated = undefined;
    return p;
  };
  for (const i of ids) {
    const k = family(i);
    if (!pages.has(k)) pages.set(k, node(k, i));
    pages.get(k).list.push(i);
  }
  // Keep the captured source for each edge. Only observed page links or
  // parent IDs can connect nodes. Group membership never implies a link.
  function endpoint(i, u) {
    const k = i >= 0 ? family(i) : null;
    if (pages.has(k)) return pages.get(k);
    // Keep a same-site path concrete. Folding it into the already open
    // domain would turn the link into a button that zooms back into itself.
    if (i < 0 && u[0] === d) {
      if (!outside.has(u[6]))
        outside.set(u[6], Object.assign(node(u[6], -1), { path: u[2] || "/", target: u[1] + u[2] }));
      return outside.get(u[6]);
    }
    const host = i >= 0 ? rows[i][1] : u[0];
    if (!outside.has(host)) outside.set(host, node("h" + host, null, host));
    if (i >= 0) (outside.get(host).captures ??= new Set()).add(i);
    return outside.get(host);
  }
  // Track exact targets before grouping by destination domain. A single
  // profile repeated in footers is different from 66 distinct articles.
  function connect(s, t, crawl, u) {
    if (!scope.keep.has(s) || (crawl && !scope.keep.has(t))) return;
    if (
      ids !== allIDs &&
      ((rows[s][1] === d && !pages.has(family(s))) || (t >= 0 && rows[t][1] === d && !pages.has(family(t))))
    )
      return;
    // Favor distinct, non-navigation links. Cap uncaptured paths per
    // source and per map so one menu cannot displace the actual pages.
    if (!crawl && t < 0 && u[0] === d) {
      const page = pages.get(family(s));
      if (!page || scope.repeated(s, u) || (!outside.has(u[6]) && (outside.size >= 96 || page.paths?.size >= 4)))
        return;
      (page.paths ??= new Set()).add(u[6]);
    }
    const a = endpoint(s),
      b = endpoint(t, u);
    if (b.host != null || b.path) b.source ??= s;
    if (a === b) return;
    // A drilled community keeps its chosen membership as other groups load.
    if (previous?.levels.length && (!prior.has(a.key) || !prior.has(b.key))) return;
    const common = !crawl && rows[s][1] === d && scope.repeated(s, u);
    // Inbound links already collapse to one arrow per referring domain
    // and target page. Even a site-wide footer can be its only backlink.
    if (common) {
      a.repeated ??= new Set();
      a.repeated.add(b);
      return;
    }
    const key = a.key + ":" + b.key;
    if (edges.has(key)) {
      // A saved link is stronger evidence than a recorded crawl parent.
      if (!crawl) edges.get(key).crawl = false;
      return;
    }
    const arc = { a, b, crawl, s, t };
    edges.set(key, arc);
    a.degree++;
    b.degree++;
    a.arcs.push(arc);
    b.arcs.push(arc);
  }
  for (const i of ids) {
    connect(rows[i][2], i, true);
    for (const j of children.get(i) || []) if (rows[j][1] !== d) connect(i, j, true);
    for (const u of rowsFor(i)) if (domLink(u) && !background(u)) connect(i, u[3], false, u);
  }
  for (const [key, p] of pages) {
    for (const { i, u } of reverseLinks.get(key) || [])
      if (rows[i][1] !== d && domLink(u) && !background(u)) connect(i, p.i, false, u);
  }
  let nodes = [...pages.values(), ...outside.values()];
  if (previous?.levels.length) nodes = nodes.filter((p) => prior.has(p.key));
  let links = [...edges.values()];
  const outgoing = new Map();
  for (const e of links) inc(outgoing, e.a);
  for (const e of links) e.weight = 1 / outgoing.get(e.a);
  for (const p of nodes) {
    p.priority ??= p.arcs.reduce((n, e) => n + e.weight, 0);
    p.size ??= p.host == null ? 0.76 + Math.log2(1 + p.priority) * 0.22 : 1.1;
    p.list.sort(
      (a, b) =>
        Number(stored(b)) - Number(stored(a)) ||
        Number(!!linkCounts[b]) - Number(!!linkCounts[a]) ||
        rows[b][6].localeCompare(rows[a][6])
    );
    if (p.list.length && (!prior.has(p.key) || !p.list.includes(p.i))) p.i = p.list[0];
  }
  distinguishPages([...pages.values()]);
  if (previous) {
    // Repartition only on explicit navigation. Re-fitting the whole domain
    // after each batch moves even distant pages under the user's pointer.
    const tree = previous.tree;
    const keep = new Set(nodes);
    for (const p of prior.values()) if (!keep.has(p)) tree.remove(p);
    const w = Math.min(layout.w - 82, previous.breadth * 1.4);
    const h = Math.min(layout.h - 86, previous.breadth);
    const occupied = d3
      .quadtree()
      .x((p) => p.x * w)
      .y((p) => p.y * h);
    const added = [];
    for (const p of nodes) {
      if (!prior.has(p.key)) added.push(p);
      else if (p.degree || p.shown) occupied.add(p);
    }
    // Place new neighbors in free space around their strongest known
    // endpoint. Bound the search even when a single page has huge fanout.
    added.sort((a, b) => b.priority - a.priority);
    const goldenAngle = Math.PI * (3 - Math.sqrt(5));
    for (const [i, p] of added.entries()) {
      let peer,
        weight = -1;
      for (const e of p.arcs) {
        const q = e.a === p ? e.b : e.a;
        if (q.x != null && e.weight > weight) {
          peer = q;
          weight = e.weight;
        }
      }
      const angle = (prior.size + i) * goldenAngle;
      const r = Math.sqrt((i + 1) / added.length) * 0.48;
      p.x = Math.cos(angle) * r;
      p.y = Math.sin(angle) * r;
      if (peer) {
        p.community = peer.community;
        for (let j = 1; j <= 48; j++) {
          const t = angle + j * goldenAngle,
            radius = Math.sqrt(j) * 33;
          const x = peer.x * w + Math.cos(t) * radius,
            y = peer.y * h + Math.sin(t) * radius;
          if (Math.abs(x) > w / 2 || Math.abs(y) > h / 2 || occupied.find(x, y, 32)) continue;
          p.x = x / w;
          p.y = y / h;
          break;
        }
      }
      tree.add(p);
      if (p.degree) occupied.add(p);
    }
    if (previous.groups) {
      for (const section of previous.groups.values()) section.count = 0;
      for (const p of nodes)
        if (p.list.length && previous.groups.has(p.community)) previous.groups.get(p.community).count++;
    }
    // Leave the inspected hit target intact during a late batch.
    if (previous.hot && !keep.has(previous.hot)) previous.hot = previous.held = null;
    previous.pages = pages;
    previous.hasAssets = hasAssets;
    previous.total = nodes.filter((p) => p.list.length).length;
    if (previous.selected && !keep.has(previous.selected)) previous.selected = pages.get(family(previous.selected.i));
    return previous;
  }
  // Run Leiden on the local URL graph, including observed external sites.
  // A community can split differently once the surrounding hubs are gone.
  // Use a real member as its URL anchor, never a transient partition number.
  const path = [],
    sizes = [];
  function restrict(members) {
    const keep = new Set(members);
    nodes = members;
    links = links.filter((e) => keep.has(e.a) && keep.has(e.b));
    for (const p of nodes) {
      p.arcs = p.arcs.filter((e) => keep.has(e.a) && keep.has(e.b));
      p.degree = p.arcs.length;
      p.community = null;
      // Recalculate a source's vote inside this group. Cross-group
      // navigation links no longer compete with its internal destinations.
      const out = p.arcs.filter((e) => e.a === p);
      for (const e of out) e.weight = 1 / out.length;
    }
    for (const p of nodes) p.priority = p.arcs.reduce((n, e) => n + e.weight, 0);
  }
  // Follow the clicked hull even if new evidence would partition its
  // parent differently today. Deep links still resolve by capture ID.
  if (parentView && levels.length === parentView.levels.length + 1) {
    const anchor = parentView.pages.get(family(byID.get(levels.at(-1))));
    if (!anchor) return parentView;
    const keys = new Set(
      parentView.tree
        .data()
        .filter((p) => p.community === anchor.community)
        .map((p) => p.key)
    );
    restrict(nodes.filter((p) => keys.has(p.key)));
    path.push(...levels);
    sizes.push(...parentView.sizes, nodes.filter((p) => p.list.length).length);
  }
  let groups;
  while (nodes.length >= 6) {
    const index = new Map(nodes.map((p, i) => [p, i]));
    const input = links.map((e) => [index.get(e.a), index.get(e.b), e.weight]);
    const terms = pageTerms(nodes, d);
    let count = nodes.length;
    for (const members of terms.values()) {
      const weight = 0.3 / Math.sqrt(members.length);
      for (const p of members) if (p.degree <= 2) input.push([index.get(p), count, weight]);
      count++;
    }
    if (!input.length) break;
    const labels = await solve({ count, edges: input });
    const parts = new Map();
    nodes.forEach((p, i) => {
      if (labels[i] >= 0) push(parts, labels[i], p);
    });
    if (parts.size < 2) break;
    groups = new Map();
    for (const [k, members] of parts) {
      const local = members.filter((p) => p.list.length).sort((a, b) => b.priority - a.priority);
      if (local.length) groups.set(k, { lead: rows[local[0].i][0], count: local.length });
    }
    if (groups.size < 2) {
      groups = null;
      break;
    }
    // Name a group only when the term covers much of it and is specific
    // to that group. Keep the page count alone for ambiguous communities.
    for (const [word, members] of terms) {
      const hits = new Map();
      for (const p of members) inc(hits, labels[index.get(p)]);
      for (const [k, n] of hits) {
        const section = groups.get(k);
        if (!section || n < 3 || n < section.count / 3) continue;
        const score = (n * n) / (section.count * members.length);
        if (score > (section.score ?? 0.2)) Object.assign(section, { word, score });
      }
    }
    nodes.forEach((p, i) => {
      p.community = labels[i];
      p.rank = p.priority;
    });
    const id = levels[path.length];
    const anchor = id && pages.get(family(byID.get(id)));
    const members = anchor && parts.get(anchor.community);
    if (!members?.includes(anchor) || groups.get(anchor.community)?.count < 2) break;
    path.push(id);
    sizes.push(groups.get(anchor.community).count);
    restrict(members);
    groups = null;
  }
  const tree = await layoutGraph(nodes, links, groups ? [layout.w, layout.h] : null);
  return {
    d,
    groups,
    grouped: !!groups,
    hasAssets,
    levels: path,
    sizes,
    x,
    y,
    base,
    tree,
    pages,
    breadth: Math.max(2, Math.sqrt(nodes.length + links.length)) * 132,
    total: nodes.filter((p) => p.list.length).length,
    px: 0,
    py: 0,
  };
}
const compactLinks = new Intl.NumberFormat("en", { notation: "compact", maximumSignificantDigits: 3 });
function linkCountsText(p) {
  return num(p.inlinks) + " incoming · " + num(p.outlinks) + " outgoing";
}
function updateLinkBadge(button, p) {
  const title = hosts[p.host] + " · " + linkCountsText(p);
  if (button.title === title) return;
  button.title = title;
  button.setAttribute("aria-label", "Focus on " + title);
  button.firstChild.textContent = compactLinks.format(p.inlinks).replace("K", "k");
  button.lastChild.textContent = compactLinks.format(p.outlinks).replace("K", "k");
}
function updateCounts(button, p) {
  const text =
    button.info +
    " · " +
    linkCountsText(p) +
    " · " +
    num(p.incoming) +
    " referring domains · " +
    num(p.outgoing) +
    " linked domains · " +
    num(p.reciprocal) +
    " reciprocal";
  if (button.title !== text) {
    button.title = text;
    button.setAttribute("aria-label", text);
  }
}
function edgeLabel(v, e) {
  if (e.pairs?.length > 1) return num(e.pairs.length) + " domain pairs";
  if (e.pairs) e = e.pairs[0];
  if (e.label) return e.label;
  if (e.member) return "contains";
  const kind = e.crawl ? "crawl" : e.repeated ? "repeated link" : "links to";
  const n = e.sources;
  if (v.detail && (e.a === v.root || e.b === v.root)) {
    const direction = e.a === v.root ? "outgoing" : "incoming";
    return (n > 1 ? num(n) + " " : "") + direction + (e.crawl ? " · crawl" : "");
  }
  return kind + (n > 1 ? " · " + num(n) + " pages" : "");
}
function paintGraph(v, edgesOnly = false) {
  const { w, h, small } = layout,
    { d, overview } = v,
    layer = $("detail");
  const ratio = overview ? zo : zo / v.base,
    open = overview ? 1 : clamp((ratio - 0.54) / 0.46, 0, 1);
  // Independent axis fitting would stretch four URLs to the edges of
  // a desktop monitor. Fit small neighborhoods around their common center.
  const breadth = overview ? Infinity : v.breadth;
  const scale = ratio * (0.18 + 0.82 * open),
    width = Math.min(w - 82, breadth * 1.4) * scale,
    height = Math.max(1, Math.min(h - (overview ? (w <= 860 ? 160 : 86) : 194), breadth)) * scale;
  if (!overview) {
    v.px = clamp(v.px, -width / 2, width / 2);
    v.py = clamp(v.py, -height / 2, height / 2);
  }
  const cx = overview ? (w * zo) / 2 + dx : v.x * zo + dx + v.px,
    cy = overview ? (h * zo) / 2 + dy : v.y * zo + dy + v.py;
  v.scaleX = width;
  v.scaleY = height;
  syncPins(v);
  initDrag();
  $("resetNodes").hidden = !v.pins.size;
  // Zoom changes the grouping and its borders without relocating nodes.
  // Membership at each scale comes from the same precomputed hierarchy.
  const fine = v.hierarchy && ratio >= 1.85;
  const group = (p) => (fine ? p.sub : p.community);
  // Deep zoom and search operate on real domains, including those inside
  // a folded cluster. Restore the same folds when returning to the overview.
  const clusters = v.clusters?.size && !fine && !queryField.value.trim() ? v.clusters : null;
  const collapsed = clusters && v.collapsed.size ? v.collapsed : null;
  const folded = (p) => collapsed?.get(p.community) === p;
  const memberships = (p) => ((overview || v.detail) && !fine && !folded(p) && clusterIndex == null ? p.group?.mix : null);
  if (!v.onActivate) {
    const toggle = $("collapse");
    toggle.hidden = !clusters;
    const label = collapsed ? "Expand clusters" : "Collapse clusters";
    if (toggle.textContent !== label) toggle.textContent = label;
  }
  v.folded = collapsed;
  v.fine = fine;
  const pad = v.card ? Math.max(180, w * .16) : 32;
  const candidates = [],
    left = (-cx - pad) / width,
    right = (w - cx + pad) / width,
    top = (-cy - pad) / height,
    bottom = (h - cy + pad) / height;
  v.tree.visit((n, x, y, r, b) => {
    if (r < left || b < top || x > right || y > bottom) return true;
    if (!n.length)
      for (let t = n; t; t = t.next) {
        const p = t.data;
        if (p.x >= left && p.x <= right && p.y >= top && p.y <= bottom) candidates.push(p);
      }
  });
  // Decluttering only changes what is drawn. The positions of less
  // prominent pages are retained, even when their labels do not fit.
  const visible = new Set(),
    used = d3
      .quadtree()
      .x((p) => p.sx)
      .y((p) => p.sy);
  // Keep citations to the focus visible when a zoomed-in byline is
  // on screen but the cited paper itself is just outside the viewport.
  if (v.card && !candidates.includes(v.focused)) candidates.push(v.focused);
  const active = (openingDomain && v.nodes?.get(openingDomain.d)) || v.hot || v.selected;
  // Hover may light additional edges, but only deliberate selection can
  // promote a hidden neighbor into the collision pass and displace a label.
  const extra = v.selected?.repeated;
  candidates.sort(
    (a, b) =>
      Number(b === v.focused) - Number(a === v.focused) ||
      Number(b === v.selected) - Number(a === v.selected) ||
      Number(!!b.original) - Number(!!a.original) ||
      Number(!!extra?.has(b)) - Number(!!extra?.has(a)) ||
      Number(!!b.shown) - Number(!!a.shown) ||
      Number(!!a.satellite) - Number(!!b.satellite) ||
      Number(!!b.core) - Number(!!a.core) ||
      (fine ? b.local - a.local : b.priority - a.priority) ||
      b.list.length - a.list.length
  );
  v.visible = [];
  for (const p of candidates) {
    if (collapsed?.has(p.community) && !folded(p)) continue;
    if (overview && v.grouped && p !== v.focused && !p.core && ratio < (p.satellite ? 2 : 1.15)) continue;
    if (!overview && !p.degree && !p.shown && p.host != null && !extra?.has(p)) continue;
    p.sx = cx + p.x * width;
    p.sy = cy + p.y * height;
    // Leave space for the domain without changing the community layout.
    // Scale the clearance with the pages to keep pointer zoom stationary.
    if (!overview && !v.detail) {
      p.clearance ??= (p.y < 0 ? -42 : 65) * clamp(2 - Math.abs((p.x * width) / scale) / 112, 0, 1);
      p.sy += p.clearance * scale;
    }
    // Freeze the logarithmic domain radius with the layout so streaming links can't move hit targets.
    if (p.host != null) p.radius ??= Math.min(19, 11 + 1.25 * Math.log2(1 + p.degree));
    // Grow a card only as fast as the space between rows. A detail
    // threshold that suddenly expands nearby cards hides their neighbors.
    if (v.card) p.height = Math.min(p.expandedHeight, (p.baseHeight + 8) * ratio - 8);
    p.r = v.card ? p.height / 2 : p.radius ?? clamp(p.size * 8, p.path ? 5 : 10, 15);
    if (folded(p)) p.r = 23;
    else if (memberships(p)?.length) p.r += 4;
    // Keep label density close to the fit view as more communities
    // appear. Weak neighbors get the remaining space at deep zoom.
    const separation =
      v.hierarchy && !p.core
        ? clamp(Math.sqrt((w * h) / 270), 44, 79)
        : overview && v.grouped && p.core
        ? p.r + 19
        : Math.max(p.r + (overview ? 18 : 11), (overview ? 49 : 31) / Math.sqrt(ratio));
    if (v.card) {
      // Use card bounds instead of center distance. Reveal more bylines
      // in the gaps as zoom increases, without displacing earlier ones.
      if (!p.original && !v.dragTargets?.has(p) && v.visible.some(q =>
        2 * Math.abs(p.sx - q.sx) < p.width + q.width + 12 &&
        2 * Math.abs(p.sy - q.sy) < p.height + q.height + 14)) continue;
    }
    // Keep the drop target visible until collision resolution has run.
    // Pinning a cluster can move thousands of hidden satellites. Keep the
    // collision budget for those members when the cluster reopens.
    if (!v.card && (!p.original || p.satellite) && !v.dragTargets?.has(p) && used.find(p.sx, p.sy, separation)) continue;
    if (overview || (p.host == null && !p.path)) v.visible.push(p);
    if (!overview && ratio === 1) p.shown = true;
    visible.add(p);
    if (!v.card) used.add(p);
  }
  if (!v.onActivate) filterViewport(v, visible, w, h, cx, cy);
  const canvas = sprite("lines", () => {
      const c = el(layer, "canvas");
      c.setAttribute("role", "img");
      c.setAttribute("aria-label", "Connections");
      return c;
    }),
    // Keep long, scrollable card graphs within canvas pixel and dimension
    // limits. The card text itself is HTML and stays at native resolution.
    res = Math.min(2, devicePixelRatio, v.card ? Math.min(8192/h, Math.sqrt(12000000/(w*h))) : 2);
  // Fractional device pixel ratios otherwise reset the backing buffer
  // on every highlight, even when the plot size is unchanged.
  const pixels = Math.round(w * res),
    lines = Math.round(h * res);
  if (canvas.width !== pixels || canvas.height !== lines) {
    canvas.width = pixels;
    canvas.height = lines;
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(res, 0, 0, res, 0, 0);
  ctx.clearRect(0, 0, w, h);
  const hot = visible.has(active) ? active : null,
    near = new Set([hot]);
  const regions = [];
  if (v.grouped) {
    const areas = new Map();
    for (const p of visible) if (!p.satellite && group(p) >= 0) push(areas, group(p), p);
    for (const [k, members] of areas) {
      if ((!v.groups && areas.size === 1) || members.length < 2 || ratio > (v.hierarchy || v.groups ? 5 : 1.8))
        continue;
      // The hull includes node radii. Offset the convex boundary once so
      // narrow groups and large ones have the same tint and edge weight.
      const hull = d3.polygonHull(
        members.flatMap((p) => v.card
          ? [-1, 1].flatMap(x => [-1, 1].map(y => [p.sx + x * (p.width / 2 + 6), p.sy + y * (p.height / 2 + 6)]))
          : Array.from({ length: 24 }, (_, j) => {
            const a = (j * Math.PI) / 12,
              r = p.r + 19;
            return [p.sx + r * Math.cos(a), p.sy + r * Math.sin(a)];
          })
        )
      );
      if (!hull) continue;
      ctx.save();
      ctx.fillStyle = ctx.strokeStyle = clusterColors[k % clusterColors.length];
      const opacity =
        (hot && k !== group(hot) ? 0.32 : 1) *
        (v.hierarchy || v.groups ? clamp((5 - ratio) / 1.4, 0, 1) : clamp((1.8 - ratio) / 0.55, 0, 1));
      const area = new Path2D();
      for (const [x, y] of hull) area.lineTo(x, y);
      area.closePath();
      if (clusters?.has(k) && members.length >= 2) regions.push({ k, hull });
      const section = v.groups?.get(k);
      if (section?.count > 1) regions.push({ k, section, hull });
      ctx.globalAlpha = (v.groups ? 0.105 : 0.064) * opacity;
      ctx.fill(area);
      ctx.globalAlpha = 0.19 * opacity;
      ctx.lineWidth = 1;
      ctx.stroke(area);
      ctx.restore();
    }
  }
  if (!overview) {
    v.root ??= { r: 22 };
    Object.assign(v.root, { sx: cx, sy: cy });
    const root = sprite("domain" + d, () => {
      const open = () => (v.detail ? (branch ? focusLinks(null) : zoomFromSnapshot()) : navigate(domainRoute(d)));
      const b = btn(layer, "", open, "site domainRoot");
      icon(b, v.detail && aggregate == null ? iconDomain(focus) : d);
      el(b, "span", "", v.detail ? focusName() : hosts[d]);
      b.title = v.detail ? focusInfo() : hosts[d] + " · Incoming and outgoing links for all URLs";
      return b;
    });
    root.style.transform = "translate(" + (cx - 22) + "px," + (cy - 22) + "px)";
    // The center title spans farther than its icon. Allow it to shorten
    // between nearby endpoints instead of covering their hit targets.
    let clearance = 92;
    for (const p of visible) {
      if (Math.abs(p.sy - cy - 36) < p.r + 13) clearance = Math.min(clearance, Math.abs(p.sx - cx) - p.r - 5);
    }
    root.lastChild.style.maxWidth = Math.max(0, clearance * 2) + "px";
    // Membership spokes have no arrow and never enter the link index,
    // clustering weights, evidence export or incoming/outgoing counts.
    ctx.save();
    ctx.globalAlpha = hot ? 0.035 : Math.min(0.25, 1.15 / Math.sqrt(v.visible.length));
    ctx.strokeStyle = "#56789b";
    ctx.lineWidth = 1;
    ctx.setLineDash([2, 4]);
    ctx.beginPath();
    if (!v.detail)
      for (const p of v.visible) {
        ctx.moveTo(cx, cy);
        ctx.lineTo(p.sx, p.sy);
      }
    ctx.stroke();
    ctx.restore();
  }
  const edges = [];
  if (v.detail) {
    visible.add(v.root);
    near.add(v.root);
  }
  // A page hover exposes its own frequently repeated links. Keep them
  // out of the force simulation so global navigation cannot pull otherwise
  // unrelated articles into a single clique.
  if (hot?.repeated)
    for (const b of hot.repeated)
      if (visible.has(b)) {
        edges.push({ a: hot, b, repeated: true });
        near.add(b);
      }
  const summary = collapsed && (v.summary ??= clusterLinks(v));
  for (const p of visible)
    for (const e of summary ? summary.get(p) : p.arcs) {
      if (e.a !== p || !visible.has(e.b)) continue;
      edges.push(e);
      if (hot === e.a || hot === e.b) {
        near.add(e.a);
        near.add(e.b);
      }
    }
  // A maximum spanning forest preserves connectivity even when the
  // draw budget is tight. Prefer stronger, shorter within-group edges.
  const drawn = new Set();
  // Small focused graphs can show both directions without pruning
  // reciprocal evidence to a single arrow.
  const compact = v.hierarchy && clusterIndex != null && visible.size <= 12;
  const budget = visible.size * (overview ? 1.6 : 2.6);
  if (edges.length > budget && !(compact && edges.length <= Math.max(12, visible.size * 3))) {
    const parent = new Map();
    function root(a) {
      while (parent.has(a)) a = parent.get(a);
      return a;
    }
    const ranked = edges
      .filter((e) => !e.repeated)
      .map((e) => {
        const distance = Math.hypot(e.a.sx - e.b.sx, e.a.sy - e.b.sy);
        return [e, ((group(e.a) === group(e.b) ? 2 : 1) * Math.sqrt(e.weight || 1)) / (50 + distance)];
      })
      .sort((a, b) => b[1] - a[1]);
    for (const [e] of ranked) {
      const a = root(e.a),
        b = root(e.b);
      if (a !== b) {
        parent.set(a, b);
        drawn.add(e);
      }
    }
    for (const [e] of ranked) if (drawn.size < budget) drawn.add(e);
  }
  if (v.detail) visible.delete(v.root);
  edges.sort((e, f) => Number(!!f.repeated) - Number(!!e.repeated) || f.b.degree - e.b.degree);
  const strokes = [];
  let shown = 0;
  for (const e of edges) {
    const { a, b, crawl, repeated } = e;
    const lit = v.matches
      ? (v.matches.has(a) || a === v.root) && (v.matches.has(b) || b === v.root)
      : hot === a || hot === b;
    if ((!lit || v.matches) && !repeated) {
      if (drawn.size && !drawn.has(e) && a !== v.root && b !== v.root) continue;
    }
    shown++;
    strokes.push(e);
    ctx.setLineDash(v.card ? [] : crawl ? [2, 4] : repeated || group(a) !== group(b) ? [5, 5] : []);
    ctx.globalAlpha =
      (lit
        ? 0.96
        : hot || v.matches
        ? 0.065
        : repeated
        ? 0.67
        : v.detail && edges.length > 70
        ? 0.28
        : group(a) !== group(b)
        ? 0.4
        : edges.length > 180
        ? 0.37
        : 0.64) * open;
    ctx.strokeStyle = ctx.fillStyle = lit
      ? "#146aa6"
      : v.onActivate ? e.color
      : repeated
      ? "#4d6da1"
      : v.detail && (a === v.root || b === v.root)
      ? a === v.root
        ? "#a65b1b"
        : "#007769"
      : overview || v.groups
      ? clusterColors[group(a) % clusterColors.length] || tone.blue
      : crawl
      ? "#55799e"
      : "#268a80";
    ctx.lineWidth = lit ? 2.4 : Math.min(2.3, 1.1 + 0.36 * Math.sqrt(e.weight || 0));
    let x = a.sx, y = a.sy, X = b.sx, Y = b.sy, bend, angle;
    if (v.card) {
      // Route a large fan of edges through the gutter. Only the branch
      // beside each card has a unique target for the hover label.
      const fromFocus = a === v.focused, peer = fromFocus ? b : a;
      if ((fromFocus || b === v.focused) && !peer.original && !v.focused.original &&
          peer.sx !== v.focused.sx && (small || v.focused.degree > 12)) {
        const side = Math.sign(peer.sx - v.focused.sx);
        const end = peer.sx - side * (peer.width / 2 + 2);
        const start = v.focused.sx + side * (small ? 4 : v.focused.width / 2 + 2);
        const top = v.focused.sy + (small ? v.focused.height / 2 + 2 : 0);
        bend = small ? start : (start + end) / 2;
        [x, y, X, Y] = fromFocus ? [start, top, end, peer.sy] : [end, peer.sy, start, top];
        e.segment = [bend, peer.sy, end, peer.sy];
        angle = small && !fromFocus ? -Math.PI / 2 : X > x ? 0 : Math.PI;
      } else if (Math.abs(X - x) > (a.width + b.width)/2) {
        const side = Math.sign(X - x);
        x += side * a.width / 2;
        X -= side * (b.width / 2 + 2);
        const delta = Y - y;
        y += clamp(delta * .28, -a.height * .4, a.height * .4);
        Y -= clamp(delta * .28, -b.height * .4, b.height * .4);
      } else {
        const side = Math.sign(Y - y);
        y += side * a.height / 2;
        Y -= side * (b.height / 2 + 2);
      }
      if (bend == null) e.segment = [x, y, X, Y];
    }
    ctx.beginPath();
    ctx.moveTo(x, y);
    if (bend != null) {
      ctx.lineTo(bend, y);
      ctx.lineTo(bend, Y);
    }
    ctx.lineTo(X, Y);
    ctx.stroke();
    if (!e.undirected) {
      ctx.setLineDash([]);
      ctx.globalAlpha = (lit ? 1 : hot || v.matches ? 0.1 : repeated ? 1 : 0.85) * open;
      ctx.save();
      ctx.translate(X, Y);
      ctx.rotate(angle ?? Math.atan2(Y - y, X - x));
      if (!v.card) ctx.translate(-b.r - 3, 0);
      ctx.beginPath();
      ctx.moveTo(0, 0);
      ctx.lineTo(-8, -4);
      ctx.lineTo(-8, 4);
      ctx.fill();
      ctx.restore();
    }
  }
  if (v.card) {
    for (const p of visible) {
      const box = sprite("page/" + p.key, () => {
        const node = el(layer, "div", "pageNode");
        node.graphNode = p;
        node.onpointerenter = (e) => {
          if (!anim && !dragging && e.pointerType === "mouse") {
            v.hot = p;
            paint();
          }
        };
        node.onpointerleave = () => {
          if (v.hot === p) {
            v.hot = null;
            paint();
          }
        };
        return node;
      });
      box.style.transform = "translate(" + (p.sx - p.width / 2) + "px," + (p.sy - p.height / 2) + "px)";
      box.style.width = p.width + "px";
      box.style.height = p.height + "px";
      box.style.setProperty("--color", p.color);
      box.classList.toggle("matched", !!v.matches?.has(p));
      box.style.opacity = v.matches ? (v.matches.has(p) ? 1 : .5) : hot && !near.has(p) ? .48 : 1;
      v.card(box, p, v);
    }
    v.strokes = strokes;
    v.drawn = visible;
    $("caption").textContent = hot?.title || "";
    return;
  }
  const boxes = [...visible].map((p) => [p.sx - p.r - 2, p.sy - p.r - 2, p.sx + p.r + 2, p.sy + p.r + 2]);
  if (!overview) boxes.push([cx - 95, cy - 26, cx + 95, cy + 50]);
  if (v.detail) boxes.push([0, 0, w, small ? 88 : 76]);
  if (w <= 860) boxes.push([0, h - 68, w, h]);
  // Reserve the controls and cluster counts before placing site labels.
  boxes.push([w - (clusters ? 245 : 115) - (v.pins.size ? 115 : 0), h - 44, w, h]);
  if (collapsed) for (const p of visible)
    if (folded(p)) boxes.push([p.sx + 4, p.sy - 32, p.sx + 57, p.sy - 7]);
  // Reserve the label the mouse actually entered before placing any
  // neighbors. Moving that hit target would trigger leave, put it back
  // under the pointer, then trigger enter again without any mouse motion.
  const held = hot && v.held && hot.label === v.held && v.held.x === hot.sx && v.held.y === hot.sy ? v.held : null;
  if (held) boxes.push(held.box);
  // Each segment uses its actual fraction of total modeled link weight.
  // The unassigned remainder stays gray even for a single selected group.
  for (const p of visible) {
    const bands = memberships(p);
    if (!bands?.length) continue;
    ctx.save();
    ctx.setLineDash([]);
    ctx.lineWidth = 3.5;
    ctx.globalAlpha = hot && !near.has(p) ? 0.28 : 1;
    const arc = (start, end, color) => {
      ctx.strokeStyle = color;
      ctx.beginPath();
      ctx.arc(p.sx, p.sy, p.r - 2, start, end);
      ctx.stroke();
    };
    let angle = -Math.PI / 2;
    arc(0, Math.PI * 2, "#d6dfe9");
    for (const m of bands) {
      const stop = angle + 2 * Math.PI * m.share;
      arc(angle + 0.01, stop - 0.01, clusterColors[m.k % clusterColors.length]);
      angle = stop;
    }
    ctx.restore();
  }

  // Place group counts against the hull, reserving space before labels.
  // A one-page group already has its own direct snapshot target.
  for (const { k, section, hull } of regions) {
    const text = section
      ? (section.word ? short(section.word, 16) + " · " : "") + num(section.count) + " pages ›"
      : num(clusters.get(k).length) + " domains ▴";
    const rw = 13 + text.length * 3.65;
    const pos = hull
      .slice()
      .sort((a, b) => a[1] - b[1])
      .find(
        ([x, y]) =>
          x > rw &&
          x < w - rw &&
          y > 12 &&
          y < h - 12 &&
          !boxes.some((b) => x - rw < b[2] && x + rw > b[0] && y - 12 < b[3] && y + 12 > b[1])
      );
    if (!pos) continue;
    const [x, y] = pos;
    const badge = sprite("group" + k, () => btn(layer, text, null, "share"));
    if (badge.textContent !== text) badge.textContent = text;
    if (section) {
      badge.onclick = () => focusGroup(v, [...v.levels, section.lead]);
      const lead = byID.get(section.lead);
      badge.title = (v.pages.get(family(lead))?.caption || name(lead)) + " · " + num(section.count) + " pages";
    } else {
      badge.onclick = () => collapseClusters(v, k);
      badge.title = "Collapse " + hosts[clusters.get(k)[0].host] + " cluster · " + num(clusters.get(k).length) + " domains";
    }
    badge.setAttribute("aria-label", badge.title);
    badge.style.cssText =
      "--color:" +
      clusterColors[k % clusterColors.length] +
      ";left:" +
      x +
      "px;top:" +
      y +
      "px;width:" +
      rw * 2 +
      "px;opacity:" +
      (hot && group(hot) !== k ? 0.4 : 1);
    boxes.push([x - rw, y - 12, x + rw, y + 12]);
  }
  // Prefer the free side of each node, particularly where an incoming
  // arrow would otherwise disappear under the label. Measure in screen
  // coordinates so text stays legible through zoom and window resizes.
  const overlap = (e, l, u, r, b) => {
    const x = e.a.sx,
      y = e.a.sy,
      X = e.b.sx,
      Y = e.b.sy;
    if (Math.max(x, X) < l || Math.min(x, X) > r || Math.max(y, Y) < u || Math.min(y, Y) > b) return false;
    const ax = X - x,
      ay = Y - y;
    return Math.abs(ax * (u + b - 2 * y) - ay * (l + r - 2 * x)) <= Math.abs(ax) * (b - u) + Math.abs(ay) * (r - l);
  };

  let badges = small ? 1 : 3;
  for (const p of visible) {
    const { sx: x, sy: y, r, i, host, list } = p,
      site = host != null;
    const key = "page" + d + "/" + p.key,
      color = v.onActivate ? p.color : p.satellite
        ? "#647891"
        : site
        ? clusterColors[group(p) % clusterColors.length] || "#385e98"
        : typeColor[statusOf(i)];
    const opacity = (site ? 1 : open) * (v.matches && !v.matches.has(p) && p !== hot ? 0.26 : hot && !near.has(p) ? 0.35 : 1);
    if (edgesOnly) {
      // Expanded incident edges change the cost of label positions. Leave
      // the actual buttons and their hit areas where the pointer found them.
      const button = sprites.get(key);
      button.style.opacity = opacity;
      if (v.hierarchy && !folded(p)) updateCounts(button, p);
      const badge = sprites.get("links" + host);
      if (badge) {
        updateLinkBadge(badge, p);
        badge.style.opacity = opacity;
      }
      continue;
    }
    const b = sprite(key, () => {
      const b = btn(
        layer,
        "",
        (event) => {
          if (v.onActivate) {
            v.selected = p;
            paint();
            return v.onActivate(p);
          }
          // A pointer click inspects a page without replacing the map during
          // a drag. Touch and keyboard activation still open it directly.
          if (v.detail) {
            if (site && p.count > 1) focusLinks({ d: p.host, dir: p.in && p.out ? undefined : p.in ? "in" : "out" });
            else followLink(p.entry, p.key);
          } else if (p.path) {
            navigate(route(p.source) + "?" + new URLSearchParams({ dir: "out", host: hosts[d] }));
          } else if (!site) {
            if (!event.detail || event.pointerType === "touch") page(i);
            else {
              v.selected = p;
              b.focus({ preventScroll: true });
              paint();
              savePosition();
              // A page may have been coalesced during the overview scan.
              // Read its exact destinations and scoped parent/children now.
              if (domainView === v)
                openSnapshot(i)
                  .then(() => refreshDomain(v))
                  .catch(reportReadError);
            }
          } else if (v.folded?.get(p.community) === p) collapseClusters(v, p.community);
          else if (overview) select(host);
          else if (site && scope.byHost.has(host)) zoomDomain(host);
          else page(p.source);
        },
        site ? "site" : "pageNode"
      );
      if (v.onActivate) b.classList.toggle("indexed", !p.archived);
      else if (p.path) b.classList.add("indexed");
      else if (!site) {
        if (!v.detail) b.ondblclick = () => page(i);
        // At page scale keep the status color on the rim. The icon
        // identifies the actual capture, including in mixed URL clusters.
        icon(b, iconDomain(i));
      }
      if (site) {
        icon(b, host);
        b.classList.toggle("outside", !scope.byHost.has(host));
      }
      b.style.setProperty("--color", color);
      const enter = (e) => {
        if (!anim && !dragging && v.hot !== p && v === (domainView || layout?.graph)) {
          const rect = b.lastChild.getBoundingClientRect();
          const onLabel =
            e.clientX >= rect.left && e.clientX < rect.right && e.clientY >= rect.top && e.clientY < rect.bottom;
          v.held = onLabel ? p.label : null;
          v.hot = p;
          paint();
        }
      };
      const exit = (e) => {
        if (v.hot === p && v === (domainView || layout?.graph)) {
          // Moving directly onto another label should keep its position
          // until its own enter handler has recorded the hit.
          if (e.type === "pointerleave" && e.relatedTarget?.closest?.(".site:not(.domainRoot), .pageNode")) return;
          v.hot = v.held = null;
          paint();
        }
      };
      b.onpointerenter = (e) => {
        if (e.pointerType === "mouse") enter(e);
      };
      b.onpointerleave = exit;
      b.onfocus = enter;
      b.onblur = exit;
      el(b, "span");
      return b;
    });
    b.style.setProperty("--color", color);
    b.graphNode = p;
    b.classList.toggle("centered", p === v.focused);
    if (folded(p)) b.dataset.domains = "+" + num(clusters.get(p.community).length);
    else delete b.dataset.domains;
    if (!site && !p.path && !v.detail) b.setAttribute("aria-pressed", String(p === v.selected));
    const bands = memberships(p);
    const inset = bands?.length ? 4 : 0;
    b.style.transform = "translate(" + (x - r + inset) + "px," + (y - r + inset) + "px)";
    b.classList.toggle("shared", !!inset);
    b.classList.toggle("matched", !!v.matches?.has(p));
    b.style.width = b.style.height = 2 * (r - inset) + "px";
    b.style.opacity = opacity;
    const label = b.lastChild;
    const text = site
      ? hosts[host]
      : p.caption || p.path || rows[i][5] || rows[i][7].split("/").filter(Boolean).at(-1) || url(i);
    const n = folded(p) ? 1 : v.detail ? p.count : site ? domainSize(host) : list.length;
    const title = v.onActivate ? p.title : v.detail
      ? (site ? hosts[host] : p.path || snapshotInfo(i)) + " · " + num(p.in || 0) + " in · " + num(p.out || 0) + " out"
      : site
      ? text + " · " + num(n) + " snapshots in scope"
      : p.path
      ? p.target + " · Indexed link"
      : url(i) +
        " · " +
        rows[i][6] +
        " · " +
        typeName[statusOf(i)] +
        (n > 1 ? " · " + num(n) + " records" : "") +
        (small ? "" : " · Double-click to open snapshot");
    if (folded(p)) {
      b.title = "Expand " + text + " cluster · " + num(clusters.get(p.community).length) + " domains";
      b.setAttribute("aria-label", b.title);
    } else if (v.hierarchy) {
      b.info = title;
      updateCounts(b, p);
    } else if (b.title !== title) {
      b.title = title;
      b.setAttribute("aria-label", title);
    }
    measure.font = (site ? "620 " : "550 ") + (small ? 12 : site ? 13.5 : 13) + "px system-ui";
    const nameWidth = Math.ceil(measure.measureText(text).width) + 11;
    // A truncated count can be mistaken for a much smaller number. Give
    // the entire name priority and drop the count first in a tight spot.
    const countWidth = n > 1 ? Math.ceil(num(n).length * (small ? 7.2 : 7.9)) + 6 : 0;
    const limit = small ? 164 : 208;
    const sizes = [[Math.min(limit, nameWidth), false]];
    if (countWidth && nameWidth + countWidth <= limit) sizes.unshift([nameWidth + countWidth, true]);
    if (nameWidth > 88) sizes.push([88, false]);
    const pinned = held && p === hot;
    let best = pinned ? held : null;
    for (const [width, showCount] of pinned ? [] : sizes) {
      const choices = [
        [-width / 2, r + 3],
        [r + 4, -10],
        [-r - 4 - width, -10],
        [-width / 2, -r - 24],
        [-9, r + 3],
        [9 - width, r + 3],
        [-9, -r - 24],
        [9 - width, -r - 24],
      ];
      for (const [j, [a, t]] of choices.entries()) {
        const l = Math.round(x + a),
          u = Math.round(y + t);
        if (
          l < 2 ||
          l + width > w - 2 ||
          u < 3 ||
          u + 21 > h - 2 ||
          boxes.some(([x1, y1, x2, y2]) => l < x2 + 1 && l + width > x1 - 1 && u < y2 && u + 21 > y1)
        )
          continue;
        let score = j * 0.15 + (countWidth && !showCount ? 1.6 : 0) + Math.max(0, nameWidth - width) * 0.15;
        if (best && score >= best.score) continue;
        for (const line of strokes)
          if (overlap(line, l, u, l + width, u + 21))
            score += line.a === hot || line.b === hot ? 10 : line.b === p ? 6 : line.a === p ? 3 : 1;
        if (!best || score < best.score) best = { l, u, width, score, showCount };
      }
      if (best && best.score < 1.5) break;
    }
    label.hidden = !best;
    if (!best) {
      p.label = null;
      continue;
    }
    const { l, u, width: labelWidth, showCount } = best;
    label.style.cssText = "left:" + (l - x + r - 2) + "px;top:" + (u - y + r - 2) + "px;width:" + labelWidth + "px";
    if (inset) label.style.translate = "-" + inset + "px -" + inset + "px";
    const count = showCount ? n : 0;
    if (label.dataset.text !== text || label.dataset.n !== String(count)) {
      label.dataset.n = String(count);
      label.textContent = text;
      label.dataset.text = text;
      if (count > 1) el(label, "small", "", num(count));
    }
    if (!pinned) {
      const box = [l - 1, u - 2, l + labelWidth + 1, u + 23];
      boxes.push(box);
      p.label = { ...best, x, y, box };
    }
    // Reserve a fixed footprint so a streamed count gaining a digit never displaces its label.
    if (v.detail || clusters || !badges || !(bands?.length > 1)) continue;
    const left = clamp(Math.round(l + labelWidth / 2) - 51, 3, w - 105);
    const top = [u + 24, u - 25].find(
      (t) =>
        t >= 2 && t + 22 < h && !boxes.some(([x1, y1, x2, y2]) => left < x2 && left + 102 > x1 && t < y2 && t + 22 > y1)
    );
    if (top == null) continue;
    const badge = sprite("links" + host, () => {
      const button = btn(layer, "", () => select(host), "linkCounts");
      el(button, "span");
      el(button, "span");
      return button;
    });
    updateLinkBadge(badge, p);
    badge.style.cssText = "left:" + left + "px;top:" + top + "px;opacity:" + b.style.opacity;
    boxes.push([left - 1, top - 1, left + 103, top + 23]);
    badges--;
  }
  v.strokes = strokes;
  v.drawn = visible;
  if (v.onActivate) {
    $("caption").textContent = hot?.title || "";
    return;
  }
  const text = hot
    ? sprites.get("page" + d + "/" + hot.key).title
    : collapsed
    ? num([...visible].filter(folded).length) + " collapsed · " + num(shown) + " connections"
    : (overview ? "" : hosts[d] + " · ") +
      num(v.visible.length) +
      " / " +
      num(overview && clusterIndex == null ? scope.byHost.size : v.total) +
      (overview ? " domains" : " pages") +
      (shown ? " · " + num(shown) + (v.pairs ? " / " + num(v.pairs) : "") + " connections" : "");
  // Hit-test only rendered edges. A pointer over a node should never
  // put text along every incident edge or move the surrounding labels.
  if (!overview && !v.detail) for (const b of v.visible) strokes.push({ a: v.root, b, member: true });
  updateActions(v);
  const caption = $("caption");
  if (v.detail) {
    caption.title = caption.textContent = hot ? text : focusInfo();
    return;
  }
  const item = hot || v.selected;
  // The selected page stays inspectable when panned out of view. Hover
  // temporarily takes precedence without changing the saved selection.
  let details = text;
  if (item && !item.path && item.host == null) {
    const incoming = item.arcs.filter((e) => e.b === item).length;
    details = snapshotInfo(item.i);
    if (item.list.length > 1) details += " · " + num(item.list.length) + " captures";
    if (item.arcs.length) details += " · " + num(incoming) + " in · " + num(item.arcs.length - incoming) + " out";
  } else if (item?.host != null) {
    const links =
      item.incoming != null
        ? " · " + num(item.incoming) + " referring domains · " + num(item.outgoing) + " linked domains"
        : "";
    details = hosts[item.host] + " · " + num(domainSize(item.host)) + " snapshots" + links;
    if (item.inlinks != null) details += " · " + linkCountsText(item);
  }
  const parents = item?.arcs.filter((e) => e.crawl).length;
  if (parents) details += " · " + num(parents) + " via crawl";

  caption.title = caption.textContent = details;
}
function paint() {
  if (!layout) return;
  if (!layout.graph && !domainView) return;
  if (!layout.graph?.onActivate && !inDetail()) {
    $("filter").hidden = !domainView?.hasAssets;
    $("back").disabled = !openingDomain && layout.back && zo === 1;
  }
  $("plot").classList.toggle("closeup", !!domainView);
  $("morePages").hidden = !domainView || !domainCursors.get(domainView.d);
  $("detail").hidden = false;
  for (const b of sprites.values()) b.used = false;
  paintGraph(domainView || layout.graph);
  for (const [k, b] of sprites)
    if (!b.used) {
      sprites.delete(k);
      b.remove();
    }
}
// Persist normalized offsets from the map or domain center. Screen pixels
// would land on the wrong region after resizing or sharing across devices.
function savePosition(push = false) {
  clearTimeout(panTimer);
  if (layout?.graph?.onActivate) return;
  if (!layout || reading || anim || openingDomain || gesture) return;
  const hash = graphRoute(),
    opts = options(hash),
    v = domainView;
  const { w, h } = layout;
  for (const key of ["zoom", "selected", "map", "x", "y", "urlcluster", "center"]) opts.delete(key);
  if (v) opts.set("zoom", hosts[v.d]);
  if (v && showAux) opts.set("all", "1");
  if (v) for (const id of v.levels) opts.append("urlcluster", id);
  if (v?.selected) opts.set("selected", rows[v.selected.i][0]);
  if (zo !== (v?.base ?? 1)) opts.set("map", +zo.toFixed(4));
  // Anchor a close-up to a real domain when possible. A new partition
  // can move it far from its old coordinates while references stream in.
  let anchor;
  if (!v && !inDetail() && (zo > 1 || layout.graph?.focused) && layout.graph?.nodes) {
    const nearest = layout.graph.visible.includes(layout.graph.focused)
      ? layout.graph.focused
      : layout.graph.visible.reduce(
          (best, p) =>
            !best || Math.hypot(p.sx - w / 2, p.sy - h / 2) < Math.hypot(best.sx - w / 2, best.sy - h / 2) ? p : best,
          null
        );
    if (nearest) {
      opts.set("center", hosts[nearest.host]);
      anchor = mapPoint(nearest.key);
    }
  }
  const x = ((v?.x ?? anchor?.x ?? w / 2) * zo + dx + (v?.px || 0)) / w - 0.5;
  const y = ((v?.y ?? anchor?.y ?? h / 2) * zo + dy + (v?.py || 0)) / h - 0.5;
  if (Math.abs(x) > 0.00001) opts.set("x", +x.toFixed(5));
  if (Math.abs(y) > 0.00001) opts.set("y", +y.toFixed(5));
  writeRoute(hash.split("?")[0] + (opts.size ? "?" + opts : ""), push);
  if (!v && !inDetail()) resumeScan?.();
  breadcrumbs();
  $("back").disabled = graphRoute() === route() && !parent.history.state?.networkgraph;
}
function fitMap() {
  cancelZoom();
  requestNumber++;
  openingDomain = false;
  $("plot").removeAttribute("aria-busy");
  domainView = null;
  if (layout?.graph && !layout.graph.onActivate) delete layout.graph.focused;
  fly(1, 0, 0);
}
function stopMotion() {
  cancelAnimationFrame(anim);
  anim = aim = null;
}
function fly(z, x, y, landing = null, anchor = null) {
  stopMotion();
  if (!layout) return;
  if (layout.graph) layout.graph.hot = null;
  const a = zo,
    b = dx,
    c = dy,
    start = performance.now(),
    ms = matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : landing ? 320 : 170;
  aim = { z, x, y, landing };
  function frame(now) {
    const t = ms ? 1 - Math.pow(1 - clamp((now - start) / ms, 0, 1), 3) : 1;
    const before = zo;
    zo = a + (z - a) * t;
    dx = b + (x - b) * t;
    dy = c + (y - c) * t;
    if (domainView && anchor) {
      const v = domainView;
      // Keep the page under the pointer fixed as its neighbors spread out.
      v.py *= zo / before;
      v.px *= zo / before;
    }
    if (landing && domainView !== landing && (zo >= landing.base * 0.57 || t === 1)) {
      domainView = landing;
      $("empty").hidden = true;
    }
    if (t === 1) {
      zo = z;
      dx = x;
      dy = y;
      anim = aim = null;
    } else anim = requestAnimationFrame(frame);
    paint();
    if (t === 1) {
      savePosition();
      if (!layout.graph?.onActivate && !landing && !anchor && z === 1 && !inDetail()) refreshGraph(true);
      if (landing) expandDomain(landing.d, requestNumber).catch(reportReadError);
    }
  }
  anim = requestAnimationFrame(frame);
}
function reportReadError(error) {
  $("caption").textContent = error.message;
}
function selectPage(v, i) {
  if (i != null) v.selected = v.pages.get(family(i));
}
async function focusGroup(v, levels) {
  if (domainView !== v || openingDomain) return;
  const ticket = ++requestNumber;
  stopMotion();
  try {
    const next = await snapshotView(v.d, v.x, v.y, v.base, null, levels, v);
    if (domainView !== v || ticket !== requestNumber || next === v) return;
    domainView = next;
    zo = v.base;
    dx = layout.w / 2 - v.x * zo;
    dy = layout.h / 2 - v.y * zo;
    $("detail").replaceChildren();
    sprites.clear();
    paint();
    savePosition(true);
    expandDomain(v.d, ticket).catch(reportReadError);
  } catch (error) {
    reportReadError(error);
  }
}
async function refreshDomain(v) {
  if (!v || v !== domainView || openingDomain || anim || dragging) return;
  if (scope.dirty) scope = scopeOf();
  await snapshotView(v.d, v.x, v.y, v.base, v);
  if (domainView === v && !openingDomain) paint();
}
async function zoomDomain(d, restore = null, anchor = null) {
  if (!scope.byHost.has(d)) return select(d);
  if (openingDomain?.d === d) return;
  const scene = layout,
    ticket = ++requestNumber;
  const current = () => layout === scene && ticket === requestNumber;
  // Commit user intent before the first catalog request. A second click
  // supersedes a pending destination without adding a phantom Back step.
  stopMotion();
  const before = openingDomain?.before || graphRoute();
  const push = !openingDomain;
  openingDomain = { d, levels: [], before };
  if (!restore) {
    const opts = new URLSearchParams({ zoom: hosts[d] });
    if (showAux) opts.set("all", "1");
    if (options().has("cluster")) opts.set("cluster", options().get("cluster"));
    writeRoute(route() + "?" + opts, push);
  }
  $("plot").setAttribute("aria-busy", "true");
  $("back").disabled = false;
  breadcrumbs();
  try {
    if (!restore) await scene.ready;
    if (!current()) return;
    // The domain can be absent from the current partition while the
    // collection is still streaming. Its own catalog is already queryable.
    const p = mapPoint(d) || { x: scene.w / 2, y: scene.h / 2 };
    // Center the clicked cluster while its page catalog is in flight.
    if (!restore && !anchor && !domainView && scene.graph?.nodes.has(d) && !catalogDone && !domainCursors.has(d)) {
      const z = Math.max(1.65, zo);
      scene.graph.focused = scene.graph.nodes.get(d);
      fly(z, scene.w / 2 - p.x * z, scene.h / 2 - p.y * z);
    }
    const selected = restore?.get("selected") ?? rows[anchor?.i]?.[0];
    // Zooming out of a URL already gives us the selected capture. Show
    // its neighborhood while expandDomain fetches the rest of the site.
    const known = selected && scope.byHost.get(d).includes(byID.get(selected));
    if (!catalogDone && (!known || restore?.has("urlcluster"))) await domainPage(d);
    if (!current()) return;
    if (!known && selected && /^[0-9a-f]{32}$/i.test(selected)) await loadRoot(selected);
    if (!current()) return;
    const base = 10;
    const levels = restore?.getAll("urlcluster") || [];
    // A bookmarked community can be represented by a page past the
    // first keyset window. Seek to its capture rather than paging the site.
    for (const id of new Set(levels)) {
      if (!domainCursors.get(d) || catalogDone) break;
      if (!current()) return;
      if (!byID.has(id) && /^[a-f0-9]{32}$/i.test(id)) await loadRoot(id);
    }
    if (!current()) return;
    const next = await snapshotView(d, p.x, p.y, base, null, levels);
    if (!current()) return;
    if (!next.total) {
      $("caption").textContent = "No snapshots in this selection";
      return;
    }
    openingDomain = false;
    $("plot").removeAttribute("aria-busy");
    const switching = !!domainView;
    if (switching) {
      // Cluster buttons carry the previous domain's membership and route.
      $("detail").replaceChildren();
      sprites.clear();
    }
    if (anchor) {
      await crossfade(() => {
        if (!current()) return;
        domainView = next;
        selectPage(next, anchor.i);
        $("empty").hidden = true;
        zo = base;
        dx = anchor.x - p.x * base;
        dy = anchor.y - p.y * base;
        paint();
        breadcrumbs();
      });
    } else if (restore || switching) {
      stopMotion();
      domainView = next;
      $("empty").hidden = true;
      selectPage(next, byID.get(selected));
      zo = clamp(Number(restore?.get("map")) || base, base * 0.62, base * 3.8);
      dx = scene.w / 2 - p.x * zo;
      dy = scene.h / 2 - p.y * zo;
      next.px = scene.w * (Number(restore?.get("x")) || 0);
      next.py = scene.h * (Number(restore?.get("y")) || 0);
      paint();
      breadcrumbs();
    } else {
      fly(base, scene.w / 2 - p.x * base, scene.h / 2 - p.y * base, next);
    }
    if (restore || switching || anchor) expandDomain(d, ticket, byID.get(selected)).catch(reportReadError);
  } catch (error) {
    if (current()) reportReadError(error);
  } finally {
    if (ticket === requestNumber && openingDomain) {
      openingDomain = false;
      $("plot").removeAttribute("aria-busy");
      if (!restore) writeRoute(before);
      breadcrumbs();
    }
  }
}
// Keep the old layout visible until the replacement is painted. Native
// transitions capture the canvas too, without duplicating live DOM nodes.
async function crossfade(update) {
  if (!document.startViewTransition || matchMedia("(prefers-reduced-motion: reduce)").matches) return update();
  const transition = document.startViewTransition(update);
  await transition.finished;
}
let zoomGuide, snapTimer, hideTimer, gesture;
function cancelZoom() {
  clearTimeout(snapTimer);
  if (gesture) zoomGuide.classList.remove("visible");
  gesture = null;
}
function showLevel(value, snap) {
  if (!zoomGuide) {
    zoomGuide = el($("plot"), "div", "zoomLevels");
    zoomGuide.setAttribute("aria-hidden", "true");
    for (const label of ["Global", "Cluster", "Domains", "Domain", "URL"]) el(zoomGuide, "span", "", label);
  }
  clearTimeout(hideTimer);
  zoomGuide.classList.add("visible");
  zoomGuide.classList.toggle("snap", snap);
  zoomGuide.style.setProperty("--level", value);
  for (const [i, label] of [...zoomGuide.children].entries())
    label.classList.toggle("current", i === Math.round(value));
  if (snap) hideTimer = setTimeout(() => zoomGuide.classList.remove("visible"), 1000);
}
function zoomAt(mult, x = layout?.w / 2, y = layout?.h / 2, step = false) {
  if (!Number.isFinite(mult) || !Number.isFinite(x + y)) return;
  if (layout?.graph?.onActivate) return scaleAt(clamp((aim?.z ?? zo) * mult, 1, layout.graph.card ? 16 : 8), x, y);
  if (!gesture && (!layout || reading || openingDomain || aim?.landing)) return;
  const v = domainView;
  const base = inDetail() ? 4 : v ? 3 : clusterIndex != null ? 1 : 0;
  const g = (gesture ??= {
    level: base + Math.log2((aim?.z ?? zo) / (v?.base || 1)),
    max: inDetail() ? 4 + Math.log2(3) : 4,
  });
  // Accumulate input even while a keyset read, worker or crossfade is
  // pending. Never reinterpret inertia as a hit on the replacement layout.
  if (!g.busy && (g.x == null || Math.hypot(x - g.x, y - g.y) > 5)) {
    g.x = x;
    g.y = y;
    // A wheel over a node chooses it. Empty space between nodes, keys
    // and buttons follow the selected route. Without a prior selection,
    // follow the nearest visible capture so zoom cannot stall in a gap.
    const view = v || layout.graph;
    const anchor = v ? v.selected : view?.focused;
    const closest = view?.visible?.reduce((best, p) => {
      if (v && p.i == null) return best;
      const dist = Math.hypot(p.sx - x, p.sy - y);
      return dist < (best?.dist ?? Infinity) ? { p, dist } : best;
    }, null);
    const hit = !step && closest && closest.dist <= closest.p.r + 6;
    const near = hit ? closest.p : anchor || closest?.p;
    g.d = v?.d ?? near?.host;
    g.i = v ? near?.i : near?.selectedPage;
    if (!v && !inDetail() && near) layout.graph.focused = near;
  }
  g.level = clamp(g.level + Math.log2(mult), 0, g.max);
  g.snap = step;
  showLevel(Math.min(4, g.level), step);
  clearTimeout(snapTimer);
  if (step) return advanceZoom(g);
  snapTimer = setTimeout(() => {
    g.snap = true;
    advanceZoom(g);
  }, 160);
  advanceZoom(g);
}
async function advanceZoom(g) {
  if (gesture !== g || g.busy) return;
  g.busy = true;
  try {
    // Global, Cluster and Domains share a continuous camera. Only crossing
    // into a site's pages or into a URL changes the underlying graph.
    while (gesture === g) {
      const { x, y } = g;
      const v = domainView;
      const next = Math.min(4, Math.round(g.level));
      if (inDetail() && next < 4) {
        const opts = new URLSearchParams({ zoom: hosts[focusDomain()] });
        if (returnMap?.domainView.d === focusDomain()) {
          const cluster = options(returnMap.hash).get("cluster");
          if (cluster) opts.set("cluster", cluster);
          for (const id of returnMap.domainView.levels) opts.append("urlcluster", id);
        }
        if (focus >= 0) opts.set("selected", rows[focus][0]);
        g.d = focusDomain();
        g.i = focus >= 0 ? focus : null;
        // An early zoom out can beat the collection summary. Keep the
        // URL interactive until its parent has real domain coordinates.
        await overviewReady;
        if (gesture !== g) return;
        await crossfade(async () => {
          await navigate(route() + "?" + opts, true);
          if (!domainView) return;
          const p = domainView.selected || domainView.root;
          if (!Number.isFinite(p.sx)) return;
          dx += x - p.sx;
          dy += y - p.sy;
          paint();
        });
        if (inDetail()) break;
      } else if (v && next < 3) {
        g.d = v.d;
        g.i = v.selected?.i;
        await crossfade(() => {
          stopMotion();
          domainView = null;
          requestNumber++;
          const p = mapPoint(v.d);
          if (p) {
            layout.graph.focused = layout.graph.nodes.get(v.d);
            layout.graph.focused.selectedPage = g.i;
          } else g.level = 0;
          zo = p ? (clusterIndex == null ? 4 : 2) : 1;
          dx = p ? x - p.x * zo : 0;
          dy = p ? y - p.y * zo : 0;
          paint();
          breadcrumbs();
        });
      } else if (!inDetail() && !v && next >= 3 && scope.byHost.has(g.d)) {
        await zoomDomain(g.d, null, g);
        if (!domainView) {
          g.level = 2;
          continue;
        }
      } else if (v && next === 4 && (g.i != null || Math.hypot(x - v.root.sx, y - v.root.sy) < 40)) {
        const hash = g.i != null ? route(g.i) : domainRoute(v.d);
        // Reading archived links can require remote storage. A native
        // view transition freezes the whole page until its callback ends.
        await navigate(hash, true);
        if (!layout) break;
        dx = x - layout.w / 2;
        dy = y - layout.h / 2;
        paint();
        if (!inDetail()) break;
      } else if (!next && clusterIndex != null) {
        await crossfade(() => navigate(route(), true));
      } else {
        const base = inDetail() ? 4 : v ? 3 : clusterIndex != null ? 1 : 0;
        const limit = inDetail() ? 4 : v ? 3 : 2;
        const target = g.snap ? Math.min(next, limit) : Math.min(g.level, limit + 0.49);
        if (g.snap) {
          gesture = null;
          showLevel(target, true);
        }
        const z = (v?.base || 1) * 2 ** ((inDetail() && g.level > 4 ? g.level : target) - base);
        const site = !v && !inDetail() && z > 1 ? mapPoint(g.d) : null;
        if (site) fly(z, x - site.x * z, y - site.y * z, null, { x, y });
        else scaleAt(Math.max(z, base === 0 ? 1 : 0.72), x, y);
        break;
      }
    }
  } catch (error) {
    cancelZoom();
    reportReadError(error);
  } finally {
    g.busy = false;
  }
}
function scaleAt(z, x, y) {
  const prior = aim || { z: zo, x: dx, y: dy };
  const scale = z / prior.z;
  let tx = x - (x - prior.x) * scale,
    ty = y - (y - prior.y) * scale;
  if ((layout.graph?.onActivate || !inDetail()) && z < prior.z && z < 1.35) {
    tx *= Math.max(0, z - 1) / 0.35;
    ty *= Math.max(0, z - 1) / 0.35;
  }
  fly(z, tx, ty, null, { x, y });
}
let dragging = false;
function initDrag() {
  if ($("resetNodes")) return;
  const b = btn($("zoom"), "Reset layout", resetNodes);
  b.id = "resetNodes";
  b.hidden = true;
  $("zoom").prepend(b);
}
function bindZoom() {
  initDrag();
  const plot = $("plot"),
    pointers = new Map();
  const hint = el(plot, "span", "edgeLabel");
  hint.hidden = true;
  plot.onpointerleave = () => (hint.hidden = true);
  plot.addEventListener("pointermove", (event) => {
    hint.hidden = true;
    const v = domainView || layout?.graph;
    const best = edgeAt(event, v);
    plot.classList.toggle("inspect", !!best && !v.onActivate && !best.member);
    if (!best) return;
    const rect = plot.getBoundingClientRect();
    const x = event.clientX - rect.x, y = event.clientY - rect.y;
    const label = (p) => v.onActivate ? p.caption : p === v.root ? (v.detail ? focusName() : hosts[v.d]) : hosts[p.host] || p.path || url(p.i);
    const endpoint = (p) => short(label(p), 34) + (v.folded?.has(p.community) ? " cluster" : "");
    hint.textContent = endpoint(best.a) + (best.undirected ? " — " : " → ") + endpoint(best.b) + " · " + edgeLabel(v, best);
    hint.hidden = false;
    hint.style.left = clamp(x - hint.offsetWidth / 2, 4, rect.width - hint.offsetWidth - 4) + "px";
    hint.style.top = (y > 38 ? y - 34 : y + 12) + "px";
  });
  plot.addEventListener("click", (event) => {
    const v = domainView || layout?.graph;
    if (v?.onActivate) return;
    const edge = edgeAt(event, v);
    if (edge && !edge.member) inspectEdge(v, edge);
  });
  // Hit test the same segments on tap and hover. Membership guides
  // have no saved references and must not obscure real arrows on touch.
  function edgeAt(event, v) {
    if (gesture || anim || dragging || !v?.strokes || event.target.closest("button,a,input")) return;
    const rect = plot.getBoundingClientRect();
    const x = event.clientX - rect.x,
      y = event.clientY - rect.y;
    let best,
      distance = event.pointerType === "touch" ? 11 : 6;
    for (const e of v.strokes) {
      if (event.type === "click" && e.member) continue;
      const { a, b } = e;
      const [ax, ay, bx, by] = e.segment || [a.sx, a.sy, b.sx, b.sy];
      const u = bx - ax, t = by - ay;
      const k = ((x - ax) * u + (y - ay) * t) / (u * u + t * t);
      if (!(k > 0 && k < 1)) continue;
      const delta = Math.hypot(x - ax - k * u, y - ay - k * t);
      if (delta < distance) {
        best = e;
        distance = delta;
      }
    }
    return best;
  }
  const more = btn($("zoom"), "More pages", async () => {
    const v = domainView;
    more.disabled = true;
    try {
      await domainPage(v.d, true);
      if (domainView === v) {
        await refreshDomain(v);
        if (domainView?.d === v.d) await expandDomain(v.d, requestNumber);
      }
    } finally {
      more.disabled = false;
    }
  });
  // The cursor can arrive between pointerdown and click. Keep the
  // +/- controls anchored to the right as More pages appears.
  $("zoom").prepend(more);
  more.id = "morePages";
  more.hidden = true;
  const stepZoom = (direction) => zoomAt((layout?.graph?.onActivate ? 1.52 : 2) ** direction, undefined, undefined, true);
  if ($("explorer")) {
    const toggle = btn($("zoom"), "", () => collapseClusters(layout.graph));
    toggle.id = "collapse";
    toggle.hidden = true;
    $("zoom").prepend(toggle);
  }
  $("plus").onclick = () => stepZoom(1);
  $("minus").onclick = () => stepZoom(-1);
  $("fit").onclick = fitMap;
  plot.onwheel = (e) => {
    // A bibliography can extend down the page. Let normal scrolling reach
    // every paper while retaining pinch zoom and the map controls.
    if (layout?.graph?.card && !e.ctrlKey && !e.shiftKey) return;
    settling?.();
    hint.hidden = true;
    e.preventDefault();
    const rect = plot.getBoundingClientRect();
    const delta = e.deltaY * (e.deltaMode ? 18 : 1);
    if (e.shiftKey || Math.abs(e.deltaX) > Math.abs(delta)) {
      pan(-e.deltaX, -delta);
      return;
    }
    zoomAt(Math.exp(-clamp(delta * (e.ctrlKey ? 0.012 : 0.004), -0.7, 0.7)), e.clientX - rect.x, e.clientY - rect.y);
  };
  const pan = (x, y) => {
    cancelZoom();
    stopMotion();
    if (!layout) return;
    if (layout.graph) {
      layout.graph.hot = null;
      if (!layout.graph.card) layout.graph.focused = null;
    }
    if (domainView) {
      domainView.hot = null;
      domainView.px += x;
      domainView.py += y;
    } else {
      const { w, h } = layout;
      dx = clamp(dx + x, w * (0.7 - zo), w * 0.3);
      const bottom = h;
      dy = clamp(dy + y, h * 0.7 - bottom * zo, h * 0.3);
    }
    paint();
    clearTimeout(panTimer);
    panTimer = setTimeout(savePosition, 120);
  };
  let skipClick = false,
    grab;
  plot.onpointerdown = (e) => {
    settling?.();
    hint.hidden = true;
    if (e.button || e.target.closest("#zoom,.share,.linkCounts,a,input")) return;
    cancelZoom();
    if (!pointers.size) skipClick = dragging = false;
    const b = e.target.closest(".site,.pageNode");
    grab = !pointers.size && b?.graphNode ? { p: b.graphNode, v: domainView || layout.graph } : null;
    if (grab) {
      // A fast click can arrive before the flight ends. Complete that
      // navigation before handling the page selection or drag.
      if (aim?.landing && domainView === aim.landing) {
        ({ z: zo, x: dx, y: dy } = aim);
        stopMotion();
        savePosition();
        expandDomain(domainView.d, requestNumber).catch(reportReadError);
      }
      stopMotion();
      e.preventDefault();
      // Move the entire community, including hidden members. Zooming in
      // later must still reveal its pages in the same relative positions.
      if (grab.v?.grouped && (e.shiftKey || grab.v.folded?.has(grab.p.community))) {
        grab.members = new Map(
          grab.v.tree
            .data()
            .filter((q) => (grab.v.fine ? q.sub === grab.p.sub : q.community === grab.p.community))
            .map((q) => [q, 1])
        );
      }
    }
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
  };
  plot.onpointermove = (e) => {
    const old = pointers.get(e.pointerId);
    if (!old) return;
    const x = e.clientX,
      y = e.clientY;
    if (!dragging && Math.hypot(x - old.x, y - old.y) < 4) return;
    dragging = skipClick = true;
    plot.setPointerCapture(e.pointerId);
    pointers.set(e.pointerId, { x, y });
    if (pointers.size === 2) {
      const other = [...pointers.values()].find((p) => p !== pointers.get(e.pointerId)),
        rect = plot.getBoundingClientRect();
      const dist = (p) => Math.max(1, Math.hypot(p.x - other.x, p.y - other.y));
      zoomAt(dist({ x, y }) / dist(old), (x + other.x) / 2 - rect.x, (y + other.y) / 2 - rect.y);
    } else if (grab) {
      const { p, v } = grab;
      if (v) {
        v.hot = p;
        v.dragTargets ??= v.drawn;
        grab.members ??= dragWeights(v, p);
        for (const [q, weight] of grab.members) {
          movePoint(v, q, q.x + (weight * (x - old.x)) / v.scaleX, q.y + (weight * (y - old.y)) / v.scaleY);
          v.pins.set(q.key, [q.x, q.y]);
        }
        paint();
      }
    } else pan(x - old.x, y - old.y);
  };
  const release = (e) => {
    pointers.delete(e.pointerId);
    if (dragging && grab?.v) {
      grab.v.hot = null;
      paint();
      if (grab.members && physics) settleDrop(grab.v, grab.members);
      else grab.v.dragTargets = null;
    }
    grab = null;
    if (!pointers.size && dragging) {
      dragging = false;
      savePosition();
    }
  };
  plot.addEventListener("dragstart", (e) => e.preventDefault());
  window.addEventListener("pointerup", release);
  window.addEventListener("pointercancel", release);
  plot.addEventListener(
    "click",
    (e) => {
      if (skipClick && e.detail) {
        e.preventDefault();
        e.stopPropagation();
        skipClick = false;
      }
    },
    true
  );
  window.addEventListener("keydown", (e) => {
    if (document.querySelector("dialog[open]") || e.target.closest("input,select,textarea") || e.ctrlKey || e.metaKey) return;
    if (["+", "=", "-", "0"].includes(e.key)) {
      e.preventDefault();
      e.key === "0" ? fitMap() : stepZoom(e.key === "-" ? -1 : 1);
    }
  });
}
