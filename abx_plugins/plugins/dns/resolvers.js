"use strict";

const { Resolver } = require("node:dns/promises");
const fs = require("node:fs");
const { execFile } = require("node:child_process");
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

// A network can host many DNS products. Only retain a service match when
// its own diagnostic returns the expected record through this resolver.
// Keep just the OpenDNS server marker: other TXT fields contain client data.
const diagnostics = [
  ["Cloudflare 1.1.1.1", "is-cf.help.every1dns.net", "CNAME", /^target\.every1dns\.net\.?$/i],
  ["Google Public DNS", "test.dns.google.com", "TXT", /^Thanks for using Google Public DNS\.$/],
  ["Quad9", "proto.on.quad9.net", "TXT", /^(do53-udp|do53-tcp|doh|dot|dnscrypt-udp|dnscrypt-tcp)$/],
  ["OpenDNS", "debug.opendns.com", "TXT", /^server [a-z0-9.-]+$/i],
  ["Control D", "verify.controld.com", "A", /^147\.185\.34\.1$/],
];

async function checkService(resolver, info, [service, query, type, expected]) {
  const records = await resolver.resolve(query, type);
  const answer = records.map(record => type === "TXT" ? record.join("") : record)
    .find(value => expected.test(value));
  if (!answer) return;
  const match = { service, query, type, answer };
  info.diagnostics.push(match);

  // These answers describe the provider-facing hop. A forwarding resolver
  // may use a different protocol than the browser or the local DNS client.
  if (service === "Quad9") match.protocols = [{ protocol: answer, query, answer }];
  if (service === "Cloudflare 1.1.1.1") {
    for (const protocol of ["doh", "dot"]) {
      const name = `is-${protocol}.help.every1dns.net`;
      resolver.resolveCname(name).then(names => {
        const target = names.find(value => expected.test(value));
        if (target) {
          match.protocols ??= [];
          match.protocols.push({ protocol, query: name, answer: target });
        }
      }).catch(() => {});
    }
  }
}

function describeResolver(server) {
  // getServers() includes a port only for non-default endpoints.
  const ip = isIP(server) ? server : server.replace(/:\d+$/, "").replace(/^\[|\]$/g, "");
  const info = { server, scope: scope(ip), service: services.get(ip), diagnostics: [] };
  if (ip === "127.0.0.11") info.forwarders = dockerForwarders();

  // Pin all lookups to this server. Otherwise failover can attribute an
  // answer from another resolver to this one. No retries or shutdown waits.
  try {
    const resolver = new Resolver({ timeout: 400, tries: 1 });
    resolver.setServers([server]);
    // Run independently so a missed or filtered query never holds up a
    // positive result, Chrome navigation, or snapshot shutdown.
    for (const check of diagnostics) checkService(resolver, info, check).catch(() => {});
    describeAddress(ip, resolver, info);
    observeEgress(resolver, info).catch(error => { info.error = error.code || error.name; });
  } catch (error) {
    info.error = error.code || error.name;
  }
  return info;
}

function serverArgs(server) {
  return isIP(server) ? [`@${server}`] : [
    `@${server.replace(/:\d+$/, "").replace(/^\[|\]$/g, "")}`, "-p", server.split(":").pop(),
  ];
}

// delv validates locally from the root trust anchor. A resolver's AD flag
// alone cannot authenticate an answer received over plain DNS.
function validateDnssec(capture, hostname, type, server = capture.nameservers[0]) {
  if (!server || !hostname || isIP(hostname) || hostname.startsWith("[")) return;
  const check = { ts: new Date().toISOString(), hostname, type, server, validator: "delv", status: "incomplete" };
  capture.dnssec = check;
  // Retain the packets and validation decisions (DNSKEY, DS, RRSIG and
  // authenticated denial) already fetched by delv, without a second walk.
  const args = [...serverArgs(server), "-q", hostname.replace(/\.$/, "") + ".", "-t", type, "+nosplit", "+mtrace", "+vtrace"];
  const start = performance.now();
  const child = execFile("delv", args, { timeout: 1500, maxBuffer: 524288 }, (error, stdout, stderr) => {
    check.elapsed_ms = Math.round(performance.now() - start);
    if (error?.killed) return;
    check.status = error?.code === "ENOENT" || /no crypto support|no trusted keys/i.test(stderr)
      ? "unavailable" : "unverified";
    if (stderr && error) check.error = stderr.trim().slice(-512);
    if (error) return;
    // Preserve the signed answer and compare the actual address, since two
    // valid CDN lookups may still return different sets of IPs.
    check.answer = stdout.trim();
    if (type === "TLSA") {
      if (/^; fully validated$/m.test(stdout) && /\sIN\s+RRSIG\s+TLSA\s/.test(stdout)) check.status = "validated";
      else if (/^; unsigned answer$/m.test(stdout)) check.status = "unsigned";
      return;
    }
    check.addresses = [];
    for (const line of stdout.split("\n")) {
      const [, , cls, rrtype, address] = line.trim().split(/\s+/);
      if (cls === "IN" && rrtype === type && isIP(address)) check.addresses.push(address);
    }
    if (!check.addresses.length) return;
    if (/^; fully validated$/m.test(stdout) && /\sIN\s+RRSIG\s/.test(stdout)) check.status = "validated";
    else if (/^; unsigned answer$/m.test(stdout)) check.status = "unsigned";
  });
  // Shutdown may precede the callback. Preserve the validation steps that
  // have already arrived, even when the final verdict is still incomplete.
  child.stderr?.setEncoding("utf8").on("data", chunk => {
    check.trace = (check.trace || "") + chunk;
  });
  return child;
}

module.exports = { describeResolver, validateDnssec, serverArgs };
