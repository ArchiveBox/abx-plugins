"use strict";
let domainView,
  openingDomain = false,
  anim,
  aim,
  panTimer,
  requestNumber = 0;
const clamp = (x, a, b) => Math.max(a, Math.min(b, x));
const sprites = new Map();
function resetZoom() {
  requestNumber++;
  openingDomain = false;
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
  for (const node of [$("net"), $("points")]) node.style.cssText = "";
}
// Pin coordinates in graph space, not screen pixels. Keep the scope
// and level in the key so a domain and one of its pages cannot collide.
const moved = new Map();
function pins(v = domainView) {
  const id = [view, view === "overlaps" ? layout.graph?.center : clusterIndex, focus, relationKey(), v?.d].join("/");
  if (!moved.has(id)) moved.set(id, new Map());
  return moved.get(id);
}
function relationKey() {
  return focus >= 0 ? relation + "/" + (branch?.dir || "") + "/" + (branch?.d ?? "") : "";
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
function resetNodes() {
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
  if (focus >= 0) draw();
  else paint();
}
function prepareZoom() {
  initDrag();
  $("resetNodes").hidden = !pins().size;
  if (focus >= 0) {
    paint();
    return;
  }
  layout.back = $("back").disabled;
  if (!layout.small) {
    const hint = document.createElement("span");
    hint.className = "zoomHint";
    hint.textContent = layout.graph?.bands
      ? layout.graph.single
        ? "Zoom for more domains · Counts sit toward the destination"
        : "Select a percentage to explore a cluster"
      : layout.graph?.grouped
      ? "Drag a node · Shift-drag a cluster · Scroll to zoom"
      : "Drag a node · Scroll to zoom";
    $("caption").prepend(hint);
  }
  paint();
}
function mapPoint(d) {
  const p = layout?.graph?.nodes?.get(d);
  return p && { x: layout.w / 2 + p.x * (layout.w - 82), y: layout.h / 2 + p.y * (layout.h - 86) };
}
function sprite(key, create) {
  if (!sprites.has(key)) sprites.set(key, create());
  const b = sprites.get(key);
  b.used = true;
  return b;
}
async function snapshotView(d, x, y, base, previous, levels = previous?.levels || []) {
  const cluster = layout.graph?.urls ? layout.graph.nodes.get(d) : null;
  const back = { z: zo, x: dx, y: dy },
    ids = cluster ? cluster.vertices.flatMap((n) => layout.graph.members[n]) : scope.byHost.get(d),
    pages = new Map(),
    outside = new Map(),
    edges = new Map();
  const node = (key, i, host) => ({ key, i, host, list: [], degree: 0, arcs: [] });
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
      if (!outside.has(u[6])) outside.set(u[6], { ...node(u[6], -1), path: u[2] || "/", target: u[1] + u[2] });
      return outside.get(u[6]);
    }
    const host = i >= 0 ? rows[i][1] : u[0];
    if (!outside.has(host)) outside.set(host, node("h" + host, null, host));
    return outside.get(host);
  }
  // Track exact targets before grouping by destination domain. A single
  // profile repeated in footers is different from 66 distinct articles.
  function connect(s, t, crawl, u) {
    if (cluster && (t < 0 || !pages.has(family(s)) || !pages.has(family(t)))) return;
    if (!scope.keep.has(s) || (crawl && !scope.keep.has(t))) return;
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
    const common = !crawl && (cluster || rows[s][1] === d) && scope.repeated(s, u);
    // Inbound links already collapse to one arrow per referring domain
    // and target page. Even a site-wide footer can be its only backlink.
    if (common) {
      a.repeated ??= new Set();
      a.repeated.add(b);
      return;
    }
    const key = a.key + ":" + b.key;
    if (edges.has(key)) return;
    const arc = { a, b, crawl, s, t };
    edges.set(key, arc);
    a.degree++;
    b.degree++;
    a.arcs.push(arc);
    b.arcs.push(arc);
  }
  for (const i of ids) {
    if (view !== "links") {
      connect(rows[i][2], i, true);
      for (const j of children.get(i) || []) if (rows[j][1] !== d) connect(i, j, true);
    }
    if (view !== "crawl") {
      for (const u of rowsFor(i)) if (domLink(u) && !background(u)) connect(i, u[3], false, u);
    }
  }
  if (view !== "crawl")
    for (const [key, p] of pages) {
      for (const { i, u } of reverseLinks.get(key) || [])
        if (rows[i][1] !== d && domLink(u) && !background(u)) connect(i, p.i, false, u);
    }
  // A refresh can cover thousands of unrelated captures. Reuse the
  // existing layout until this domain actually gains a page or an edge.
  const signature = [...edges.keys()];
  if (
    previous &&
    pages.size === previous.pages.size &&
    previous.signature.length === signature.length &&
    signature.every((key, i) => key === previous.signature[i])
  )
    return previous;
  let nodes = [...pages.values(), ...outside.values()];
  let links = [...edges.values()];
  const outgoing = new Map();
  for (const e of links) inc(outgoing, e.a);
  for (const e of links) e.weight = 1 / outgoing.get(e.a);
  for (const p of nodes) {
    p.priority = p.arcs.reduce((n, e) => n + e.weight, 0);
    p.size = p.host == null ? 0.76 + Math.log2(1 + p.priority) * 0.22 : 1.1;
    p.list.sort(
      (a, b) =>
        Number(stored(b)) - Number(stored(a)) ||
        Number(!!linkCounts[b]) - Number(!!linkCounts[a]) ||
        rows[b][6].localeCompare(rows[a][6])
    );
    if (p.list.length) p.i = p.list[0];
  }
  distinguishPages([...pages.values()]);
  // Run Leiden on the local URL graph, including observed external sites.
  // A community can split differently once the surrounding hubs are gone.
  // Use a real member as its URL anchor, never a transient partition number.
  const path = [],
    sizes = [];
  let groups;
  while (nodes.length >= 6 && links.length >= 3) {
    const index = new Map(nodes.map((p, i) => [p, i]));
    const labels = await solve({
      count: nodes.length,
      edges: links.map((e) => [index.get(e.a), index.get(e.b), e.weight]),
    });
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
    const keep = new Set(members);
    nodes = members;
    links = links.filter((e) => keep.has(e.a) && keep.has(e.b));
    groups = null;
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
  const tree = await layoutGraph(nodes, links, groups ? [layout.w, layout.h] : null);
  return {
    d,
    groups,
    grouped: !!groups,
    levels: path,
    sizes,
    requested: levels,
    x,
    y,
    base,
    tree,
    pages,
    signature,
    cluster,
    connected: !!links.length,
    total: nodes.filter((p) => p.list.length).length,
    px: 0,
    py: 0,
    back,
  };
}
function updateCounts(button, p) {
  const text =
    button.info +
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
function paintGraph(v, edgesOnly = false) {
  const { w, h, small } = layout,
    { d, overview } = v,
    layer = $("detail");
  const ratio = overview ? zo : zo / v.base,
    open = overview ? 1 : clamp((ratio - 0.54) / 0.46, 0, 1);
  // Independent axis fitting would stretch four URLs to the edges of
  // a desktop monitor. Fit small neighborhoods around their common center.
  const breadth = overview ? Infinity : Math.max(2, Math.sqrt(v.total + v.signature.length)) * 132;
  const scale = ratio * (0.18 + 0.82 * open),
    width = Math.min(w - 82, breadth * 1.4) * scale,
    height = Math.min(h - 86, breadth) * scale;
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
  // The fitted cluster ID is stable across the map, ring, fan and
  // selected cluster. Position in a domain's sorted list of shares is not.
  const group = (p) => (fine ? p.sub : v.bands?.[p.community]?.k ?? p.community);
  const memberships = (p) =>
    p === v.hub
      ? v.bands
      : !v.bands && view === "combined" && overview && !fine && clusterIndex == null
      ? p.group?.mix
      : null;
  v.fine = fine;
  const dots = [];
  const candidates = [],
    left = (-cx - 32) / width,
    right = (w - cx + 32) / width,
    top = (-cy - 32) / height,
    bottom = (h - cy + 32) / height;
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
  const active = v.hot || v.selected;
  // Hover may light additional edges, but only deliberate selection can
  // promote a hidden neighbor into the collision pass and displace a label.
  const extra = v.selected?.repeated;
  candidates.sort(
    (a, b) =>
      Number(b === v.focused) - Number(a === v.focused) ||
      Number(b === v.selected) - Number(a === v.selected) ||
      Number(!!b.original) - Number(!!a.original) ||
      Number(!!extra?.has(b)) - Number(!!extra?.has(a)) ||
      Number(b.key === v.center) - Number(a.key === v.center) ||
      Number(!!a.satellite) - Number(!!b.satellite) ||
      Number(!!b.core) - Number(!!a.core) ||
      (fine ? b.local - a.local : b.priority - a.priority) ||
      b.list.length - a.list.length
  );
  v.visible = [];
  for (const p of candidates) {
    if (v.single && !p.core) {
      const x = cx + p.x * width,
        y = cy + p.y * height;
      if (p !== v.focused && !p.original && (ratio < 1.32 || used.find(x, y, small ? 68 : 94))) {
        dots.push([x, y]);
        continue;
      }
    }
    if (v.grouped && !v.single && !p.core && p.key !== v.center && ratio < (p.satellite ? 2 : 1.15)) continue;
    if (
      !overview &&
      !p.degree &&
      p !== v.selected &&
      !extra?.has(p) &&
      (p.host != null || (v.total > 30 && v.connected && ratio < 1.6))
    )
      continue;
    p.sx = cx + p.x * width;
    p.sy = cy + p.y * height;
    p.r =
      p === v.hub
        ? small
          ? 29
          : 39
        : overview && !v.unlinked
        ? clamp(9 + p.size * 3, 11, 23)
        : p.host != null
        ? 13
        : clamp(p.size * 8, p.path ? 5 : 10, 15);
    if (p !== v.hub && memberships(p)?.length) p.r += 4;
    // Keep label density close to the fit view as more communities
    // appear. Weak neighbors get the remaining space at deep zoom.
    const separation =
      v.hierarchy && !p.core
        ? clamp(Math.sqrt((w * h) / 270), 44, 79)
        : v.grouped && p.core
        ? p.r + 19
        : Math.max(p.r + (overview ? 18 : 11), (overview ? 49 : 36) / Math.sqrt(ratio));
    if (!v.bands && !(p.original && (!v.grouped || p.core)) && used.find(p.sx, p.sy, separation)) continue;
    if (overview || (p.host == null && !p.path)) v.visible.push(p);
    visible.add(p);
    used.add(p);
  }
  const canvas = sprite("lines", () => el(layer, "canvas")),
    res = Math.min(2, devicePixelRatio);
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
  // A single shared vertex and disjoint sets of actual peers keep the
  // overlap visible without cloning a domain or drawing inferred arrows.
  if (dots.length) {
    ctx.save();
    ctx.fillStyle = clusterColors[v.single.k % clusterColors.length];
    ctx.globalAlpha = hot ? 0.05 : 0.24;
    ctx.beginPath();
    for (const [x, y] of dots) {
      ctx.moveTo(x + 1.6, y);
      ctx.arc(x, y, 1.6, 0, Math.PI * 2);
    }
    ctx.fill();
    ctx.restore();
  }
  const marks = [],
    regions = [];
  if (v.bands && !v.single) {
    const { hub, bands } = v;
    const bins = bands.map(() => []);
    for (const p of visible) if (p !== hub) bins[p.community].push(p);
    for (const [k, members] of bins.entries()) {
      if (!members.length) continue;
      const m = bands[k],
        color = clusterColors[m.k % clusterColors.length];
      const ax = members.reduce((s, p) => s + p.sx, 0) / members.length;
      const ay = members.reduce((s, p) => s + p.sy, 0) / members.length;
      const x = cx + hub.x * width,
        y = cy + hub.y * height;
      const r = Math.hypot(ax - x, ay - y) || 1,
        ux = (ax - x) / r,
        uy = (ay - y) / r;
      const radius = Math.min(...members.map((p) => Math.hypot(p.sx - x, p.sy - y)));
      const offset = Math.max(small ? 45 : 63, radius - (small ? 32 : 47));
      const bx = x + ux * offset,
        by = y + uy * offset;
      const muted = hot && hot !== hub && hot.community !== k;
      ctx.save();
      ctx.fillStyle = color;
      ctx.globalAlpha = muted ? 0.022 : 0.06 + 0.2 * m.share;
      ctx.beginPath();
      const wing = Math.min(45, 12 + 64 * Math.sqrt(m.share));
      ctx.moveTo(x, y);
      ctx.lineTo(ax + uy * wing, ay - ux * wing);
      ctx.lineTo(ax - uy * wing, ay + ux * wing);
      ctx.closePath();
      ctx.fill();
      ctx.restore();
      marks.push({ k, m, color, bx, by, muted });
    }
  }
  if (v.grouped) {
    const areas = new Map();
    for (const p of visible) if (!p.satellite && p !== v.hub && group(p) >= 0) push(areas, group(p), p);
    for (const [k, members] of areas) {
      if (
        (!v.groups && areas.size === 1) ||
        (!v.bands && members.length < 2) ||
        ratio > (v.hierarchy || v.bands || v.groups ? 5 : 1.8)
      )
        continue;
      // The hull includes node radii. Offset the convex boundary once so
      // narrow groups and large ones have the same tint and edge weight.
      const hull = d3.polygonHull(
        members.flatMap((p) =>
          Array.from({ length: 24 }, (_, j) => {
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
        (hot && hot !== v.hub && k !== group(hot) ? 0.32 : 1) *
        (v.hierarchy || v.bands || v.groups ? clamp((5 - ratio) / 1.4, 0, 1) : clamp((1.8 - ratio) / 0.55, 0, 1));
      const area = new Path2D();
      for (const [x, y] of hull) area.lineTo(x, y);
      area.closePath();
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
  const edges = [];
  // A page hover exposes its own frequently repeated links. Keep them
  // out of the force simulation so global navigation cannot pull otherwise
  // unrelated articles into a single clique.
  if (hot?.repeated)
    for (const b of hot.repeated)
      if (visible.has(b)) {
        edges.push({ a: hot, b, repeated: true });
        near.add(b);
      }
  // Keep spokes when the center moves beyond the screen. Clip them
  // to the canvas and retain the true direction on the visible side.
  if (v.single && !visible.has(v.hub)) {
    v.hub.sx = cx + v.hub.x * width;
    v.hub.sy = cy + v.hub.y * height;
    for (const e of v.hub.arcs) if (visible.has(e.a) || visible.has(e.b)) edges.push(e);
  }
  for (const p of visible)
    for (const e of p.arcs) {
      if (e.a !== p || !visible.has(e.b)) continue;
      // The bridge is the subject of a drill-down. Preserve both
      // directions and keep the local context along its perimeter.
      if (v.single && e.a !== v.hub && e.b !== v.hub && hot !== e.a && hot !== e.b) {
        const diff = Math.abs(e.a.angle - e.b.angle);
        if (!e.a.core || !e.b.core || Math.min(diff, 2 * Math.PI - diff) > (2.4 * Math.PI) / v.limit) continue;
      }
      if (
        v.bands &&
        !v.single &&
        e.a !== v.hub &&
        e.b !== v.hub &&
        e.a.community !== e.b.community &&
        hot !== e.a &&
        hot !== e.b
      )
        continue;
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
  const compact = (v.single || (v.hierarchy && clusterIndex != null)) && visible.size <= 12;
  if (!v.single && edges.length > visible.size * 1.65 && !(compact && edges.length <= Math.max(12, visible.size * 3))) {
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
    for (const [e] of ranked) if (drawn.size < visible.size * 1.6) drawn.add(e);
  }
  edges.sort((e, f) => Number(!!f.repeated) - Number(!!e.repeated) || f.b.degree - e.b.degree);
  const strokes = [];
  let shown = 0;
  for (const e of edges) {
    const { a, b, crawl, repeated } = e;
    const lit = hot === a || hot === b;
    if (!lit && !repeated) {
      if (drawn.size && !drawn.has(e)) continue;
    }
    shown++;
    strokes.push(e);
    ctx.setLineDash(repeated || group(a) !== group(b) ? [5, 5] : []);
    ctx.globalAlpha =
      (lit ? 0.96 : hot ? 0.065 : repeated ? 0.67 : group(a) !== group(b) ? 0.4 : edges.length > 180 ? 0.37 : 0.64) *
      open;
    ctx.strokeStyle = ctx.fillStyle = lit
      ? "#146aa6"
      : repeated
      ? "#4d6da1"
      : overview || v.groups
      ? clusterColors[group(a) % clusterColors.length] || tone.blue
      : crawl
      ? "#55799e"
      : "#268a80";
    if (v.bands && !lit) {
      const k = group(a === v.hub ? b : a);
      ctx.strokeStyle = ctx.fillStyle = clusterColors[k % clusterColors.length];
      ctx.setLineDash([]);
      ctx.globalAlpha = hot
        ? 0.065
        : v.single
        ? a === v.hub || b === v.hub
          ? 0.58
          : 0.24
        : a === v.hub || b === v.hub
        ? 0.42
        : 0.64;
    }
    ctx.lineWidth = lit ? 2.4 : Math.min(2.3, 1.1 + 0.36 * Math.sqrt(e.weight || 0));
    ctx.beginPath();
    ctx.moveTo(a.sx, a.sy);
    ctx.lineTo(b.sx, b.sy);
    ctx.stroke();
    {
      ctx.setLineDash([]);
      ctx.globalAlpha =
        (lit ? 1 : hot ? 0.1 : repeated ? 1 : v.single && a !== v.hub && b !== v.hub ? 0.46 : 0.85) * open;
      const angle = Math.atan2(b.sy - a.sy, b.sx - a.sx);
      ctx.save();
      ctx.translate(b.sx, b.sy);
      ctx.rotate(angle);
      ctx.translate(-b.r - 3, 0);
      ctx.beginPath();
      ctx.moveTo(0, 0);
      ctx.lineTo(-8, -4);
      ctx.lineTo(-8, 4);
      ctx.fill();
      ctx.restore();
    }
  }
  const boxes = [...visible].map((p) => [p.sx - p.r - 2, p.sy - p.r - 2, p.sx + p.r + 2, p.sy + p.r + 2]);
  boxes.push([w - 115, h - 44, w, h]);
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
    const hub = p === v.hub;
    ctx.save();
    ctx.setLineDash([]);
    ctx.lineWidth = hub ? (small ? 4 : 6) : 3.5;
    ctx.globalAlpha = hot && !near.has(p) ? 0.28 : 1;
    const arc = (start, end, color) => {
      ctx.strokeStyle = color;
      ctx.beginPath();
      ctx.arc(p.sx, p.sy, p.r - (hub ? 5 : 2), start, end);
      ctx.stroke();
    };
    let angle = -Math.PI / 2 + 2 * Math.PI * (v.start || 0);
    arc(0, Math.PI * 2, "#d6dfe9");
    for (const m of bands) {
      const stop = angle + 2 * Math.PI * m.share;
      arc(angle + 0.01, stop - 0.01, clusterColors[m.k % clusterColors.length]);
      angle = stop;
    }
    ctx.restore();
  }
  for (const { m, color, bx, by, muted } of marks) {
    const rw = small ? 20 : 25,
      rh = small ? 10 : 11;
    const candidates = [
      [bx, by],
      [bx, by - 23],
      [bx, by + 23],
      [bx - rw, by],
      [bx + rw, by],
    ];
    // A dragged cluster or a narrow viewport can block the radial
    // position. Try the closest free spot on either side of the spoke.
    for (const offset of [34, 49, 67])
      for (const sign of [-1, 1]) {
        candidates.push([bx, by + sign * offset], [bx + sign * offset, by]);
      }
    const pos = candidates.find(
      ([x, y]) =>
        x > rw &&
        x < w - rw &&
        y > rh &&
        y < h - rh &&
        !boxes.some((b) => x - rw < b[2] && x + rw > b[0] && y - rh < b[3] && y + rh > b[1])
    );
    if (!pos) continue;
    const [x, y] = pos;
    const badge = sprite("mix" + m.k, () =>
      btn(
        layer,
        shareLabel(m.share),
        () => {
          navigate(overlapURL(v.center, v.partition[m.k][0]));
        },
        "share"
      )
    );
    badge.title = shareLabel(m.share) + " of modeled link weight · " + m.peers.length + " neighboring domains";
    badge.setAttribute(
      "aria-label",
      badge.title +
        " · " +
        v.partition[m.k]
          .slice(0, 3)
          .map((d) => hosts[d])
          .join(", ")
    );
    badge.style.cssText =
      "--color:" + color + ";left:" + x + "px;top:" + y + "px;width:" + rw * 2 + "px;opacity:" + (muted ? 0.35 : 1);
    boxes.push([x - rw - 2, y - rh - 2, x + rw + 2, y + rh + 2]);
  }

  // Place group counts against the hull, reserving space before labels.
  // A one-page group already has its own direct snapshot target.
  for (const { k, section, hull } of regions) {
    const text = num(section.count) + " pages ›";
    const rw = 13 + text.length * 3.3;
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
    const badge = sprite("group" + k, () =>
      btn(layer, text, () => focusGroup(v, [...v.levels, section.lead]), "share")
    );
    const lead = byID.get(section.lead);
    badge.title = (v.pages.get(family(lead))?.caption || name(lead)) + " · " + num(section.count) + " pages";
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
      color = p.satellite
        ? "#647891"
        : site
        ? clusterColors[group(p) % clusterColors.length] || "#385e98"
        : typeColor[statusOf(i)];
    const opacity = (site ? 1 : open) * (hot && !near.has(p) ? 0.28 : 1);
    if (edgesOnly) {
      // Expanded incident edges change the cost of label positions. Leave
      // the actual buttons and their hit areas where the pointer found them.
      const button = sprites.get(key);
      button.style.opacity = opacity;
      if (v.hierarchy && !hot) updateCounts(button, p);
      const shares = sprites.get("shares" + host);
      if (shares) shares.style.opacity = opacity;
      continue;
    }
    const b = sprite(key, () => {
      const b = btn(
        layer,
        "",
        (event) => {
          // A pointer click inspects a page without replacing the map during
          // a drag. Touch and keyboard activation still open it directly.
          if (p.path) {
            navigate(route(p.source) + "?" + new URLSearchParams({ relation: "links", dir: "out", host: hosts[d] }));
          } else if (!site) {
            if (!event.detail || event.pointerType === "touch") page(i);
            else {
              v.selected = p;
              b.focus({ preventScroll: true });
              paint();
              savePosition();
              // A page may have been coalesced during the overview scan.
              // Read its exact destinations and scoped parent/children now.
              if (domainView === v && !v.cluster)
                openSnapshot(i)
                  .then(() => refreshDomain(v))
                  .catch(reportReadError);
            }
          } else if (v.urls) zoomDomain(p.key);
          else if (overview) select(host);
          else if (site && scope.byHost.has(host)) zoomDomain(host);
          else page(p.source);
        },
        site ? "site" : "pageNode"
      );
      if (p.path) b.classList.add("indexed");
      else if (!site) {
        b.ondblclick = () => page(i);
        // At page scale keep the status color on the rim. The icon
        // identifies the actual capture, including in mixed URL clusters.
        icon(b, iconDomain(i));
      }
      if (site) {
        icon(b, v.urls ? iconDomain(p.lead) : host);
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
          if (e.type === "pointerleave" && e.relatedTarget?.closest?.(".site, .pageNode")) return;
          v.hot = v.held = null;
          paint();
          if (v === domainView && v.pending) refreshDomain(v);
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
    if (!site && !p.path) b.setAttribute("aria-pressed", String(p === v.selected));
    const bands = memberships(p);
    const inset = p === v.hub ? 10 : bands?.length ? 4 : 0;
    b.style.transform = "translate(" + (x - r + inset) + "px," + (y - r + inset) + "px)";
    b.classList.toggle("shared", !!inset);
    b.style.width = b.style.height = 2 * (r - inset) + "px";
    b.style.opacity = opacity;
    const label = b.lastChild;
    const topic =
      p.sameSite &&
      (p.caption || rows[p.lead][5] || rows[p.lead][7]?.split("/").filter(Boolean).at(-1)?.replaceAll("-", " "));
    const text = site
      ? topic || hosts[host]
      : p.path || p.caption || rows[i][5] || rows[i][7].split("/").filter(Boolean).at(-1) || url(i);
    const n = v.urls ? p.vertices.length : site ? domainSize(host) : list.length;
    const title = v.urls
      ? (topic ? hosts[host] + " · " : "") + text + " · " + num(n) + " pages in cluster"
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
    const directions =
      v.bands && p !== v.hub
        ? p.arcs
            .filter((e) => e.a === v.hub || e.b === v.hub)
            .map(
              (e) =>
                hosts[e.a.host] +
                " → " +
                hosts[e.b.host] +
                " · " +
                num(e.sources) +
                (e.sources === 1 ? " page" : " pages")
            )
        : [];
    const info =
      title +
      (v.single && p.fraction ? " · " + creditLabel(p.fraction) : "") +
      (directions.length ? " · " + directions.join(" · ") : "") +
      (bands?.length
        ? " · " + bands.map((m) => shareLabel(m.share) + " " + hosts[communities[view][m.k][0]]).join(" · ")
        : "");
    if (v.hierarchy) {
      b.info = info;
      updateCounts(b, p);
    } else if (b.title !== info) {
      b.title = info;
      b.setAttribute("aria-label", info);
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
    // Keep the two strongest shares together with the domain label. If
    // space is tight the ring still carries every supported membership.
    if (!badges || v.bands || !(bands?.length > 1)) continue;
    const left = clamp(Math.round(l + labelWidth / 2) - 51, 3, w - 105);
    const top = [u + 24, u - 25].find(
      (t) =>
        t >= 2 && t + 22 < h && !boxes.some(([x1, y1, x2, y2]) => left < x2 && left + 102 > x1 && t < y2 && t + 22 > y1)
    );
    if (top == null) continue;
    const shares = sprite("shares" + host, () => {
      const button = btn(
        layer,
        "",
        () => {
          navigate(overlapURL(host));
        },
        "shares"
      );
      button.setAttribute("aria-label", "Cluster overlaps for " + hosts[host]);
      button.title = hosts[host] + " · % of modeled link weight";
      for (const m of bands.slice(0, 2)) {
        const pill = el(button, "span", "", shareLabel(m.share));
        pill.style.backgroundColor = clusterColors[m.k % clusterColors.length];
      }
      return button;
    });
    shares.style.cssText = "left:" + left + "px;top:" + top + "px;opacity:" + b.style.opacity;
    boxes.push([left - 1, top - 1, left + 103, top + 23]);
    badges--;
  }
  if (!edgesOnly) v.labelBoxes = boxes.slice();
  const text =
    !hot && v.bands
      ? v.single
        ? shareLabel(v.single.share) +
          " of modeled weight · " +
          num(visible.size - Number(visible.has(v.hub))) +
          " / " +
          num(v.single.peers.length) +
          " neighbors"
        : hosts[v.center] +
          " · " +
          v.bands.length +
          " clusters · " +
          (small ? "link weight" : "% of modeled link weight")
      : hot
      ? sprites.get("page" + d + "/" + hot.key).title
      : (overview ? "" : hosts[v.cluster?.host ?? d] + " · ") +
        num(v.visible.length) +
        " / " +
        num(overview && view === "combined" && clusterIndex == null ? scope.byHost.size : v.total) +
        (v.urls ? " clusters" : overview && !v.unlinked ? " domains" : " pages") +
        (shown ? " · " + num(shown) + (v.pairs ? " / " + num(v.pairs) : "") + " connections" : "");
  // On a two-way link each count sits toward its own destination.
  // Draw after placing names, and omit a count if it would obscure a
  // label, another arrow or a node. Counts never include inferred ties.
  if (v.single || (compact && strokes.length <= 14 && (!small || strokes.length <= 6))) {
    ctx.save();
    if (edgesOnly) boxes.push(...v.labelBoxes);
    ctx.font = "600 12px system-ui";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.setLineDash([]);
    for (const e of strokes) {
      if (!e.sources || (v.single && e.a !== v.hub && e.b !== v.hub)) continue;
      const { a, b } = e,
        dist = Math.hypot(a.sx - b.sx, a.sy - b.sy);
      if (dist < 130) continue;
      const value = num(e.sources) + (e.sources === 1 ? " page" : " pages");
      const rw = Math.ceil(ctx.measureText(value).width * 0.5) + 5;
      const t = Math.min(0.74, 1 - (b.r + rw + 15) / dist);
      if (t < 0.56) continue;
      const x = Math.round(a.sx * (1 - t) + b.sx * t),
        y = Math.round(a.sy * (1 - t) + b.sy * t);
      const l = x - rw,
        r = x + rw,
        u = y - 10,
        d = y + 10;
      if (
        l < 2 ||
        r > w - 2 ||
        u < 2 ||
        d > h - 2 ||
        boxes.some((box) => l < box[2] && r > box[0] && u < box[3] && d > box[1])
      )
        continue;
      if (strokes.some((f) => f !== e && !(f.a === b && f.b === a) && overlap(f, l, u, r, d))) continue;
      ctx.globalAlpha = hot && a !== hot && b !== hot ? 0.24 : 1;
      ctx.fillStyle = "#f8fafd";
      ctx.fillRect(l, u, rw * 2, 20);
      ctx.fillStyle = "#3f5871";
      ctx.fillText(value, x, y);
      boxes.push([l - 2, u - 2, r + 2, d + 2]);
    }
    ctx.restore();
  }
  const caption = $("caption").lastElementChild;
  const item = hot || (!overview && v.selected);
  // The selected page stays inspectable when panned out of view. Hover
  // temporarily takes precedence without changing the saved selection.
  let details = text;
  if (item && !item.path && item.host == null) {
    const incoming = item.arcs.filter((e) => e.b === item).length;
    details = snapshotInfo(item.i);
    if (item.list.length > 1) details += " · " + num(item.list.length) + " captures";
    if (item.arcs.length) details += " · " + num(incoming) + " in · " + num(item.arcs.length - incoming) + " out";
  } else if (item?.host != null && !v.urls && !v.bands) {
    const links =
      item.incoming != null
        ? " · " + num(item.incoming) + " referring domains · " + num(item.outgoing) + " linked domains"
        : "";
    details = hosts[item.host] + " · " + num(domainSize(item.host)) + " snapshots" + links;
    if (item.group?.mix?.length)
      details +=
        " · " +
        item.group.mix
          .slice(0, 3)
          .map((m) => shareLabel(m.share) + " " + hosts[communities[view][m.k][0]])
          .join(" · ");
  }
  $("caption").classList.toggle("inspecting", !!item);
  caption.title = caption.textContent = details;
}
function paint() {
  if (!layout) return;
  if (focus >= 0) {
    for (const id of ["net", "points"]) {
      const node = $(id);
      node.style.transformOrigin = "0 0";
      node.style.transform = "translate(" + dx + "px," + dy + "px) scale(" + zo + ")";
    }
    return;
  }
  if (!layout.graph && !domainView) return;
  if (view === "combined" || layout.graph?.bands) {
    const g = domainView && layout.groups.get(domainView.d);
    const hint = $("caption").querySelector(".zoomHint");
    if (hint) hint.hidden = !!domainView;
    const old = $("caption").querySelector(".openOverlap");
    if (old && old.host !== g?.d) old.remove();
    if (g?.mix?.length > 1 && old?.host !== g.d) {
      const b = btn(
        $("caption"),
        hosts[g.d] + " · " + num(g.mix.length) + " clusters ↗",
        () => {
          const dest = overlapURL(g.d);
          if (graphRoute() === dest) {
            fitMap();
            return;
          }
          navigate(dest);
        },
        "openOverlap"
      );
      b.host = g.d;
      $("caption").prepend(b);
    }
  }
  $("back").disabled = layout.back && zo === 1;
  $("plot").classList.toggle("closeup", !!domainView);
  $("morePages").hidden = !domainView || domainView.cluster || !domainCursors.get(domainView.d);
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
  if (!layout || reading || anim || openingDomain) return;
  const hash = graphRoute(),
    opts = options(hash),
    v = domainView;
  const { w, h } = layout;
  for (const key of ["zoom", "domain", "selected", "map", "x", "y", "urlcluster", "center"]) opts.delete(key);
  if (v?.cluster) opts.set("urlcluster", rows[v.cluster.lead][0]);
  else if (v) opts.set("zoom", hosts[v.d]);
  if (v) for (const id of v.levels) opts.append("urlcluster", id);
  if (v?.selected) opts.set("selected", rows[v.selected.i][0]);
  if (zo !== (v?.base ?? 1)) opts.set("map", +zo.toFixed(4));
  // Anchor a close-up to a real domain when possible. A new partition
  // can move it far from its old coordinates while references stream in.
  let anchor;
  if (!v && zo > 1 && layout.graph?.nodes && !layout.graph.urls) {
    const nearest = layout.graph.visible.reduce(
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
  breadcrumbs();
  $("back").disabled = graphRoute() === route() && !parent.history.state?.networkgraph;
}
function restorePosition(scene) {
  if (layout !== scene) return;
  const opts = options();
  const host = opts.get("zoom") || opts.get("domain");
  let d = hostIndex.get(host);
  if (scene.graph?.urls && opts.has("urlcluster")) {
    const i = byID.get(opts.get("urlcluster"));
    d = [...scene.graph.nodes.values()].find((p) => p.vertices.some((k) => scene.graph.members[k].includes(i)))?.key;
  }
  if (focus < 0 && d != null && (scene.graph?.urls || (view !== "urls" && scope.byHost.has(d)))) {
    zoomDomain(d, opts);
    return;
  }
  if (opts.has("map") || opts.has("x") || opts.has("y")) {
    zo = clamp(Number(opts.get("map")) || 1, focus >= 0 ? 0.65 : 1, focus >= 0 ? 3 : 40);
    const center = hostIndex.get(opts.get("center"));
    const anchor = mapPoint(center);
    if (anchor) scene.graph.focused = scene.graph.nodes.get(center);
    dx = scene.w * (0.5 + clamp(Number(opts.get("x")) || 0, -zo / 2, zo / 2)) - (anchor?.x ?? scene.w / 2) * zo;
    dy = scene.h * (0.5 + clamp(Number(opts.get("y")) || 0, -zo / 2, zo / 2)) - (anchor?.y ?? scene.h / 2) * zo;
    paint();
  }
}
function leaveDomain() {
  if (!domainView) return;
  const { x, y, back } = domainView;
  domainView = null;
  requestNumber++;
  if (back.z > 1.18) fly(back.z, back.x, back.y);
  else fly(3.6, layout.w / 2 - x * 3.6, layout.h / 2 - y * 3.6);
}
function fitMap() {
  requestNumber++;
  openingDomain = false;
  domainView = null;
  if (layout?.graph && !layout.graph.bands) delete layout.graph.center;
  if (layout?.graph) delete layout.graph.focused;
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
      savePosition(!!landing);
      if (!landing && !anchor && z === 1 && (view === "combined" || view === "links")) refreshGraph(true);
      if (landing && !landing.cluster) expandDomain(landing.d, requestNumber).catch(reportReadError);
    }
  }
  anim = requestAnimationFrame(frame);
}
function reportReadError(error) {
  $("caption").lastElementChild.textContent = error.message;
}
function selectPage(v, i) {
  if (i != null) v.selected = v.pages.get(family(i));
}
async function focusGroup(v, levels) {
  if (domainView !== v) return;
  const ticket = ++requestNumber;
  stopMotion();
  try {
    const next = await snapshotView(v.d, v.x, v.y, v.base, null, levels);
    if (domainView !== v || ticket !== requestNumber) return;
    domainView = next;
    zo = v.base;
    dx = layout.w / 2 - v.x * zo;
    dy = layout.h / 2 - v.y * zo;
    $("detail").replaceChildren();
    sprites.clear();
    paint();
    savePosition(true);
    if (!v.cluster) expandDomain(v.d, ticket).catch(reportReadError);
  } catch (error) {
    reportReadError(error);
  }
}
async function refreshDomain(v) {
  if (v !== domainView || dragging || v.cluster) return;
  // A late reference batch must not replace the hovered button. Apply
  // pending changes when the pointer leaves the current set of labels.
  if (v.updating || v.hot) {
    v.pending = true;
    return;
  }
  v.pending = false;
  v.updating = true;
  try {
    if (scope.dirty) scope = scopeOf();
    const next = await snapshotView(v.d, v.x, v.y, v.base, v, v.requested);
    if (next === v || domainView !== v || dragging) return;
    if (v.hot) {
      v.pending = true;
      return;
    }
    selectPage(next, v.selected?.i);
    domainView = { ...next, back: v.back, px: v.px, py: v.py };
    // Button handlers close over the old graph and its hit-test tree.
    $("detail").replaceChildren();
    sprites.clear();
    paint();
    breadcrumbs();
  } catch (error) {
    reportReadError(error);
  } finally {
    v.updating = false;
    if (v.pending && !v.hot && domainView?.d === v.d) {
      v.pending = false;
      refreshDomain(domainView);
    }
  }
}
async function zoomDomain(d, restore = null) {
  if (view !== "urls" && !scope.byHost.has(d)) return select(d);
  const scene = layout,
    ticket = ++requestNumber;
  const current = () => layout === scene && ticket === requestNumber;
  openingDomain = true;
  try {
    await scene.ready;
    if (!current()) return;
    // The domain can be absent from the current partition while the
    // collection is still streaming. Its own catalog is already queryable.
    const p = mapPoint(d) || { x: scene.w / 2, y: scene.h / 2 };
    if (view !== "urls" && !catalogDone) await domainPage(d);
    if (!current()) return;
    const selected = restore?.get("selected");
    if (selected && /^[0-9a-f]{32}$/i.test(selected)) await loadRoot(selected);
    if (!current()) return;
    const base = 10;
    const levels = restore?.getAll("urlcluster").slice(view === "urls" ? 1 : 0) || [];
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
      $("caption").lastElementChild.textContent = "No snapshots in this selection";
      return;
    }
    if (domainView) next.back = domainView.back;
    if (restore) {
      stopMotion();
      domainView = next;
      $("empty").hidden = true;
      selectPage(next, byID.get(selected));
      zo = clamp(Number(restore.get("map")) || base, base * 0.62, base * 3.8);
      dx = scene.w / 2 - p.x * zo;
      dy = scene.h / 2 - p.y * zo;
      next.px = scene.w * (Number(restore.get("x")) || 0);
      next.py = scene.h * (Number(restore.get("y")) || 0);
      paint();
      breadcrumbs();
    } else {
      if (domainView) {
        sprites.clear();
        $("detail").replaceChildren();
      }
      fly(base, scene.w / 2 - p.x * base, scene.h / 2 - p.y * base, next);
    }
    if (restore && !next.cluster) expandDomain(d, ticket, byID.get(selected)).catch(reportReadError);
  } catch (error) {
    if (current()) reportReadError(error);
  } finally {
    if (ticket === requestNumber) openingDomain = false;
  }
}
function zoomAt(mult, x = layout?.w / 2, y = layout?.h / 2) {
  if (!layout) return;
  if (focus < 0 && aim?.landing && mult > 1) return;
  if (focus >= 0 && mult < 1 && zo <= 1 && parent.history.state?.networkgraph) {
    goBack();
    return;
  }
  const prior = aim || { z: zo, x: dx, y: dy };
  const z = clamp(prior.z * mult, focus >= 0 ? 0.65 : 1, focus >= 0 ? 3 : domainView ? domainView.base * 3.8 : 40);
  if (focus < 0) {
    if (z <= 1) {
      fitMap();
      return;
    }
    if (domainView) {
      if (z < domainView.base * 0.62) {
        if (domainView.levels.length) focusGroup(domainView, domainView.levels.slice(0, -1));
        else leaveDomain();
        return;
      }
      if (z >= domainView.base * 1.58 && mult > 1) {
        const near = domainView.visible
          .slice()
          .sort((a, b) => Math.hypot(x - a.sx, y - a.sy) - Math.hypot(x - b.sx, y - b.sy))[0];
        if (near && Math.hypot(x - near.sx, y - near.sy) < near.r + 8) {
          stopMotion();
          const section = domainView.groups?.get(near.community);
          if (section?.count > 1) focusGroup(domainView, [...domainView.levels, rows[near.i][0]]);
          else page(near.i);
          return;
        }
      }
    } else if (z >= 6) {
      if (prior.landing) return;
      const dots = layout.graph?.visible || [];
      const near = dots.slice().sort((a, b) => Math.hypot(x - a.sx, y - a.sy) - Math.hypot(x - b.sx, y - b.sy))[0];
      if (near && mult > 1 && Math.hypot(x - near.sx, y - near.sy) < near.r + 12) {
        if (layout.graph.unlinked) page(near.i);
        else if (layout.graph.urls) zoomDomain(near.key);
        else if (scope.byHost.has(near.host)) zoomDomain(near.host);
        else select(near.host);
        return;
      }
    }
  }
  const scale = z / prior.z;
  let tx = x - (x - prior.x) * scale,
    ty = y - (y - prior.y) * scale;
  if (focus < 0 && z < prior.z && z < 1.35) {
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
  more.id = "morePages";
  more.hidden = true;
  $("plus").onclick = () => zoomAt(1.52);
  $("minus").onclick = () => zoomAt(1 / 1.52);
  $("fit").onclick = fitMap;
  plot.onwheel = (e) => {
    e.preventDefault();
    const rect = plot.getBoundingClientRect();
    const delta = e.deltaY * (e.deltaMode ? 18 : 1);
    if (e.shiftKey || Math.abs(e.deltaX) > Math.abs(delta)) {
      pan(-e.deltaX, -delta);
      return;
    }
    zoomAt(Math.exp(-clamp(delta * (e.ctrlKey ? 0.012 : 0.0024), -0.55, 0.55)), e.clientX - rect.x, e.clientY - rect.y);
  };
  const pan = (x, y) => {
    stopMotion();
    if (!layout) return;
    if (layout.graph) layout.graph.hot = null;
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
    if (e.button || e.target.closest("#zoom,.share,.shares")) return;
    if (!pointers.size) skipClick = dragging = false;
    const b = e.target.closest(".site,.pageNode,.pt");
    grab = !pointers.size && b?.graphNode ? { p: b.graphNode, v: domainView || layout.graph } : null;
    if (grab) {
      // A fast click can arrive before the flight ends. Complete that
      // navigation before handling the page selection or drag.
      if (aim?.landing && domainView === aim.landing) {
        ({ z: zo, x: dx, y: dy } = aim);
        stopMotion();
        savePosition(true);
        if (!domainView.cluster) expandDomain(domainView.d, requestNumber).catch(reportReadError);
      }
      stopMotion();
      e.preventDefault();
      // Move the entire community, including hidden members. Zooming in
      // later must still reveal its pages in the same relative positions.
      if (grab.v?.grouped && e.shiftKey) {
        grab.members = grab.v.tree
          .data()
          .filter((q) => (grab.v.fine ? q.sub === grab.p.sub : q.community === grab.p.community));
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
        const positions = pins();
        for (const q of grab.members || [p]) {
          movePoint(v, q, q.x + (x - old.x) / v.scaleX, q.y + (y - old.y) / v.scaleY);
          positions.set(q.key, [q.x, q.y]);
        }
        paint();
      } else {
        const point = layout.nodes.get(p.key);
        if (!point) return;
        const nx = point.x + (x - old.x) / zo,
          ny = point.y + (y - old.y) / zo;
        pins().set(p.key, [nx / layout.w, ny / layout.h]);
        // Only move the incident paths. Re-running the ranked layout on
        // every pointer move would discard focus and stall large pages.
        point.x = nx;
        point.y = ny;
        point.b.style.left = nx + "px";
        point.b.style.top = ny + "px";
        for (const edge of layout.edges) if (edge.k === p.key || edge.l === p.key) positionEdge(edge);
        $("resetNodes").hidden = false;
      }
    } else pan(x - old.x, y - old.y);
  };
  const release = (e) => {
    pointers.delete(e.pointerId);
    if (dragging && grab?.v) {
      grab.v.hot = null;
      paint();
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
    if (dialog.open || e.target.closest("input,select,textarea") || e.ctrlKey || e.metaKey) return;
    if (["+", "=", "-", "0"].includes(e.key)) {
      e.preventDefault();
      e.key === "0" ? fitMap() : zoomAt(e.key === "-" ? 1 / 1.52 : 1.52);
    }
  });
}
