// Runs inside networkGraph(frame), sharing the explorer's canvas, labels,
// hit testing and gestures. Scope selectors and events to this preview.
const window = frame.contentWindow, document = frame.contentDocument;
const measure = document.createElement("canvas").getContext("2d"), clusterIndex = null;
let layout, zo = 1, dx = 0, dy = 0;
document.head.append(frame.ownerDocument.getElementById("networkgraph-css").content.cloneNode(true));
document.head.append(frame.ownerDocument.getElementById("networkgraph-styles").content.cloneNode(true));
document.body.innerHTML = '<div id="plot" style="height:100vh"><div id="detail"></div><div id="zoom"><button id="plus" aria-label="Zoom in">+</button><button id="minus" aria-label="Zoom out">−</button><button id="fit">Fit</button></div><div id="caption"></div></div>';
bindZoom();
function resize() {
  if (!layout || !frame.clientWidth) return;
  layout.w = frame.clientWidth;
  layout.h = frame.clientHeight;
  layout.small = layout.w < 650;
  paint();
}
const observer = new ResizeObserver(resize);
observer.observe(frame);
window.addEventListener("pagehide", () => observer.disconnect(), { once: true });
return (nodes, edges, onActivate) => {
  stopMotion();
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
  const tree = d3.quadtree().x(p => p.x).y(p => p.y).addAll(nodes);
  layout = { graph: { overview: true, tree, pins: new Map(), onActivate } };
  resize();
};
