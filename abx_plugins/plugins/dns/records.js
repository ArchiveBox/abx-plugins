"use strict";

const { execFile } = require("node:child_process");
const { createHash, X509Certificate } = require("node:crypto");
const { Resolver } = require("node:dns/promises");
const fs = require("node:fs");
const { isIP } = require("node:net");
const { parentPort, workerData } = require("node:worker_threads");
const { describeResolver, validateDnssec, serverArgs } = require("./resolvers.js");

function add(group, name, type, value) {
  const row = { name, type, value };
  group.records.push(row);
  return row;
}

// sslcerts runs independently and may be disabled or still writing. Compare
// only the chain from this capture and origin, without opening a TLS socket.
function compareChain(origin, rows, started) {
  if (!rows.length) return;
  const read = name => {
    const path = "../sslcerts/" + name;
    const stat = fs.lstatSync(path);
    if (!stat.isFile() || stat.size > 262144 || stat.mtimeMs < started) return "";
    return fs.readFileSync(path, "utf8");
  };
  try {
    const record = JSON.parse(read("sslcerts.jsonl").split("\n")[0]);
    if (new URL(record.url).origin !== origin || !record.leafFingerprint256) return;
    const pem = read("chain.pem").match(/-----BEGIN CERTIFICATE-----[\s\S]+?-----END CERTIFICATE-----/g);
    if (!pem?.length || pem.length > 16) return;
    const chain = pem.map(cert => new X509Certificate(cert));
    const fingerprint = chain[0].fingerprint256.replaceAll(":", "").toLowerCase();
    if (fingerprint !== record.leafFingerprint256.replaceAll(":", "").toLowerCase()) return;
    for (const row of rows) {
      const [usage, selector, matching, association] = row.value.split(" ");
      // Usages 1/3 bind the leaf, 0/2 a CA. A byte match by itself is
      // independent of both DNSSEC validation and PKIX path verification.
      if (!/^[0-3]$/.test(usage) || !/^[01]$/.test(selector) || !/^[012]$/.test(matching)) continue;
      const candidates = usage === "1" || usage === "3" ? chain.slice(0, 1) : chain.slice(1);
      if (!candidates.length) continue;
      const match = candidates.find(cert => {
        const data = selector === "0" ? cert.raw : cert.publicKey.export({ type: "spki", format: "der" });
        const bytes = matching === "0" ? data : createHash(matching === "1" ? "sha256" : "sha512").update(data).digest();
        return bytes.toString("hex") === association.toLowerCase();
      });
      row.matches = Boolean(match);
      if (match) row.fingerprint256 = match.fingerprint256;
    }
  } catch {
    // Missing or malformed sibling artifacts leave the association unchecked.
  }
}

function collectRecords(capture, url) {
  const server = capture.nameservers[0];
  const target = URL.parse(url);
  const primaryHost = target?.hostname.replace(/\.$/, "");
  const resolver = new Resolver({ timeout: 450, tries: 1 });
  if (server) resolver.setServers([server]);
  const hosts = new Map(), queries = new Map(), queue = [], pending = [];
  const zones = capture.zones = Object.create(null);
  const domains = capture.domains = [];
  let active = 0, dig, validator;
  const associations = [], ports = new Set();

  // Cache both in-flight and completed queries within this snapshot. Limit
  // outstanding work on pages with dozens of third-party origins.
  function drain() {
    while (active < 16 && queue.length) {
      active++;
      queue.shift()().finally(() => { active--; drain(); });
    }
  }
  function lookup(name, type) {
    const key = type + " " + name;
    if (!queries.has(key)) {
      queries.set(key, new Promise(resolve => {
        queue.push(async () => {
          try { resolve(await resolver.resolve(name, type)); }
          catch (error) {
            // Only ascend the DNS tree for absent records. A timeout is
            // insufficient evidence that the parent policy applies.
            resolve(["ENOTFOUND", "ENODATA", "EBADRESP"].includes(error.code) ? null : undefined);
          }
        });
        drain();
      }));
    }
    return queries.get(key);
  }

  async function txt(group, name, prefix) {
    for (const chunks of await lookup(name, "TXT") || []) {
      const text = chunks.join("");
      if (prefix.test(text)) add(group, name, "TXT", text);
    }
  }
  function identities(group, name) {
    txt(group, "_dnslink." + name, /^dnslink=\/ip[fn]s\//);
    txt(group, "_atproto." + name, /^did=did:/);
  }
  async function zoneFor(domain) {
    // An SOA identifies the actual zone cut, including delegated subdomains
    // and multi-label public suffixes. Never guess it from the last two labels.
    const labels = domain.hostname.split(".");
    for (let i = 0; i < Math.min(6, labels.length - 1); i++) {
      const name = labels.slice(i).join(".");
      const soa = await lookup(name, "SOA");
      if (soa === undefined) return;
      if (!soa?.nsname) continue;
      domain.zone = name;
      if (zones[name]) return;
      const zone = zones[name] = { ts: new Date().toISOString(), records: [] };
      add(zone, name, "SOA", [soa.nsname, soa.hostmaster, soa.serial, soa.refresh, soa.retry, soa.expire, soa.minttl].join(" "));
      lookup(name, "NS").then(list => list?.forEach(ns => add(zone, name, "NS", ns)));
      lookup(name, "MX").then(list => list?.forEach(mx => add(zone, name, "MX", mx.priority + " " + (mx.exchange || "."))));
      txt(zone, name, /^v=spf1(?:\s|$)/i);
      txt(zone, "_dmarc." + name, /^v=DMARC1(?:;|$)/i);
      if (name !== domain.hostname) identities(zone, name);
      return;
    }
  }
  async function caa(domain) {
    const labels = domain.hostname.split(".");
    for (let i = 0; i < Math.min(6, labels.length - 1); i++) {
      const name = labels.slice(i).join(".");
      const records = await lookup(name, "CAA");
      if (records === undefined) return;
      if (!records?.length) continue;
      for (const record of records) {
        const tag = Object.keys(record).find(k => k !== "critical" && k !== "type");
        if (tag) add(domain, name, "CAA", [record.critical, tag, record[tag]].join(" "));
      }
      break;
    }
  }

  async function tlsa(domain, port) {
    const name = "_" + port + "._tcp." + domain.hostname;
    if (ports.has(name)) return;
    ports.add(name);
    const primary = domain.hostname === primaryHost && port === (target.port || "443") && target.protocol === "https:";
    // Earlier Node 22 builds lack TLSA support. delv can still fetch the
    // primary association directly when installed alongside dig.
    if (!resolver.resolveTlsa && primary) {
      validator = validateDnssec(domain, name, "TLSA", server);
      return;
    }
    const records = await lookup(name, "TLSA");
    if (!records?.length) return;
    for (const record of records) {
      const hex = Buffer.from(record.data).toString("hex");
      const row = add(domain, name, "TLSA", [record.certUsage, record.selector, record.match, hex].join(" "));
      if (primary) associations.push(row);
    }
    if (primary) {
      validator = validateDnssec(domain, name, "TLSA", server);
    }
  }

  async function aliases(domain) {
    let name = domain.hostname;
    const seen = new Set();
    while (name && !seen.has(name) && seen.size < 16) {
      seen.add(name);
      const targets = await lookup(name, "CNAME");
      if (!targets?.length) break;
      add(domain, name, "CNAME", targets[0] + ".");
      name = targets[0];
    }
  }

  // Node's DNS API has no HTTPS query. dig is shipped with delv. Batch
  // HTTP service bindings and the aliases in their answers in one process.
  function bindings() {
    if (dig || !pending.length) return;
    const batch = pending.splice(0, 16);
    const args = [...serverArgs(server), "+noall", "+question", "+answer", "+nosplit", "+tries=1", "+time=1"];
    for (const domain of batch) args.push("-q", domain.hostname + ".", "-t", "TYPE65");
    dig = execFile("dig", args, { timeout: 1500, maxBuffer: 262144 }, (error, stdout) => {
      let domain;
      for (const line of stdout.split("\n")) {
        const question = line.match(/^;(\S+)\.\s+IN\s+(?:HTTPS|TYPE65)$/i);
        if (question) domain = hosts.get(question[1].toLowerCase());
        const rr = line.match(/^(\S+)\.\s+(\d+)\s+IN\s+(CNAME|HTTPS|TYPE65)\s+(.+)$/i);
        if (domain && rr) add(domain, rr[1], rr[3] === "TYPE65" ? "HTTPS" : rr[3], rr[4]).ttl = Number(rr[2]);
      }
      if (error) for (const item of batch) {
        item.error = error.code || "incomplete";
        if (error.code === "ENOENT") aliases(item);
      }
      dig = null;
      bindings();
    });
  }

  function observe(url) {
    const request = URL.parse(url);
    const hostname = request?.hostname.replace(/\.$/, "").toLowerCase();
    if (!server || !hostname || isIP(hostname) || !hostname.includes(".") || !/^[a-z0-9_.-]+$/.test(hostname)) return;
    const existing = hosts.get(hostname);
    if (existing) {
      if (request.protocol === "https:") tlsa(existing, request.port || "443");
      return;
    }
    const domain = { hostname, server, ts: new Date().toISOString(), records: [] };
    hosts.set(hostname, domain);
    domains.push(domain);
    pending.push(domain);
    setImmediate(bindings);
    zoneFor(domain);
    caa(domain);
    identities(domain, hostname);
    if (request.protocol === "https:") tlsa(domain, request.port || "443");
  }

  if (target) observe(url);
  return {
    observe,
    finish() {
      pending.length = 0;
      dig?.kill();
      validator?.kill();
      // Only attach authenticated status to the exact associations returned
      // by delv. The independent fast lookup can differ during a key rollover.
      if (!target) return;
      const domain = hosts.get(primaryHost);
      const proof = domain?.dnssec;
      if (proof?.answer) {
        const signed = proof.answer.split("\n").flatMap(line => {
          const [, , cls, type, ...parts] = line.trim().split(/\s+/);
          return cls === "IN" && type === "TLSA" ? [parts.join(" ").toLowerCase()] : [];
        });
        if (!resolver.resolveTlsa) {
          for (const value of signed) associations.push(add(domain, proof.hostname, "TLSA", value));
        }
        if (proof.status === "validated") {
          for (const row of associations) row.validated = signed.includes(row.value);
        }
      }
      compareChain(target.origin, associations, Date.parse(capture.ts));
    },
  };
}

// Only the listener writes dns.jsonl. This worker can exit at any point
// without losing an answer or changing the hook's result.
const { url, hostname, nameservers } = workerData;
const capture = {
  ts: new Date().toISOString(),
  type: "RESOLVERS",
  nameservers,
  resolvers: nameservers.map(describeResolver),
};
let validator = validateDnssec(capture, hostname, "A");
const records = collectRecords(capture, url);
parentPort.on("message", message => {
  if (message === null) {
    validator?.kill();
    records.finish();
    parentPort.postMessage(JSON.stringify(capture) + "\n");
    parentPort.close();
  } else if (message === "AAAA") {
    // Validate the address family Chrome actually used for the first request.
    validator?.kill();
    validator = validateDnssec(capture, hostname, "AAAA");
  } else {
    records.observe(message);
  }
});
