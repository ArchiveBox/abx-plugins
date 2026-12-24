"use strict";

const { Resolver } = require("node:dns/promises");
const fs = require("node:fs");
const { BlockList, isIP } = require("node:net");

// These are address conventions. They identify the configured endpoint,
// independently of which recursive server ultimately sends a query.
const services = new Map([
  ["127.0.0.11", "Docker embedded DNS"],
  ["127.0.0.53", "systemd-resolved"],
  ["127.0.0.54", "systemd-resolved proxy"],
  ["100.100.100.100", "Tailscale"],
  ["fd7a:115c:a1e0::53", "Tailscale"],
  ...["1.1.1.1", "1.0.0.1", "2606:4700:4700::1111", "2606:4700:4700::1001"].map(ip => [ip, "Cloudflare"]),
  ...["8.8.8.8", "8.8.4.4", "2001:4860:4860::8888", "2001:4860:4860::8844"].map(ip => [ip, "Google Public DNS"]),
  ...["9.9.9.9", "149.112.112.112", "2620:fe::fe", "2620:fe::9"].map(ip => [ip, "Quad9"]),
]);

function scope(ip) {
  if (ip.startsWith("127.") || ip === "::1") return "Loopback";
  if (isIP(ip) === 6) {
    if (/^f[cd]/i.test(ip)) return "Private";
    if (/^fe[89ab]/i.test(ip)) return "Link-local";
    return /^[23][0-9a-f]{3}:/i.test(ip) && !/^2001:db8:/i.test(ip) ? "Public" : "Reserved";
  }
  const [a, b, c] = ip.split(".").map(Number);
  if (a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168)) return "Private";
  if (a === 100 && b >= 64 && b <= 127) return "Shared";
  if (a === 169 && b === 254) return "Link-local";
  if (!a || a >= 224 || (a === 198 && [18, 19].includes(b)) ||
      ["192.0.0", "192.0.2", "198.51.100", "203.0.113"].includes([a, b, c].join("."))) return "Reserved";
  return "Public";
}

function dockerForwarders() {
  // Docker records its external servers in a comment, including host(IP)
  // entries reachable only from the host. Never query those directly.
  try {
    const config = fs.readFileSync("/etc/resolv.conf", "utf8");
    const list = config.match(/^# ExtServers:\s*\[([^\]]*)\]/m)?.[1] || "";
    return list.split(/\s+/).flatMap(value => {
      const hostIp = value.match(/^host\((.+)\)$/)?.[1];
      const ip = hostIp || value;
      return isIP(ip) ? [{ ip, host: Boolean(hostIp), service: services.get(ip) }] : [];
    });
  } catch {
    return [];
  }
}

function originQuery(ip) {
  if (isIP(ip) === 4) return ip.split(".").reverse().join(".") + ".origin.asn.cymru.com";
  // Team Cymru uses all 32 nibbles in reverse order, including omitted zeros.
  const [left, right = ""] = ip.split("::").map(part => part.split(":").map(word => word.padStart(4, "0")).join(""));
  return (left.padEnd(32 - right.length, "0") + right).split("").reverse().join(".") + ".origin6.asn.cymru.com";
}

async function recordRoutes(ip, resolver, info) {
  const answers = await resolver.resolveTxt(originQuery(ip));
  const routes = [];
  for (const chunks of answers) {
    const [numbers, prefix] = chunks.join("").split("|").map(value => value.trim());
    const [base, bits] = (prefix || "").split("/");
    if (!isIP(base) || isIP(base) !== isIP(ip) || !/^\d{1,3}$/.test(bits)) continue;
    const family = isIP(ip) === 6 ? "ipv6" : "ipv4";
    const network = new BlockList();
    if (+bits > (family === "ipv6" ? 128 : 32)) continue;
    network.addSubnet(base, +bits, family);
    if (!network.check(ip, family)) continue;
    for (const number of numbers.split(/\s+/)) {
      if (/^[1-9]\d{0,9}$/.test(number) && +number <= 4294967295) {
        routes.push({ asn: Number(number), prefix, source: "asn.cymru.com" });
      }
    }
  }
  // Keep the prefix even if the separate AS description query is blocked.
  info.routes = routes.slice(0, 4);
  await Promise.all(info.routes.map(async route => {
    const names = await resolver.resolveTxt(`AS${route.asn}.asn.cymru.com`).catch(() => []);
    const fields = names[0]?.join("").split("|").map(value => value.trim());
    if (fields && fields[0] === String(route.asn)) route.name = fields[4];
  }));
}

function describeAddress(ip, resolver, info) {
  // Keep private addresses out of public reverse and ASN queries.
  if (scope(ip) !== "Public") return;
  resolver.reverse(ip).then(names => { info.ptr = names; }).catch(() => {});
  recordRoutes(ip, resolver, info).catch(() => {});
}

async function observeEgress(resolver, info) {
  let start = performance.now();
  // Prefer a public IPv4. The TXT diagnostic can also report IPv6 when
  // there is no IPv4 answer. Ignore its separate EDNS client subnet data.
  info.query = "whoami.akamai.net";
  let address = (await resolver.resolve4(info.query).catch(() => [])).find(ip => scope(ip) === "Public");
  if (!address) {
    start = performance.now();
    info.query = "o-o.myaddr.l.google.com";
    const answers = await resolver.resolveTxt(info.query);
    address = answers.map(chunks => chunks.join("")).find(ip => isIP(ip) && scope(ip) === "Public");
  }
  info.elapsed_ms = Math.round(performance.now() - start);
  if (!address) {
    info.error = "ENODATA";
    return;
  }
  info.egress = { ip: address };
  describeAddress(address, resolver, info.egress);
}

function describeResolver(server) {
  // getServers() includes a port only for non-default endpoints.
  const ip = isIP(server) ? server : server.replace(/:\d+$/, "").replace(/^\[|\]$/g, "");
  const info = { server, scope: scope(ip), service: services.get(ip) };
  if (ip === "127.0.0.11") info.forwarders = dockerForwarders();

  // Pin all lookups to this server. Otherwise failover can attribute an
  // answer from another resolver to this one. No retries or shutdown waits.
  try {
    const resolver = new Resolver({ timeout: 400, tries: 1 });
    resolver.setServers([server]);
    describeAddress(ip, resolver, info);
    observeEgress(resolver, info).catch(error => { info.error = error.code || error.name; });
  } catch (error) {
    info.error = error.code || error.name;
  }
  return info;
}

module.exports = { describeResolver };
