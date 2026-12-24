// ForceGraph replaces link endpoints with live objects. Keep the URL edges
// separate so opening a second domain can recover the exact directed links.
export class SnapshotGraph {
  urls = new Map();
  domains = new Map();
  links = new Map();

  merge(data) {
    for (const row of data.nodes) {
      const domain = row.domain || (URL.canParse(row.id) ? new URL(row.id).hostname : row.id);
      let group = this.domains.get(domain);
      if (!group) {
        // BFS delivers the shortest distance first, including the root at 0.
        group = { id: domain, column: row.column, urls: [], expanded: false };
        this.domains.set(domain, group);
      }
      if (row.favicon) group.favicon = row.favicon;
      let node = this.urls.get(row.id);
      if (!node) {
        node = { id: row.id, column: row.column, domain, captures: new Map() };
        this.urls.set(row.id, node);
        group.urls.push(node);
      }
      node.count = row.count;
    }
    for (const capture of data.captures)
      this.urls.get(capture.domain).captures.set(capture.id, capture);
    for (const edge of data.links) {
      // A saved backlink supersedes an earlier same-domain association.
      const reverse = `${edge.target}\0${edge.source}`;
      if (!edge.same_domain && this.links.get(reverse)?.same_domain)
        this.links.delete(reverse);
      this.links.set(`${edge.source}\0${edge.target}`, edge);
    }
  }

  project(nodes, links, hidden) {
    nodes.clear();
    links.clear();
    const endpoints = new Map();
    let root;
    for (const group of this.domains.values()) {
      group.count = 0;
      for (const url of group.urls) {
        if (hidden.has(url.id)) continue;
        group.count++;
        const node = group.expanded ? url : group;
        nodes.set(node.id, node);
        endpoints.set(url.id, node.id);
        if (url.column === 0) root = node;
      }
    }
    for (const edge of this.links.values()) {
      const source = endpoints.get(edge.source);
      const target = endpoints.get(edge.target);
      if (!source || !target || source === target) continue;
      const key = `${source}\0${target}`;
      const link = links.get(key);
      if (link) link.value += edge.value;
      else links.set(key, { ...edge, source, target });
    }
    return root;
  }
}
