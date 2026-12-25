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

// Layout runs outside the UI thread. Only numeric features reach the worker.
const workerURL = new URL("assets/layout.mjs", document.baseURI);
const geometry = new Map();
function solve(input) {
  // Memoize small layouts across resize events. Avoid a second serialized
  // copy of large selections on the main thread.
  const key =
    (input.nodes?.length ?? input.count ?? 0) < 10000 && input.edges?.length < 30000 ? JSON.stringify(input) : null;
  if (geometry.has(key)) return geometry.get(key);
  const result = new Promise((resolve, reject) => {
    const worker = new Worker(workerURL, { type: "module" });
    worker.onmessage = ({ data }) => {
      worker.terminate();
      if (data.error) reject(Error(data.error + " " + data.trace));
      else resolve(data.points);
    };
    worker.onerror = (e) => {
      worker.terminate();
      reject(Error(e.message));
    };
    worker.postMessage(input);
  });
  if (key) {
    if (geometry.size >= 8) geometry.delete(geometry.keys().next().value);
    geometry.set(key, result);
  }
  return result;
}
async function layoutGraph(nodes, edges, viewport) {
  const index = new Map(nodes.map((p, i) => [p, i]));
  const points = await solve({
    viewport,
    nodes: nodes.map((p) => [p.size, p.community ?? 0, p.priority, p.sub, p.rank, p.satellite]),
    edges: edges.map((e) => [index.get(e.a), index.get(e.b), e.weight]),
  });
  let x0 = Infinity,
    y0 = Infinity,
    x1 = -Infinity,
    y1 = -Infinity;
  for (const [x, y] of points) {
    if (!Number.isFinite(x + y)) throw Error("Invalid layout coordinate");
    x0 = Math.min(x0, x);
    y0 = Math.min(y0, y);
    x1 = Math.max(x1, x);
    y1 = Math.max(y1, y);
  }
  // Fit the whole result with a single affine transform. Zooming never
  // changes the graph or chooses a new set of physical anchor points.
  const width = x1 - x0 || 1,
    height = y1 - y0 || 1;
  nodes.forEach((p, i) => {
    if (viewport) {
      const [x, y, core] = points[i];
      const breadth = Math.min(1, Math.sqrt(nodes.length / 11));
      p.x = x * (1 - 52 / viewport[0]) * breadth;
      p.y = y * (1 - 20 / viewport[1]) * breadth;
      p.core = !!core;
      return;
    }
    p.x = (points[i][0] - (x0 + x1) / 2) / width;
    p.y = (points[i][1] - (y0 + y1) / 2) / height;
  });
  return d3
    .quadtree()
    .x((p) => p.x)
    .y((p) => p.y)
    .addAll(nodes);
}

// The worker never sees host names. Translate its numeric communities
// after sorting, then reuse the same scores in the map and the picker.
function overlapURL(d, group) {
  return (
    route(-1, "overlaps") +
    "?site=" +
    encodeURIComponent(hosts[d]) +
    (group == null ? "" : "&group=" + encodeURIComponent(hosts[group]))
  );
}
function contributors() {
  const scene = layout,
    v = scene.graph;
  const items = [...v.nodes.values()].slice(1);
  browse(
    num(items.length) + " contributing domains",
    "Find a domain",
    items,
    (p, g) =>
      result(
        p,
        hosts[g.host],
        num(g.group.n) + " snapshots",
        creditLabel(g.fraction),
        () => {
          dialog.close();
          const pos = mapPoint(g.key);
          if (scene !== layout || !pos) return;
          v.focused = g;
          const z = g.core ? 1.9 : Math.min(35, Math.max(3, Math.sqrt(v.total / v.limit)));
          fly(z, scene.w / 2 - pos.x * z, scene.h / 2 - pos.y * z);
        },
        g.host
      ),
    (g) => hosts[g.host]
  );
}
function creditLabel(share) {
  return (share < 0.001 ? "<0.1%" : shareLabel(share)) + " of group weight";
}
function chooseOverlap() {
  const items = [...layout.groups.values()].filter((g) => g.mix?.length > 1).sort((a, b) => b.weight - a.weight);
  browse(
    num(items.length) + " domains in multiple clusters",
    "Find a domain",
    items,
    (p, g) =>
      result(
        p,
        hosts[g.d],
        num(g.n) + " snapshots",
        num(g.mix.length) + " clusters",
        () => {
          dialog.close();
          navigate(overlapURL(g.d));
        },
        g.d
      ),
    (g) => hosts[g.d]
  );
}
function shareLabel(x) {
  return (100 * x).toFixed(1) + "%";
}
async function overlapMap(groups, edges, partition) {
  const scene = layout,
    { w, h, small } = scene;
  const options = new URLSearchParams(scene.hash.split("?")[1]);
  const selected = groups.get(hosts.indexOf(options.get("site")));
  const candidates = [...groups.values()].filter((g) => g.mix.length > 1).sort((a, b) => b.weight - a.weight);
  metrics([[candidates.length, "overlapping domains"]]);
  caption([], "", null);
  if (!candidates.length) {
    blank("No overlapping clusters in this selection");
    return;
  }
  if (options.has("site") && !(selected?.mix.length > 1)) {
    blank("No overlapping clusters for this domain");
    return;
  }
  const center = selected || candidates[0];
  const picker = el(
    $("metrics"),
    "button",
    "mixPicker",
    hosts[center.d] + " · " + num(center.mix.length) + " clusters ▾"
  );
  picker.onclick = chooseOverlap;
  btn($("commands"), "Find overlaps", chooseOverlap, "narrowOnly");
  const active = hosts.indexOf(options.get("group"));
  const single = center.mix.find((q) => partition[q.k].includes(active));
  const bands = single ? [single] : center.mix;
  // On narrow displays the shortest radius must fit the hub, a
  // tappable percentage and a peer before any additional neighbors.
  const room = Math.min(w, h);
  const cap = bands.length <= 2 ? 6 : room < 470 ? 1 : room < 620 ? 2 : 6;
  const pick = single
    ? Infinity
    : Math.max(1, Math.min(cap, Math.floor((w * h) / (bands.length * (small ? 16700 : 24600)))));
  const nodes = new Map(),
    counts = [];
  function add(g, band, priority) {
    const p = {
      key: g.d,
      host: g.d,
      group: g,
      community: band,
      core: true,
      list: [],
      arcs: [],
      priority,
      size: band < 0 ? 8 : 1 + Math.log1p(priority) * 0.68,
    };
    nodes.set(g.d, p);
  }
  add(center, -1, Infinity);
  // Only real neighbors with a positive fitted edge contribution appear
  // around the shared site. Each peer has one home and one position.
  for (const [band, m] of bands.entries()) {
    const total = m.peers.reduce((s, [, c]) => s + c, 0);
    // Show each site once in the overview, in its Leiden group. On
    // focus include every partial contribution, even across groups.
    const peers = m.peers
      .filter(([d]) => single || groups.get(d).parent === m.k)
      .map(([d, credit]) => {
        const g = groups.get(d);
        return {
          g,
          credit,
          score: single ? credit : Math.sqrt(credit) * (1 + Math.sqrt(g.power)) * (g.satellite ? 0.4 : 1),
        };
      })
      .sort((a, b) => b.score - a.score);
    const take = Math.min(pick, peers.length);
    counts.push(take);
    for (const { g, score, credit } of peers.slice(0, take)) {
      add(g, band, score);
      nodes.get(g.d).fraction = credit / total;
    }
  }
  const links = [];
  for (const e of edges) {
    const a = nodes.get(e.a),
      b = nodes.get(e.b);
    if (!a || !b) continue;
    const link = { a, b, weight: e.strength, sources: e.sources };
    links.push(link);
    a.arcs.push(link);
    b.arcs.push(link);
  }
  const list = [...nodes.values()],
    index = new Map(list.map((p, i) => [p, i]));
  const input = links.map((e) => [index.get(e.a), index.get(e.b), e.weight]);
  // Use the same circular order for communities and for individual
  // neighbors. Keep all direct paths to the hub unobstructed on focus.
  const limit = single
    ? Math.min(list.length - 1, Math.max(5, Math.min(20, Math.round((w + h) / (small ? 174 : 148)))))
    : list.length - 1;
  const coords = await solve({
    size: [w, h],
    counts: single ? Array(limit).fill(1) : counts,
    links: single ? input.filter(([a, b]) => a <= limit && b <= limit) : input,
  });
  // A golden-angle spiral fills the space inside the perimeter without
  // re-running physics on each zoom. Dot positions stay fixed as their
  // icons and recorded connections appear at higher magnification.
  for (let j = 0, n = list.length - 1 - limit; j < n; j++) {
    const a = j * Math.PI * (3 - Math.sqrt(5)),
      r = Math.sqrt(0.08 + (0.92 * (j + 0.5)) / n);
    coords.push([(0.29 * w * r * Math.cos(a)) / (w - 82), (0.28 * h * r * Math.sin(a)) / (h - 86)]);
  }
  const bandIndex = single ? center.mix.indexOf(single) : 0;
  const start = center.mix.slice(0, bandIndex).reduce((s, m) => s + m.share, 0);
  list.forEach((p, i) => {
    [p.x, p.y] = coords[i];
    p.core = i <= limit;
    p.angle = Math.atan2(p.y, p.x);
  });
  if (scene !== layout) return;
  for (const p of list) {
    const incoming = new Set(),
      outgoing = new Set();
    for (const { a, b } of p.arcs)
      if (a === p) outgoing.add(b);
      else incoming.add(a);
    p.incoming = incoming.size;
    p.outgoing = outgoing.size;
    p.reciprocal = [...outgoing].filter((q) => incoming.has(q)).length;
  }
  const tree = d3
    .quadtree()
    .x((p) => p.x)
    .y((p) => p.y)
    .addAll(list);
  scene.graph = {
    nodes,
    tree,
    total: nodes.size,
    overview: true,
    grouped: true,
    bands,
    single,
    limit,
    start,
    center: center.d,
    hub: list[0],
    pairs: links.length,
    partition,
  };
  prepareZoom();
}

function connectDomains(nodes, edges) {
  for (const p of nodes.values()) p.arcs.length = 0;
  const links = [];
  for (const e of edges) {
    const a = nodes.get(e.a),
      b = nodes.get(e.b);
    if (!a || !b) continue;
    const link = { a, b, weight: e.strength, crawl: view === "crawl", sources: e.sources };
    a.arcs.push(link);
    b.arcs.push(link);
    links.push(link);
  }
  // Count unique referring domains independently of capture volume.
  // Restrict counts to the links actually in the selected view.
  for (const p of nodes.values())
    if (p.sub != null) {
      p.degree = p.arcs.length;
      const incoming = new Set(),
        outgoing = new Set();
      for (const { a, b } of p.arcs)
        if (a === p) outgoing.add(b);
        else incoming.add(a);
      p.incoming = incoming.size;
      p.outgoing = outgoing.size;
      p.reciprocal = [...outgoing].filter((q) => incoming.has(q)).length;
    }
  return links;
}

async function mapDomains(groups, edges, partition, refresh, records) {
  const scene = layout;
  const part = new Map();
  partition?.forEach((members, i) => members.forEach((d) => part.set(d, i)));
  const all = [...groups.values()].filter((g) => clusterIndex == null || part.get(g.d) === clusterIndex);
  const nodes = new Map(
    all.map((g) => {
      const specific = clusterIndex != null;
      const relevance = specific ? g.local : g.power;
      const score =
        relevance != null
          ? 1 + Math.log2(1 + relevance)
          : view === "domains"
          ? Math.log2(1 + g.n)
          : Math.log2(1 + g.weight) + 0.18 * Math.log2(1 + g.n);
      return [
        g.d,
        {
          key: g.d,
          host: g.d,
          degree: g.links.length,
          arcs: [],
          list: [],
          community: specific && g.sub != null ? g.sub : part.get(g.d) ?? g.parent,
          sub: g.sub,
          satellite: g.satellite,
          rank: specific ? g.local : g.rank,
          local: g.local,
          size: (view === "domains" ? 1 : 0.75) + score * 0.26,
          priority: relevance ?? score,
          group: g,
        },
      ];
    })
  );
  const links = connectDomains(nodes, edges);
  if (!nodes.size) {
    if (!refresh) blank("No domains in this view");
    return;
  }
  // A cluster selected for close inspection can have only a few sites.
  // Make each easier to read and leave the overview's density unchanged.
  if (clusterIndex != null && nodes.size < 20) for (const p of nodes.values()) p.size += 2;
  const grouped = !!links.length || all.some((g) => g.sub != null);
  const tree = await layoutGraph([...nodes.values()], links, grouped ? [scene.w, scene.h] : null);
  if (scene !== layout) return;
  if (refresh) {
    if (!canRefreshMap()) return;
    scene.groups = groups;
    communities[view] = partition;
    $("detail").replaceChildren();
    sprites.clear();
  }
  const totals = [
    [scope.total ?? scope.items.length, "snapshots"],
    [scope.domainCount ?? scope.byHost.size, "domains"],
  ];
  if (partition) totals.push([partition.length, "clusters"]);
  metrics(totals);
  if (partition) {
    const count = $("metrics").lastElementChild;
    if (clusterIndex != null)
      count.textContent =
        hosts[partition[clusterIndex][0]] + " · " + num(nodes.size) + (nodes.size === 1 ? " domain" : " domains");
    count.className = "clusterPicker";
    count.tabIndex = 0;
    count.role = "button";
    const choose = (i) => {
      dialog.close();
      const h = graphRoute().split("?")[0];
      navigate(h + "?cluster=" + encodeURIComponent(hosts[partition[i][0]]));
    };
    count.onclick = () =>
      browse(
        num(partition.length) + " clusters",
        "Search domains",
        partition.map((_, i) => i),
        (p, i) =>
          result(
            p,
            hosts[partition[i][0]],
            partition[i]
              .slice(1, 5)
              .map((d) => hosts[d])
              .join(" · "),
            num(partition[i].length) + " domains",
            () => choose(i),
            partition[i][0]
          ),
        (i) => partition[i].map((d) => hosts[d]).join(" ")
      );
    count.onkeydown = (e) => {
      if (["Enter", " "].includes(e.key)) {
        e.preventDefault();
        count.click();
      }
    };
  }
  caption([], view === "domains" ? "Domain sizes" : num(links.length) + " domain pairs");
  if (partition?.length)
    btn($("commands"), "Browse clusters", () => $("metrics").lastElementChild.click(), "narrowOnly");
  scene.graph = {
    nodes,
    tree,
    total: nodes.size,
    overview: true,
    grouped,
    pairs: links.length,
    records,
    hierarchy: all.some((g) => g.sub != null),
  };
  prepareZoom();
}

// Each vertex is a distinct URL after recorded redirects. Keep the
// mapping to every exact key and capture, including unconnected URLs.
async function urlCommunities() {
  const scene = layout,
    exact = new Set(),
    index = new Map(),
    members = [];
  for (const i of scope.items) {
    exact.add(urlGroup[i]);
    const k = family(i);
    if (!index.has(k)) {
      index.set(k, index.size);
      members.push([]);
    }
    members[index.get(k)].push(i);
  }
  const arcs = new Map();
  function add(s, t) {
    if (t < 0 || s < 0) return;
    const a = index.get(family(s)),
      b = index.get(family(t));
    if (a == null || b == null || a === b) return;
    if (!arcs.has(a)) arcs.set(a, new Set());
    arcs.get(a).add(b);
  }
  for (const i of scope.items) {
    if (scope.keep.has(rows[i][2])) add(rows[i][2], i);
    for (const u of rowsFor(i)) if (domLink(u) && !background(u) && !scope.repeated(i, u)) add(i, u[3]);
  }
  const edges = [];
  for (const [a, targets] of arcs) for (const b of targets) edges.push([a, b, 1 / targets.size]);
  const membership = await solve({ count: index.size, edges });
  if (layout !== scene) return;
  const communities = new Map(),
    power = new Float64Array(index.size);
  for (const [a, b, w] of edges) {
    power[a] += w;
    power[b] += w;
  }
  let isolated = 0;
  membership.forEach((k, i) => {
    if (k < 0) {
      isolated++;
      return;
    }
    if (!communities.has(k)) communities.set(k, { key: k, community: k, vertices: [], arcs: [], list: [] });
    communities.get(k).vertices.push(i);
  });
  const nodes = [...communities.values()];
  for (const c of nodes) {
    const lead = c.vertices.reduce((a, b) => (power[a] >= power[b] ? a : b));
    c.lead = members[lead][0];
    c.host = rows[c.lead][1];
    c.priority = Math.log2(1 + c.vertices.length);
    c.size = 1 + c.priority * 0.38;
  }
  // Distinguish groups within the same site by the most connected
  // page. A site can reuse a single title across many different URLs.
  const counts = new Map();
  for (const c of nodes) inc(counts, c.host);
  for (const c of nodes) c.sameSite = counts.get(c.host) > 1;
  distinguishPages(nodes.filter((c) => c.sameSite));
  const pairs = new Map();
  for (const [i, j, w] of edges) {
    const a = communities.get(membership[i]),
      b = communities.get(membership[j]);
    if (a === b) continue;
    const k = pairKey(a.key, b.key);
    if (!pairs.has(k)) {
      const edge = { a, b, weight: 0 };
      pairs.set(k, edge);
      a.arcs.push(edge);
      b.arcs.push(edge);
    }
    pairs.get(k).weight += w;
  }
  scene.urlStats = {
    exact: exact.size,
    merged: members.length,
    isolated,
    connected: members.length - isolated,
    clusters: nodes.length,
    edges: edges.length,
    records: scope.items.length,
  };
  metrics([
    catalogDone ? [exact.size, "URLs"] : [scope.total, "snapshots"],
    [members.length - isolated, "connected pages"],
    [nodes.length, "clusters"],
  ]);
  caption([], catalogDone ? num(isolated) + " unconnected pages" : num(edges.length) + " connections");
  if (!nodes.length && !catalogDone) {
    blank("No connected pages");
    return;
  }
  if (!nodes.length) {
    // No link evidence within the selection. Keep each page independent
    // and selectable, with no fabricated community or graph edges.
    const pages = members.map((list, key) => ({
      key,
      i: list[0],
      list,
      arcs: [],
      degree: 0,
      size: 1,
      priority: list.length,
    }));
    distinguishPages(pages);
    const tree = await layoutGraph(pages, []);
    if (scene !== layout) return;
    scene.graph = { tree, total: pages.length, overview: true, unlinked: true };
    prepareZoom();
    return;
  }
  const tree = await layoutGraph(nodes, [...pairs.values()]);
  if (layout !== scene) return;
  scene.graph = { nodes: communities, tree, total: nodes.length, overview: true, urls: true, members };
  prepareZoom();
}
