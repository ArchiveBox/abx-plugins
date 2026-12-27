// Runs inside networkGraph(frame), sharing the explorer's canvas, labels,
// hit testing and gestures. Scope selectors and events to this preview.
// The snapshot card already has its own document. Embedded graphs such as
// citations provide a frame to isolate their styles from the surrounding UI.
const document = frame.contentDocument || frame.ownerDocument, window = document.defaultView;
const mount = frame.contentDocument ? document.body : frame;
const physics = { forceSimulation, forceCollide };
const measure = document.createElement("canvas").getContext("2d"), clusterIndex = null;
let layout, zo = 1, dx = 0, dy = 0;
document.head.append(frame.ownerDocument.getElementById("networkgraph-css").content.cloneNode(true));
document.head.append(frame.ownerDocument.getElementById("networkgraph-styles").content.cloneNode(true));
mount.innerHTML = '<div id="plot" style="height:100vh"><div id="detail"></div><div id="zoom"><button id="plus" aria-label="Zoom in">+</button><button id="minus" aria-label="Zoom out">−</button><button id="fit">Fit</button></div><div id="caption"></div></div>';
bindZoom();
function resize() {
  if (!layout || !frame.clientWidth) return;
  layout.w = frame.clientWidth;
  layout.h = frame.clientHeight;
  layout.small = layout.w < 650;
  const v = layout.graph;
  if (v.arrange) {
    v.arrange(layout.w, layout.h);
    v.tree = d3.quadtree().x(p => p.x).y(p => p.y).addAll(v.points);
  }
  paint();
}
const observer = new ResizeObserver(resize);
observer.observe(frame);
window.addEventListener("pagehide", () => observer.disconnect(), { once: true });
return (nodes, edges, onActivate, { cluster, arrange, card } = {}) => {
  stopMotion();
  settling?.();
  sprites.clear();
  $("detail").replaceChildren();
  zo = 1;
  dx = dy = 0;
  for (const p of nodes) {
    p.arcs = [];
    p.list = [];
  }
  for (const edge of edges) {
    edge.a.arcs.push(edge);
    edge.b.arcs.push(edge);
  }
  for (const p of nodes) p.degree = p.arcs.length;
  if (card) {
    // Partition once per paper. Only observed arcs enter the canvas
    // and drag simulation, never the layout's similarity weights.
    for (const p of nodes) p.core = true;
    cluster(partition, clusterColors);
    const graph = { overview: true, focused: nodes[0], points: nodes, grouped: true,
      groups: new Map(), pins: new Map(), arrange, card, onActivate };
    layout = { graph };
    resize();
    return matches => {
      graph.matches = matches;
      graph.hot = null;
      paint();
    };
  }
  // Partition once, without direction. Keep the actual directed arcs for
  // painting and dragging, including cycles and cross-community links.
  const index = new Map(nodes.map((p, i) => [p, i]));
  const links = edges.map(e => [index.get(e.a), index.get(e.b), e.weight]);
  const labels = nodes[0].degree === links.length
    ? nodes.map(p => p.community ?? 0)
    : partition({ count: nodes.length, edges: links });
  const positions = layoutOverview({
    nodes: nodes.map((p, i) => [1, labels[i], 1 + p.degree]),
    edges: links,
    viewport: [frame.clientWidth, frame.clientHeight],
    focus: 0,
  });
  nodes.forEach((p, i) => {
    p.community = labels[i];
    p.core = true;
    p.x = positions[i][0] * .88;
    p.y = positions[i][1] * .9;
  });
  const tree = d3.quadtree().x(p => p.x).y(p => p.y).addAll(nodes);
  const grouped = new Set(labels).size > 1;
  layout = { graph: { overview: true, focused: nodes[0], grouped, groups: new Map(), tree, pins: new Map(), onActivate } };
  resize();
};
