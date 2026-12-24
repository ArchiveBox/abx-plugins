import assert from "node:assert/strict";
import test from "node:test";
import { SnapshotGraph } from "../static/snapshot.mjs";

test("domain expansion preserves URL links across stream batches", () => {
  const graph = new SnapshotGraph();
  const nodes = new Map(), links = new Map(), hidden = new Set();
  const root = "https://archivebox.io/";
  const docs = "https://docs.archivebox.io/";
  const repo = "https://github.com/ArchiveBox/ArchiveBox";
  const plugins = "https://github.com/ArchiveBox/abx-plugins";
  graph.merge({
    nodes: [
      { id: root, domain: "archivebox.io", column: 0, count: 1 },
      { id: docs, domain: "archivebox.io", column: 1, count: 0 },
      { id: repo, domain: "github.com", column: 1, count: 1 },
    ],
    links: [
      { source: root, target: docs, value: 1 },
      { source: root, target: repo, value: 1 },
    ],
    captures: [],
  });
  const group = graph.project(nodes, links, hidden);
  assert.deepEqual([...nodes.keys()], ["archivebox.io", "github.com"]);
  assert.equal(group.count, 2);
  assert.equal(links.size, 1);
  group.expanded = true;
  assert.equal(graph.project(nodes, links, hidden).id, root);
  assert.deepEqual([...nodes.keys()], [root, docs, "github.com"]);

  graph.merge({
    nodes: [
      { id: docs, domain: "archivebox.io", column: 1, count: 0 },
      { id: plugins, domain: "github.com", column: 2, count: 1 },
    ],
    links: [
      { source: root, target: repo, value: 1 },
      { source: repo, target: docs, value: 1 },
      { source: docs, target: plugins, value: 1 },
    ],
    captures: [],
  });
  graph.project(nodes, links, hidden);
  assert.equal(nodes.get("github.com").count, 2);
  assert.equal(links.size, 4);
  nodes.get("github.com").expanded = true;
  graph.project(nodes, links, hidden);
  assert.ok(links.has(`${docs}\0${plugins}`));
  assert.ok(links.has(`${repo}\0${docs}`));

  for (const domain of graph.domains.values()) domain.expanded = false;
  assert.equal(graph.project(nodes, links, hidden), group);
  assert.equal(group.count, 2);
  assert.deepEqual([...links.values()], [
    { source: "archivebox.io", target: "github.com", value: 2 },
    { source: "github.com", target: "archivebox.io", value: 1 },
  ]);
  hidden.add(docs);
  graph.project(nodes, links, hidden);
  assert.equal(group.count, 1);
  assert.equal(links.size, 1);
  assert.equal(links.get("archivebox.io\0github.com").value, 1);
});
