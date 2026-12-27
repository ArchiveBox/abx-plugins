// Keep one representative per site visible before filling the remaining
// space with individual pages. The graph never needs a collection query.
function pageLinks(root, text, filters, limit) {
  const sites = new Map([[root.hostname.replace(/^www\./, ""), 0]]), pages = new Map();
  root.hash = "";
  for (const line of text.split("\n")) {
    let url;
    try { url = new URL(JSON.parse(line).url); } catch { continue; }
    url.hash = "";
    if (!/^https?:$/.test(url.protocol) || url.href === root.href) continue;
    const host = url.hostname.replace(/^www\./, "");
    const path = url.pathname.replace(/\/+$/, "");
    if (filters.domains.some(d => host === d || host.endsWith("." + d)) ||
        filters.assets.includes(host) || filters.paths[host]?.includes(path) ||
        filters.suffixes.some(s => path.toLowerCase().endsWith(s))) continue;
    if (!sites.has(host)) sites.set(host, sites.size);
    pages.set(url.href, url);
  }
  const seen = new Set(), first = [], rest = [];
  for (const url of [root, ...pages.values()]) {
    const host = url.hostname.replace(/^www\./, "");
    const repeated = seen.has(host);
    seen.add(host);
    const caption = repeated && (url.pathname !== "/" || url.search) ? url.pathname + url.search : host;
    (repeated ? rest : first).push({key:url.href, title:url.href, caption, community:sites.get(host),
      archived:url === root, radius:url === root ? 10 : 6, color:url === root ? "#9e204c" : "#287c86"});
  }
  return first.concat(rest).slice(0, limit);
}
