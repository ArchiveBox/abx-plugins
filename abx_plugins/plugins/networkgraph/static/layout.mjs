import {
  UndirectedGraph,
  connectedComponents,
  initialize,
  forceAtlas2,
  noverlap,
  packSiblings,
  packEnclose,
  randomLcg,
  Graph,
  leiden,
  forceSimulation,
  forceLink,
  forceCollide,
  forceManyBody,
  forceX,
  forceY,
} from "./vendor/layout.min.mjs";

// Input contains only integer indices, node sizes, community IDs and
// weighted edges. Direction is retained by the renderer.
function compute({ nodes, edges }) {
  const adjacent = nodes.map(() => new Set());
  for (const [a, b] of edges) {
    adjacent[a].add(b);
    adjacent[b].add(a);
  }
  // Degree-one vertices with the same neighbor are structurally
  // equivalent. Contract each class for the global force calculation,
  // then let D3 pack its individual members at their computed location.
  const classes = new Map(),
    mapping = [];
  for (const [i, neighbors] of adjacent.entries()) {
    // Let small fans spread around their parent. Packing a pair of
    // siblings on a line can put one directly on the other's arrow.
    const parent = neighbors.size === 1 ? neighbors.values().next().value : null;
    const k = parent != null && adjacent[parent].size > 3 ? "leaf" + parent : i;
    if (!classes.has(k)) classes.set(k, { index: classes.size, children: [] });
    const c = classes.get(k);
    c.children.push({ i, r: nodes[i][0] });
    mapping.push(c.index);
  }
  const parts = [...classes.values()];
  const coarse = parts.map(({ children }) => {
    const i = children[0].i;
    const radius = nodes[i][0] * (1 + Math.log2(children.length) * 0.55);
    return [edges.length && !adjacent[i].size ? radius * 0.13 : radius, nodes[i][1]];
  });
  const layout = solveComponents(
    coarse,
    edges.map(([a, b, w]) => [mapping[a], mapping[b], w])
  );
  const result = new Array(nodes.length);
  parts.forEach(({ children }, k) => {
    const [x, y] = layout[k];
    packSiblings(children);
    const r = packEnclose(children).r;
    const scale = coarse[k][0] / (r || 1);
    for (const p of children) result[p.i] = [x + p.x * scale, y + p.y * scale];
  });
  return result;
}
function solveComponents(nodes, edges) {
  const graph = new UndirectedGraph();
  nodes.forEach(([size, community], index) => graph.addNode(index, { size, community, index }));
  for (const [a, b, w] of edges) {
    if (a !== b) graph.updateEdge(a, b, (e) => ({ weight: (e.weight || 0) + w }));
  }
  const components = connectedComponents(graph).map((keys) => {
    if (keys.length === 1) {
      const n = graph.getNodeAttributes(keys[0]);
      return { r: n.size, members: [{ ...n, x: 0, y: 0 }] };
    }
    const g = new UndirectedGraph();
    for (const k of keys) g.addNode(k, graph.getNodeAttributes(k));
    for (const k of keys)
      graph.forEachEdge(k, (_, e, a, b) => {
        if (k === a) g.addEdge(a, b, e);
      });
    // A reproducible seed lets the worker reuse the same geometry across
    // zoom levels. No vertex is fixed during optimization.
    initialize.assign(g, { hierarchyAttributes: ["community"], rng: randomLcg(42) });
    forceAtlas2.assign(g, {
      iterations: 90,
      settings: {
        ...forceAtlas2.inferSettings(g),
        barnesHutOptimize: g.order > 180,
        barnesHutTheta: 0.75,
        edgeWeightInfluence: 0.52,
      },
    });
    // Express the collision radii in the same units as the solved layout.
    const before = packEnclose(g.nodes().map((k) => ({ ...g.getNodeAttributes(k), r: 0 })));
    const scale = (Math.sqrt(g.order) * 2) / Math.max(before.r, 1e-6);
    g.updateEachNodeAttributes((k, n) => ({ ...n, x: (n.x - before.x) * scale, y: (n.y - before.y) * scale }));
    noverlap.assign(g, { maxIterations: 65, settings: { margin: 0.18, gridSize: Math.ceil(Math.sqrt(g.order)) + 3 } });
    const members = g.nodes().map((k) => {
      const n = g.getNodeAttributes(k);
      return { ...n, r: n.size };
    });
    const bounds = packEnclose(members);
    return { r: bounds.r + 0.4, members: members.map((p) => ({ ...p, x: p.x - bounds.x, y: p.y - bounds.y })) };
  });
  // A disconnected page has no implied edge. Pack whole components
  // without inventing a parent or a common domain vertex.
  components.sort((a, b) => b.r - a.r);
  packSiblings(components);
  const result = new Array(nodes.length);
  for (const c of components) for (const p of c.members) result[p.index] = [p.x + c.x, p.y + c.y];
  return result;
}

// The directed page graph may have both orientations. Leiden's input
// is undirected, so combine both weights once and leave isolates alone.
function partition({ count, edges }) {
  const pairs = new Map(),
    seen = new Uint8Array(count);
  for (const [a, b, w] of edges) {
    const i = Math.min(a, b),
      j = Math.max(a, b);
    if (i === j) continue;
    const key = i * count + j;
    if (!pairs.has(key)) pairs.set(key, [i, j, 0]);
    pairs.get(key)[2] += w;
    seen[i] = seen[j] = 1;
  }
  return split(count, [...pairs.values()]).map((v, i) => (seen[i] ? v : -1));
}
function affinity({ count, edges, hosts }) {
  const input = Array.from({ length: count }, () => new Map()),
    output = input.map(() => new Map());
  for (const [a, b, w, n, c, l] of edges) {
    // Each source URL contributes at most one vote across all destinations.
    // A parent ID alone is weaker than an extracted link. The two may be
    // observations of the same action, so they never count as two sources.
    const support = Math.log1p(w) * (1 - (0.55 * (n - l)) / n) * (1 + (0.15 * (c + l - n)) / n);
    input[b].set(a, support);
    output[a].set(b, support);
  }
  const idf = (n) => Math.log((count + 1) / (n + 1) + 1);
  const pairs = input.map(() => new Map());
  function add(i, j, w) {
    if (j === i) return;
    const a = Math.min(i, j),
      b = Math.max(i, j),
      row = pairs[a];
    row.set(b, (row.get(b) || 0) + w);
  }
  const direct = edges.map(([a, b]) => {
    const s = output[a].get(b),
      back = output[b].get(a) || 0;
    const w = ((s + 1.5 * Math.min(s, back)) * idf(input[b].size)) / idf(1);
    return w;
  });
  const mass = new Float64Array(count);
  edges.forEach(([a, b], i) => {
    mass[a] += direct[i];
    mass[b] += direct[i];
  });
  edges.forEach(([a, b], i) => add(a, b, direct[i] / Math.sqrt((1 + mass[a]) * (1 + mass[b]))));
  const features = input.map((r, i) => [Math.log1p(r.size), Math.log1p(output[i].size), Math.log(hosts[i] || 1)]);
  // Similar incoming and outgoing neighborhoods are independent evidence.
  // A long reference list or ubiquitous target carries less information.
  for (const [rows, cols] of [
    [input, output],
    [output, input],
  ]) {
    const norm = new Float64Array(count);
    for (const [i, row] of rows.entries()) for (const [j] of row) norm[i] += idf(cols[j].size);
    for (const [i, row] of rows.entries()) {
      if (row.size < 3) continue;
      const sums = new Map(),
        hits = new Map();
      for (const [j] of row) {
        const list = cols[j];
        // Bound the projection of a single broad directory. It contributes
        // to normalization but cannot create a clique of millions of pairs.
        if (list.size > 512) continue;
        const v = idf(list.size);
        for (const [k] of list)
          if (k > i && rows[k].size >= 3) {
            sums.set(k, (sums.get(k) || 0) + v);
            hits.set(k, (hits.get(k) || 0) + 1);
          }
      }
      for (const [k, dot] of sums) {
        if (hits.get(k) < 3) continue;
        // Shrink poorly supported coincidences. Compare domains on log
        // scales, including the diversity of hosts under each domain.
        const cosine = dot / Math.sqrt((norm[i] + 16) * (norm[k] + 16));
        if (cosine < 0.035) continue;
        const a = features[i],
          b = features[k];
        const dim = rows === input ? 0 : 1,
          delta = (a[dim] - b[dim]) ** 2 + 0.25 * (a[1 - dim] - b[1 - dim]) ** 2 + 2 * (a[2] - b[2]) ** 2;
        const role = Math.exp(-delta / 6);
        add(i, k, cosine ** 1.5 * (0.4 + 3 * role) * Math.min(1, hits.get(k) / 12));
      }
    }
  }
  const best = input.map(() => []);
  for (const [a, row] of pairs.entries())
    for (const [b, w] of row) {
      best[a].push([b, w]);
      best[b].push([a, w]);
    }
  // Mutual nearest neighbors limit the influence of a ubiquitous site.
  // Keep weak observed links for connectivity. Similarity alone never
  // enters the edge list used for arrows, hover, traversal or export.
  const cut = best.map((r) => r.sort((a, b) => b[1] - a[1])[7]?.[1] || 0);
  const ties = [];
  for (const [a, row] of pairs.entries())
    for (const [b, w] of row) {
      const observed = output[a].has(b) || output[b].has(a);
      const mutual = w >= cut[a] && w >= cut[b];
      if (mutual || observed) ties.push([a, b, w * (mutual ? 1 : 0.1)]);
    }
  return { ties, direct };
}
function split(count, edges) {
  if (!edges.length) return Array.from({ length: count }, (_, i) => i);
  const graph = Graph.fromEdgeList(count, edges);
  return Array.from(leiden(graph, { seed: 42 }).partition.assignments);
}
// Sparse, degree-corrected assortative Poisson mixed membership.
// Fit on the observed domain edges, separate from projected similarity.
// Each pair's intensity is a degree background plus the sum of products
// of the endpoints' community propensities (Ball, Karrer & Newman).
function memberships(edges, weights, primary, keep) {
  const count = primary.length,
    incident = Array.from({ length: count }, () => new Map());
  const degree = new Float64Array(count);
  let volume = 0;
  for (let t = 0; t < edges.length; t++) {
    const [a, b] = edges[t],
      w = weights[t];
    if (!keep.has(a) || !keep.has(b)) continue;
    for (const [i, j] of [
      [a, b],
      [b, a],
    ]) {
      degree[i] += w;
      volume += w;
      const row = incident[i];
      row.set(j, (row.get(j) || 0) + w);
    }
  }
  if (!volume) return Array.from(primary, () => []);
  // Bound work by candidate groups per vertex, not by domains squared.
  // Require two independent neighbors for a secondary membership.
  const totals = new Float64Array(count);
  const rows = incident.map((row, i) => {
    const votes = new Map();
    for (const [j, w] of row) {
      const k = primary[j];
      if (!votes.has(k)) votes.set(k, { k, w: 0, n: 0 });
      const v = votes.get(k);
      v.w += w;
      v.n++;
    }
    const home = primary[i];
    if (!votes.has(home)) votes.set(home, { k: home, w: 0, n: 0 });
    return new Map(
      [...votes.values()]
        .filter((v) => v.n >= 2 || v.k === home)
        .sort((a, b) => Number(b.k === home) - Number(a.k === home) || b.w - a.w)
        .slice(0, 24)
        .map(({ k, w, n }) => {
          // Anchors tie the latent factors to the Leiden groups and keep
          // an uninformative hub from defining the groups by itself.
          const anchor = k === home ? 0.4 * Math.sqrt(degree[i]) : 0;
          const mass = anchor + 0.5 * w + (k === home ? 0.5 * degree[i] : 0);
          totals[k] += mass;
          return [k, { k, anchor, mass, n, expected: 0 }];
        })
    );
  });
  const observations = [];
  for (const i of keep)
    for (const [j, w] of incident[i]) {
      if (i >= j) continue;
      const common = [];
      const small = rows[i].size <= rows[j].size ? i : j,
        other = small === i ? j : i;
      for (const [k, a] of rows[small]) {
        const b = rows[other].get(k);
        if (b) common.push({ a, b, rate: 0 });
      }
      if (common.length) observations.push({ i, j, w, common, base: (0.2 * degree[i] * degree[j]) / volume });
    }
  // EM allocates each observation fractionally. The background absorbs
  // incidental connections and never becomes a displayed membership.
  for (let step = 0; step < 40; step++) {
    for (const { w, common, base } of observations) {
      let sum = base;
      for (const q of common) sum += q.rate = (q.a.mass * q.b.mass) / (totals[q.a.k] || 1);
      for (const { a, b, rate } of common) {
        const credit = (w * rate) / sum;
        a.expected += credit;
        b.expected += credit;
      }
    }
    totals.fill(0);
    let delta = 0;
    for (const i of keep)
      for (const v of rows[i].values()) {
        const next = v.expected + v.anchor;
        delta += Math.abs(next - v.mass);
        v.mass = next;
        v.expected = 0;
        totals[v.k] += next;
      }
    if (delta < 1e-5 * volume) break;
  }
  // Recompute fractional credits with the final parameters. Preserve the
  // identities of direct neighbors that support each membership so the
  // graph can show evidence instead of inventing similarity edges.
  for (const { i, j, w, common, base } of observations) {
    let sum = base;
    for (const q of common) sum += q.rate = (q.a.mass * q.b.mass) / (totals[q.a.k] || 1);
    for (const { a, b, rate } of common) {
      const credit = (w * rate) / sum;
      for (const [node, peer] of [
        [i, j],
        [j, i],
      ]) {
        const v = rows[node].get(a.k);
        v.credit = (v.credit || 0) + credit;
        if (credit > 0) {
          if (primary[peer] === v.k) v.homes = (v.homes || 0) + 1;
          (v.peers ??= []).push([peer, credit]);
        }
      }
    }
  }
  // A share is relative to the entire modeled incident mass. Never
  // rescale the retained memberships to make them add up to 100%.
  return rows.map((row, i) =>
    [...row.values()]
      .filter((v) => v.homes >= 2 && v.credit >= 0.02 * degree[i])
      .map((v) => [v.k, v.credit / degree[i], v.peers.sort((a, b) => b[1] - a[1])])
      .sort((a, b) => b[1] - a[1])
  );
}

// A small fan of high-degree sites with thousands of single-reference
// neighbors can outweigh a dense group. Fit the well-supported graph
// first, then attach each peripheral domain through actual observations.
function hierarchy(data) {
  const { count, edges } = data;
  const { ties, direct } = affinity(data);
  const degree = new Uint32Array(count),
    mass = new Float64Array(count);
  for (const [a, b] of edges) {
    degree[a]++;
    degree[b]++;
  }
  const all = Array.from(degree, (_, i) => i);
  let core = count > 256 ? all.filter((i) => degree[i] >= 12) : all;
  if (core.length < Math.sqrt(count)) core = all;
  const keep = new Set(core);
  const backbone = ties.filter(([a, b]) => keep.has(a) && keep.has(b));
  for (const [a, b, w] of backbone) {
    mass[a] += w;
    mass[b] += w;
  }
  const top = [],
    detail = [];
  const power = new Float64Array(count),
    local = new Float64Array(count);
  function divide(nodes, links, depth = 0) {
    const index = new Map(nodes.map((n, i) => [n, i]));
    const assignment = split(
      nodes.length,
      links.map(([a, b, w]) => [index.get(a), index.get(b), w])
    );
    const children = new Map();
    for (const [i, k] of assignment.entries()) {
      if (!children.has(k)) children.set(k, { nodes: [], links: [] });
      children.get(k).nodes.push(nodes[i]);
    }
    let total = 0,
      retained = 0;
    for (const e of links) {
      const [a, b, w] = e,
        c = assignment[index.get(a)];
      total += w;
      if (c !== assignment[index.get(b)]) continue;
      children.get(c).links.push(e);
      retained += w;
    }
    const sub = [...children.values()];
    return {
      nodes,
      links,
      depth,
      retained: retained / total,
      children:
        sub.length < 2 || depth >= 4
          ? []
          : sub.map((p) => (p.nodes.length >= 7 ? divide(p.nodes, p.links, depth + 1) : p)),
    };
  }
  const root = divide(core, backbone);
  function rank(c, scores) {
    // Rank the representatives by within-cluster support and the share
    // of their connections retained here. Outside links reduce specificity.
    const internal = new Map();
    for (const [a, b, w] of c.links) for (const i of [a, b]) internal.set(i, (internal.get(i) || 0) + w);
    for (const i of c.nodes) {
      const w = internal.get(i) || 0;
      scores[i] = Math.log1p(w) * (1 + Math.log1p(degree[i])) * Math.sqrt(w / (mass[i] || 1));
    }
  }
  function visit(c) {
    // Show child communities if a split preserves most internal weight,
    // or a large diffuse parent would hide its smaller, stronger groups.
    if (
      c.children?.length &&
      (c.nodes.length > 48 || c.retained > 0.85 || (c.nodes.length > 16 && !c.links.some((e) => e[2] >= 1)))
    ) {
      for (const sub of c.children) visit(sub);
      return;
    }
    rank(c, power);
    top.push(c);
    for (const sub of c.children?.length ? c.children : [c]) {
      rank(sub, local);
      detail.push(sub);
    }
  }
  for (const c of root.children?.length ? root.children : [root]) visit(c);
  // Assign lower-degree neighbors by the strongest aggregate support
  // in each wave. Only real directed evidence propagates membership.
  const primary = new Int32Array(count).fill(-1),
    fine = new Int32Array(count).fill(-1);
  const rankWeight = new Float64Array(count);
  top.forEach(({ nodes }, k) => {
    for (const i of nodes) {
      primary[i] = k;
      rankWeight[i] = Math.sqrt(power[i]) * Math.log1p(degree[i]) ** 1.5;
    }
  });
  const parents = [];
  detail.forEach(({ nodes }, k) => {
    parents.push(primary[nodes[0]]);
    for (const i of nodes) fine[i] = k;
  });
  const adj = all.map(() => []),
    satellite = new Uint8Array(count);
  edges.forEach(([a, b], i) => {
    adj[a].push([b, direct[i]]);
    adj[b].push([a, direct[i]]);
  });
  let queue = core;
  while (queue.length) {
    const next = new Map();
    for (const a of queue)
      for (const [b, w] of adj[a])
        if (primary[b] < 0) {
          if (!next.has(b)) next.set(b, new Map());
          const votes = next.get(b);
          votes.set(fine[a], (votes.get(fine[a]) || 0) + w);
        }
    queue = [];
    for (const [b, votes] of next) {
      const [c, w] = [...votes].sort((a, b) => b[1] - a[1])[0];
      satellite[b] = 1;
      primary[b] = parents[c];
      fine[b] = c;
      queue.push(b);
      power[b] = local[b] = Math.min(0.15, w * 0.2);
    }
  }
  // Detached components still belong on the map. They cannot inherit
  // a community from a different component just to fill the viewport.
  const unseen = all.filter((i) => primary[i] < 0);
  if (unseen.length) {
    const pos = new Map(unseen.map((i, j) => [i, j]));
    const links = ties.filter(([a, b]) => pos.has(a) && pos.has(b)).map(([a, b, w]) => [pos.get(a), pos.get(b), w]);
    const assignment = split(unseen.length, links);
    for (const [j, i] of unseen.entries()) {
      primary[i] = top.length + assignment[j];
      fine[i] = detail.length + assignment[j];
      power[i] = local[i] = rankWeight[i] = Math.log1p(degree[i]) * 0.1;
    }
  }
  // The inverse Simpson index gives an effective number of members
  // when support is very uneven. Keep the weak tail as neighbors at
  // deeper zoom, rather than labeling every inbound site a peer.
  if (core.length < count)
    for (const { nodes } of top) {
      let sum = 0,
        squares = 0;
      for (const i of nodes) {
        sum += power[i];
        squares += power[i] ** 2;
      }
      if (!squares) continue;
      const limit = Math.max(2, Math.floor((sum * sum) / squares + 1e-8));
      const order = nodes.slice().sort((a, b) => power[b] - power[a]);
      for (const i of order.slice(limit))
        if (power[i] < power[order[limit - 1]]) {
          satellite[i] = 1;
          rankWeight[i] = 0;
        }
    }
  const mix = memberships(edges, direct, primary, keep);
  return { primary, fine, power, local, rankWeight, direct, satellite, mix };
}

// At fit scale, expand a connected set inside each community. A ranked
// list of individual nodes loses the very edges one is trying to see.
function overview({ nodes, edges, viewport: [width, height] }) {
  // Reserve enough room for the icon and a short label. The viewport
  // collision pass can omit labels without discarding their endpoints.
  const cap = Math.min(260, Math.max(11, Math.floor((width * height) / (width < 600 ? 12500 : 9500))));
  const byGroup = new Map();
  const points = nodes.map(([size, k, score, sub, rank, side], i) => {
    if (!byGroup.has(k)) byGroup.set(k, { k, items: [], picked: [], front: new Set(), weight: 0 });
    const c = byGroup.get(k),
      p = { i, c, score, sub, rank, side, links: [], size };
    c.items.push(p);
    c.weight += score;
    return p;
  });
  const links = edges.map(([a, b, w]) => {
    const source = points[a],
      target = points[b];
    source.links.push(target);
    target.links.push(source);
    return { source, target, w };
  });
  const rank = (p, q) =>
    Number(!!p.side) - Number(!!q.side) || q.score - p.score || q.links.length - p.links.length || p.i - q.i;
  // Use evidence from a handful of representatives. Thousands of
  // weak leaves cannot buy extra screen space for a single hub.
  if (nodes[0]?.[4] != null)
    for (const c of byGroup.values()) {
      c.weight =
        0.001 +
        c.items
          .map((p) => p.rank)
          .sort((a, b) => b - a)
          .slice(0, 5)
          .reduce((s, v) => s + v, 0);
    }
  const ranked = [...byGroup.values()].sort((a, b) => b.weight - a.weight);
  const groups = ranked.slice(0, Math.max(2, Math.floor(cap / 4)));
  for (const c of groups) {
    c.items.sort(rank);
    c.available = c.items.filter((p) => !p.side).length;
  }
  const core = [];
  while (core.length < cap) {
    const c = groups
      .filter((c) => c.picked.length < c.available)
      .sort(
        (a, b) =>
          (a.picked.length < 2 ? 0 : a.picked.length / Math.sqrt(a.weight)) -
          (b.picked.length < 2 ? 0 : b.picked.length / Math.sqrt(b.weight))
      )[0];
    if (!c) break;
    const p =
      c.items[0].rank != null
        ? c.items.find((p) => !p.core)
        : c.front.size
        ? [...c.front].sort(rank)[0]
        : c.items.find((p) => !p.core);
    c.front.delete(p);
    p.core = true;
    c.picked.push(p);
    core.push(p);
    for (const q of p.links) if (!q.core && q.c === c) c.front.add(q);
  }
  // First solve the weighted community graph, then use those positions
  // as soft constraints for individual nodes. Distances are expressed
  // in label-sized units so portrait and landscape use the same solver.
  const summary = new Map();
  for (const { source: a, target: b, w } of links) {
    if (a.c === b.c || !a.c.picked.length || !b.c.picked.length) continue;
    const k = a.c.k + ":" + b.c.k;
    if (!summary.has(k)) summary.set(k, { source: a.c, target: b.c, w: 0 });
    summary.get(k).w += w;
  }
  const aspect = Math.max(0.3, Math.min(3, ((width - 85) / (height - 85)) * 0.7));
  for (const c of groups) c.r = 0.62 * Math.sqrt(c.picked.length) + 0.35;
  forceSimulation(groups)
    .stop()
    .randomSource(randomLcg(11))
    .force(
      "link",
      forceLink([...summary.values()])
        .distance((e) => e.source.r + e.target.r + 0.5)
        .strength((e) => Math.min(0.45, 0.06 * Math.sqrt(e.w)))
    )
    .force("x", forceX(0).strength(0.13 / aspect))
    .force("y", forceY(0).strength(0.13 * aspect))
    .force("collide", forceCollide((c) => c.r).iterations(5))
    .tick(180);
  const normal = core.map((p) => ({ i: p.i, group: p.c }));
  const id = new Map(normal.map((p) => [p.i, p]));
  const arcs = links
    .filter((e) => e.source.core && e.target.core)
    .map(({ source: a, target: b, w }) => ({ source: id.get(a.i), target: id.get(b.i), w, local: a.c === b.c }));
  const sim = forceSimulation(normal)
    .stop()
    .randomSource(randomLcg(3))
    .force("x", forceX((p) => p.group.x).strength(0.24))
    .force("y", forceY((p) => p.group.y).strength(0.24))
    .force("charge", forceManyBody().strength(-0.042).distanceMin(0.1))
    .force(
      "link",
      forceLink(arcs)
        .distance(1.12)
        .strength((e) => (e.local ? 0.28 : 0.014))
    )
    .force("collide", forceCollide(0.52).iterations(5));
  sim.tick(245);
  const xs = normal.map((p) => p.x),
    ys = normal.map((p) => p.y);
  // Dense regions need more label space. Blend linear projection with
  // the smoothed empirical distribution, so no single peripheral node
  // can compress the rest of the graph into a narrow central band.
  function axis(values) {
    const lo = Math.min(...values),
      hi = Math.max(...values);
    const density = (x) => values.reduce((sum, v) => sum + Math.tanh((x - v) / 1.2), 0);
    const a = density(lo),
      b = density(hi);
    if (lo === hi) return () => 0;
    const mix = Math.min(0.62, (values.length / 75) * 0.62);
    return (x) => ((1 - mix) * (x - lo)) / (hi - lo) + (mix * (density(x) - a)) / (b - a) - 0.5;
  }
  const x = axis(xs),
    y = axis(ys),
    coords = new Array(nodes.length);
  for (const p of normal) coords[p.i] = [x(p.x), y(p.y), 1];
  // Keep the children of each group near its visible representatives.
  // Pack the next level into local coordinates, using actual neighbors
  // to place separate communities that have no representative at fit.
  if (nodes[0]?.[4] != null) {
    const pending = [],
      anchors = new Map();
    for (const c of ranked)
      if (c.picked.length) {
        const mean = (axis) => c.picked.reduce((s, p) => s + coords[p.i][axis], 0) / c.picked.length;
        anchors.set(c, [mean(0), mean(1)]);
        pending.push(c);
      }
    const peers = new Map(ranked.map((c) => [c, new Map()]));
    for (const { source: a, target: b, w } of links)
      if (a.c !== b.c) {
        for (const [c, d] of [
          [a.c, b.c],
          [b.c, a.c],
        ])
          peers.get(c).set(d, (peers.get(c).get(d) || 0) + w);
      }
    // Pack by community before placing individual domains. A hidden
    // domain can never drive the overview's choice of representatives.
    // Keep small groups near their strongest visible community. Looking
    // only at the first BFS neighbor would send most groups to one hub.
    for (const c of ranked) {
      if (anchors.has(c)) continue;
      const near = [...peers.get(c)].filter(([p]) => p.picked.length).sort((a, b) => b[1] - a[1])[0];
      if (near) anchors.set(c, anchors.get(near[0]));
    }
    for (const c of pending)
      for (const [q] of peers.get(c))
        if (!anchors.has(q)) {
          anchors.set(q, anchors.get(c));
          pending.push(q);
        }
    const origin = [0, 0];
    function packCloud(groups, scale) {
      for (const [center, items] of groups) {
        const [ax, ay] = center;
        // Reserve the anchor itself so even a single satellite is reachable.
        const anchor = { r: 1.45 };
        items.sort(rank);
        const circles = items.map((p) => ({ p, r: 0.75 + 0.25 * Math.log1p(p.score) }));
        packSiblings([anchor, ...circles]);
        const radius = packEnclose([anchor, ...circles]).r;
        const sx = scale / (Math.max(3, radius) * width),
          sy = scale / (Math.max(3, radius) * height);
        for (const { p, x, y } of circles) {
          coords[p.i] = [ax + (x - anchor.x) * sx, ay + (y - anchor.y) * sy, 0];
        }
      }
    }
    // Split the projection into three scales. The centers always refer
    // to actual representatives so the camera can follow a group inward.
    const locations = new Map();
    for (const c of ranked) {
      const leaders = new Map();
      for (const p of c.items.sort(rank)) if (!p.side && !leaders.has(p.sub)) leaders.set(p.sub, p);
      for (const p of leaders.values()) {
        if (p.core) continue;
        const anchor = anchors.get(c) || origin;
        if (!locations.has(anchor)) locations.set(anchor, []);
        locations.get(anchor).push(p);
      }
      c.leaders = leaders;
    }
    packCloud(locations, Math.min(155, width * 0.18, height * 0.18));
    locations.clear();
    for (const p of points)
      if (!p.side && !p.core && !coords[p.i]) {
        const anchor = coords[p.c.leaders.get(p.sub).i];
        if (!locations.has(anchor)) locations.set(anchor, []);
        locations.get(anchor).push(p);
      }
    packCloud(locations, Math.min(85, width * 0.12, height * 0.12));
    locations.clear();
    for (const p of points)
      if (p.side) {
        const target =
          p.links.filter((q) => !q.side && q.c === p.c).sort(rank)[0] || p.c.leaders.get(p.sub) || p.c.items[0];
        const anchor = coords[target.i];
        if (!locations.has(anchor)) locations.set(anchor, []);
        locations.get(anchor).push(p);
      }
    packCloud(locations, Math.min(74, width * 0.1, height * 0.1));
    return coords;
  }
  // Retain all other vertices in the quadtree. Fine-scale geometry is
  // computed for the whole graph, then aligned with its nearest visible
  // community member. No new edges are created by this projection.
  if (core.length < nodes.length) {
    const fine = compute({ nodes, edges });
    const queue = [...core];
    for (const p of queue) p.anchor = p;
    for (const p of queue)
      for (const q of p.links)
        if (!q.anchor) {
          q.anchor = p.anchor;
          queue.push(q);
        }
    let max = 0;
    for (const [x, y] of fine) max = Math.max(max, Math.abs(x), Math.abs(y));
    const squash = (x) => Math.max(-0.52, Math.min(0.52, x));
    for (const p of points)
      if (!p.core) {
        const [x, y] = fine[p.i];
        if (p.anchor) {
          const [u, v] = fine[p.anchor.i],
            [a, b] = coords[p.anchor.i];
          const r = Math.max(1, Math.hypot(x - u, y - v));
          coords[p.i] = [a + (0.095 * Math.tanh(r / 7) * (x - u)) / r, b + (0.115 * Math.tanh(r / 7) * (y - v)) / r, 0];
        } else coords[p.i] = [squash((0.5 * x) / (max || 1)), squash((0.5 * y) / (max || 1)), 0];
      }
  }
  return coords;
}

// Circular seriation places strongly connected communities next to one
// another. Distances follow arc length on the available ellipse, so a
// landscape and portrait window can use the same topology.
function overlapLayout({ size: [w, h], counts, links }) {
  const n = counts.length,
    centers = [],
    points = [[0, 0, 1]],
    small = w < 670;
  const weights = counts.map(() => new Float64Array(n)),
    ids = [-1];
  counts.forEach((m, k) => {
    for (let j = 0; j < m; j++) ids.push(k);
  });
  for (const [a, b, v] of links) {
    const i = ids[a],
      j = ids[b];
    if (i === j || i < 0 || j < 0) continue;
    weights[i][j] += v;
    weights[j][i] += v;
  }
  const left = new Set(counts.keys()),
    order = [];
  let cur = 0;
  while (left.size) {
    left.delete(cur);
    order.push(cur);
    cur = [...left].sort((a, b) => weights[cur][b] - weights[cur][a] || a - b)[0];
  }
  const rx = Math.max(82, w * (small ? 0.32 : 0.35)),
    ry = h * 0.345;
  const arc = [0],
    start = rx > ry ? Math.PI : 1.5 * Math.PI;
  for (let j = 1; j <= 720; j++) {
    const t = start + ((j - 0.5) * Math.PI) / 360;
    arc.push(arc.at(-1) + (Math.hypot(rx * Math.sin(t), ry * Math.cos(t)) * Math.PI) / 360);
  }
  for (const [i, k] of order.entries()) {
    const pos = (arc.at(-1) * i) / n;
    const t = start + (arc.findIndex((d) => d >= pos) * Math.PI) / 360;
    centers[k] = [rx * Math.cos(t), ry * Math.sin(t)];
  }
  const delta = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1]);
  for (const [k, m] of counts.entries()) {
    const [x, y] = centers[k],
      first = points.length;
    // The most supported peer is closest to the common node. Local
    // forces use only real within-group edges. No extra edge is drawn.
    const dots = Array.from({ length: m }, (_, i) => ({ i }));
    const within = links
      .filter(([a, b]) => ids[a] === k && ids[b] === k)
      .map(([a, b, w]) => ({ source: a - first, target: b - first, w }));
    const gap = Math.min(...centers.map((pos, j) => (j === k ? Infinity : delta(pos, centers[k]))));
    const unit = Math.max(38, Math.min(91, (gap / Math.sqrt(m)) * 0.82, w * 0.14, h * 0.13));
    forceSimulation(dots)
      .stop()
      .randomSource(randomLcg(81))
      .force(
        "links",
        forceLink(within)
          .distance(unit)
          .strength((e) => Math.min(0.42, 0.08 * e.w))
      )
      .force("charge", forceManyBody().strength(-unit * 0.72))
      .force("x", forceX(0).strength(0.14))
      .force("y", forceY(0).strength(0.14))
      .force("collide", forceCollide(0.47 * unit).iterations(4))
      .tick(130);
    const phi = Math.atan2(y, x) + Math.PI - Math.atan2(dots[0].y, dots[0].x);
    const sx = dots.reduce((s, p) => s + p.x, 0) / m,
      sy = dots.reduce((s, p) => s + p.y, 0) / m;
    for (const p of dots) {
      const u = p.x - sx,
        v = p.y - sy;
      points.push([
        (x + u * Math.cos(phi) - v * Math.sin(phi)) / (w - 82),
        (y + u * Math.sin(phi) + v * Math.cos(phi)) / (h - 86),
        1,
      ]);
    }
  }
  return points;
}

self.onmessage = ({ data }) => {
  try {
    self.postMessage({
      points: data.counts
        ? overlapLayout(data)
        : data.hosts
        ? hierarchy(data)
        : data.viewport
        ? overview(data)
        : data.count !== undefined
        ? partition(data)
        : compute(data),
    });
  } catch (e) {
    self.postMessage({ error: e.message, trace: e.stack });
  }
};
