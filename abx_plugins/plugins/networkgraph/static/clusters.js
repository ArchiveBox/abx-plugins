"use strict";
// Layout runs outside the UI thread. Only numeric features reach the worker.
const workerURL = new URL("assets/layout.mjs", document.baseURI);
const physics = import(new URL("vendor/layout.min.mjs", workerURL));
const geometry = new Map();
// The worker runs each solve synchronously in message order. Reuse its
// loaded modules across partition, layout and subsequent zoom levels.
let worker;
function startWorker() {
  const pending = [];
  const thread = new Worker(workerURL, { type: "module" });
  thread.onmessage = ({ data }) => {
    const { resolve, reject } = pending.shift();
    if (data.error) reject(Error(data.error + " " + data.trace));
    else resolve(data.points);
  };
  thread.onerror = (e) => {
    // A terminated worker can accept messages without ever replying.
    // Keep its queue isolated and start fresh on the next user action.
    thread.terminate();
    worker = null;
    for (const job of pending.splice(0)) job.reject(Error(e.message));
  };
  return (input, resolve, reject) => {
    thread.postMessage(input);
    pending.push({ resolve, reject });
  };
}
function solve(input) {
  // Memoize small layouts across resize events. Avoid a second serialized
  // copy of large selections on the main thread.
  const key =
    (input.nodes?.length ?? input.count ?? 0) < 10000 && input.edges?.length < 30000 ? JSON.stringify(input) : null;
  if (geometry.has(key)) return geometry.get(key);
  const result = new Promise((resolve, reject) => {
    worker ??= startWorker();
    worker(input, resolve, reject);
  });
  if (key) {
    if (geometry.size >= 8) geometry.delete(geometry.keys().next().value);
    geometry.set(key, result);
    result.catch(() => {
      if (geometry.get(key) === result) geometry.delete(key);
    });
  }
  return result;
}
// A single crawl parent gives Leiden no way to distinguish its leaves.
// Add sparse term vertices only to the solver. Never materialize the
// quadratic set of page pairs or turn shared words into observed links.
function pageTerms(nodes, d) {
  const terms = new Map();
  const pages = nodes.filter((p) => p.host == null);
  const siblings = new Map();
  for (const p of pages) {
    const site = hosts[p.entry?.d ?? d].split(/[.-]/);
    // A syndicated site name after a title separator is usually the
    // same across unrelated sections. Favor the path and page title.
    const path = p.path ? p.entry?.u?.[2] || p.path : rows[p.i][7];
    const text = p.path ? path : path + " " + (rows[p.i][5] || "").split("|", 1)[0];
    // A translated landing page may share no words with its siblings.
    // Group distinct paths under the same parent, never query variants.
    if (d != null && !p.path) {
      const parts = path.split("/").filter(Boolean);
      const last = parts.pop();
      const parent = parts.length ? "/" + parts.join("/") + "/…" : "Top level";
      if (!siblings.has(parent)) siblings.set(parent, new Map());
      if (last) siblings.get(parent).set(last, p);
    }
    const words = text.toLowerCase().match(/[\p{L}][\p{L}\d]{2,24}/gu) || [];
    for (const word of new Set(words.slice(0, 24))) if (!site.includes(word)) push(terms, word, p);
  }
  for (const [parent, children] of siblings) if (children.size >= 3) terms.set(parent, [...children.values()]);
  for (const [word, members] of terms)
    if (members.length < 3 || members.length > pages.length * 0.42) terms.delete(word);
  return terms;
}
async function layoutGraph(nodes, edges, viewport) {
  const index = new Map(nodes.map((p, i) => [p, i]));
  const terms = new Map();
  // A suffix can also be an organization name. Require it to occur outside the suffix somewhere.
  const domains = viewport && nodes[0]?.group ? nodes.filter((p) => !p.satellite && p.host != null) : [];
  for (const p of domains)
    for (const word of hosts[p.host].split(/[.-]/).slice(0, -1))
      if (/^[a-z]{4,}$/.test(word)) push(terms, word, p.community);
  for (const p of domains) terms.get(hosts[p.host].split(".").at(-1))?.push(p.community);
  const points = await solve({
    viewport,
    terms: [...terms.values()].filter((ids) => ids.length > 1),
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

function connectDomains(nodes, edges) {
  for (const p of nodes.values()) {
    p.arcs.length = 0;
    p.inlinks = p.outlinks = 0;
  }
  const links = [];
  for (const e of edges) {
    const a = nodes.get(e.a),
      b = nodes.get(e.b);
    if (!a || !b) continue;
    const link = { a, b, weight: e.strength, crawl: !scope.links.has(pairKey(e.a, e.b)), sources: e.sources };
    // Count each source page once per destination domain, including arrows hidden at this zoom.
    a.outlinks += link.sources;
    b.inlinks += link.sources;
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

// Collapse is a projection of the existing partition. Keep both directions
// and every contributing domain pair. Adding source counts would double
// count a page linking to several domains in the same cluster.
function clusterLinks(v) {
  const outgoing = new Map();
  for (const p of v.nodes.values()) {
    const a = v.collapsed.get(p.community) || p;
    if (!outgoing.has(a)) outgoing.set(a, new Map());
    const targets = outgoing.get(a);
    for (const edge of p.arcs) {
      if (edge.a !== p) continue;
      const b = v.collapsed.get(edge.b.community) || edge.b;
      if (a === b) continue;
      if (!targets.has(b)) targets.set(b, { a, b, pairs: [], weight: 0, crawl: true });
      const link = targets.get(b);
      link.weight += edge.weight;
      link.crawl &&= edge.crawl;
      link.pairs.push(edge);
    }
  }
  return new Map([...outgoing].map(([p, targets]) => [p, [...targets.values()]]));
}

function collapseClusters(v, k) {
  // A hidden member must never keep the hover or capture the next zoom.
  v.hot = null;
  const expand = k == null ? v.collapsed.size : v.collapsed.has(k);
  for (const [group, members] of v.clusters) {
    if (k != null && k !== group) continue;
    if (expand) v.collapsed.delete(group);
    else v.collapsed.set(group, members.find(p => p.core));
  }
  if (v.focused && v.collapsed.has(v.focused.community)) v.focused = v.collapsed.get(v.focused.community);
  v.summary = null;
  paint();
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
          : !edges.length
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
          size: (!edges.length ? 1 : 0.75) + score * 0.26,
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
    communities = partition;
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
  caption(!edges.length ? num(nodes.size) + " domains" : num(links.length) + " domain pairs");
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
  if (partition && clusterIndex == null) {
    const v = scene.graph;
    v.clusters = new Map();
    v.collapsed = new Map();
    for (const p of nodes.values()) push(v.clusters, p.community, p);
    // Both the toolbar and individual hulls need a visible representative
    // and at least one other domain to hide. Check once per layout.
    for (const [group, members] of v.clusters) {
      if (members.length < 2 || !members.some(p => p.core)) v.clusters.delete(group);
      else members.sort((a, b) => b.priority - a.priority);
    }
  }
  prepareZoom();
}
