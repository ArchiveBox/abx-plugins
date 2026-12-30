#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,./config.json:required_binaries node
// /// script
// ///
const fs = require("node:fs");
const path = require("node:path");
const { createHash } = require("node:crypto");
const { spawnSync } = require("node:child_process");
const { setTimeout: sleep } = require("node:timers/promises");
const {
  loadConfig,
  parseArgs,
  emitArchiveResultRecord,
  ensureNodeModuleResolution,
  writeFileAtomic,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);
const WHO = "https://www.whosampled.com";
const MB = "https://musicbrainz.org";
const trackURL = /^https:\/\/www\.whosampled\.com\/[^/?#]+\/[^/?#]+\/$/;
const normalized = (s) => s.toLowerCase().replace(/[^\p{L}\p{N}]/gu, "");
const identity = (t) => normalized(t.artist) + "\n" + normalized(t.title);
const text = (node) => node?.text.replace(/\s+/g, " ").trim() || "";

function sameTrack(track, artist, title) {
  // The catalog sometimes leaves out a quoted nickname.
  return (
    normalized(track.title) === normalized(title) &&
    [track.artist, track.artist.replace(/^"[^"]+"\s+/, "")].some(
      (a) => normalized(a) === normalized(artist),
    )
  );
}

function mediaMetadata(root) {
  // Producers can point at a sibling's file. Resolve against the JSON-LD
  // document and only accept local files belonging to this snapshot.
  const records = new Map();
  for (const dir of fs.readdirSync(root, { withFileTypes: true })) {
    if (!dir.isDirectory() || dir.name.startsWith(".")) continue;
    for (const name of ["MusicRecording.jsonld", "graph.jsonld"]) {
      const file = path.join(root, dir.name, name);
      const stat = fs.lstatSync(file, { throwIfNoEntry: false });
      if (!stat?.isFile() || stat.size > 16 * 1024 * 1024) continue;
      let data;
      try {
        data = JSON.parse(fs.readFileSync(file, "utf8"));
      } catch {
        continue;
      }
      const nodes = Array.isArray(data) ? data : data?.["@graph"] ?? [data];
      if (!Array.isArray(nodes)) continue;
      for (const node of nodes) {
        if (node?.["@type"] !== "MusicRecording" || typeof node.contentUrl !== "string") continue;
        const [url, fragment] = node.contentUrl.split("#");
        if (!url || /^(?:\/|[\w+.-]+:)|\?/.test(url)) continue;
        let media;
        try {
          media = fs.realpathSync(path.resolve(root, dir.name, decodeURIComponent(url)));
        } catch {
          continue;
        }
        if (
          !media.startsWith(root + path.sep) ||
          path
            .relative(root, media)
            .split(path.sep)
            .some((part) => part.startsWith(".")) ||
          !fs.statSync(media).isFile()
        )
          continue;
        if (!records.has(media)) records.set(media, []);
        records.get(media).push({ node, fragment });
      }
    }
  }
  return records;
}

function previousTracks(entries, item) {
  const tracks = new Map();
  for (const { node, fragment } of entries) {
    if (
      (node.sha256 !== undefined && node.sha256 !== item.sha256) ||
      (fragment && fragment !== "track=" + item.stream)
    )
      continue;
    const track = {};
    for (const [key, field] of Object.entries({
      artist: "byArtist",
      title: "name",
      album: "inAlbum",
      isrc: "isrcCode",
    })) {
      const value = node[field]?.name ?? node[field];
      if (typeof value === "string" && value.trim()) track[key] = value.trim();
    }
    if (!track.artist || !track.title) continue;
    if (node.identifier?.propertyID === "Apple Music" && /^\d+$/.test(node.identifier.value))
      track.apple_id = String(node.identifier.value);
    // Merge downloader metadata and recognition IDs before any requests.
    tracks.set(identity(track), { ...tracks.get(identity(track)), ...track });
  }
  if (tracks.size) return [...tracks.values()];
  return item.tags.artist && item.tags.title ? [{ ...item.tags, source: "tags" }] : [];
}

function* mediaFiles(dir, root) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.name.startsWith(".")) continue;
    const file = path.join(dir, entry.name);
    if (entry.isDirectory()) yield* mediaFiles(file, root);
    else if (
      !path.extname(file) ||
      /\.(mp[234a]|mpeg|mpg|mov|avi|aiff?|m4[abv]|mkv|flac|wav|opus|oga|ogg|ogv|web[am]|mka|aac|ts|3gp|flv|bin)$/i.test(
        file,
      )
    ) {
      if (entry.isFile()) yield file;
      else if (
        entry.isSymbolicLink() &&
        fs.existsSync(file) &&
        fs.realpathSync(file).startsWith(root + path.sep) &&
        fs.statSync(file).isFile()
      )
        yield file;
    }
  }
}

async function recordings(root, ffprobe) {
  const metadata = mediaMetadata(root),
    files = [],
    seen = new Set();
  // Probe the copy with recording metadata first. A remux or a second
  // downloader should not cause a second catalog search for the same song.
  for (const file of new Set([...metadata.keys(), ...mediaFiles(root, root)])) {
    const stat = fs.statSync(file);
    const inode = stat.dev + ":" + stat.ino;
    if (seen.has(inode)) continue;
    seen.add(inode);
    // A captured playlist can reference network resources or other files.
    // Examine self-contained audio streams only, including those in video.
    const result = spawnSync(
      ffprobe,
      [
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        "aac,ac3,aiff,amr,ape,asf,avi,caf,dts,eac3,flac,flv,matroska,webm,mov,mp4,m4a,3gp,3g2,mj2,mp3,mpeg,mpegts,ogg,opus,wav,wv", // codespell:ignore caf
        "-show_entries",
        "stream=index,duration,codec_type:stream_disposition=attached_pic:format=duration:stream_tags=artist,title,isrc,album:format_tags=artist,title,isrc,album",
        "-of",
        "json",
        file,
      ],
      { timeout: 30000 },
    );
    if (result.error) throw result.error;
    if (result.status) continue;
    const { streams = [], format = {} } = JSON.parse(result.stdout);
    let sha256;
    for (const stream of streams) {
      const duration = Number(stream.duration || format.duration);
      if (stream.codec_type !== "audio" || !(duration > 30 && duration < 1800)) continue;
      if (!sha256) {
        const hash = createHash("sha256");
        for await (const bytes of fs.createReadStream(file)) hash.update(bytes);
        sha256 = hash.digest("hex");
      }
      const key = sha256 + ":" + stream.index;
      if (seen.has(key)) continue;
      seen.add(key);
      const tags = {};
      for (const obj of [format, stream])
        for (const [name, value] of Object.entries(obj.tags || {}))
          tags[name.toLowerCase()] = value;
      const item = {
        stream: stream.index,
        duration,
        tags,
        video: streams.some((s) => s.codec_type === "video" && !s.disposition?.attached_pic),
        path: path.relative(root, file),
        size: stat.size,
        sha256,
      };
      files.push({
        ...item,
        tracks: previousTracks(metadata.get(file) || [], item),
      });
    }
  }
  return files;
}

function sampleSources(track, recordings) {
  const samples = new Map();
  let matched = false;
  for (const recording of recordings) {
    if (!sameTrack(track, recording["artist-credit"][0].name, recording.title)) continue;
    matched = true;
    const relations = recording.relations || [];
    // A credited catalog link may include a release qualifier that the
    // artist and song names alone cannot predict.
    for (const entry of [
      recording,
      ...relations.filter((r) => r.type === "performance" && r.work).map((r) => r.work),
    ])
      for (const rel of entry.relations || [])
        if (trackURL.test(rel.url?.resource)) track.whosampled_url = rel.url.resource;
    for (const r of relations) {
      if (r.type !== "samples material" || r.direction !== "forward") continue;
      const source = r.recording;
      samples.set(source.id, {
        artist: source["artist-credit"].map((c) => c.name + (c.joinphrase || "")).join(""),
        title: source.title,
        url: MB + "/recording/" + source.id,
      });
    }
  }
  return matched ? [...samples.values()] : null;
}

function confirmedSamples(credits, relations) {
  // A catalog ID or album cover says nothing about sample credits. Secondary
  // relationships can only add links to a confirmed WhoSampled row.
  if (credits && !Array.isArray(credits))
    throw new Error("WhoSampled lookup failed: " + credits.error);
  const samples = new Map();
  for (const { artist, title, url } of credits || []) {
    const key = identity({ artist, title });
    if (!samples.has(key)) samples.set(key, { artist, title, whosampled: url });
  }
  if (Array.isArray(relations))
    for (const source of relations) {
      const sample = samples.get(identity(source));
      if (sample) sample.musicbrainz = source.url;
    }
  return [...samples.values()];
}

function creditRows(table) {
  if (!table) throw new Error("Missing WhoSampled listing");
  const rows = [];
  for (const row of table.querySelectorAll("tr")) {
    const cells = row.querySelectorAll("td");
    if (!cells.length) continue;
    const link = cells[1]?.querySelector("a[href]");
    const title = text(link),
      artist = text(cells[2]);
    if (!title || !artist) throw new Error("Incomplete WhoSampled credit");
    const url = new URL(link.getAttribute("href"), WHO);
    if (url.origin !== WHO || url.username || url.password)
      throw new Error("Invalid WhoSampled credit");
    rows.push({ title, artist, url: url.href });
  }
  if (!rows.length) throw new Error("Empty WhoSampled listing");
  return rows;
}

function savedSample(root, url, dir) {
  // The extension can save the signed-in document ahead of the crawl. Only
  // accept a matching canonical sample page from this exact snapshot.
  const canonical = new URL(url);
  canonical.search = canonical.hash = "";
  const file = [
    "chrome_extension_singlefile/singlefile.html",
    "singlefile/singlefile.html",
    "dom/output.html",
  ]
    .map((name) => path.join(root, name))
    .find((name) => fs.existsSync(name));
  if (!file) {
    const navigation = path.join(root, "chrome/navigation.json");
    if (fs.existsSync(navigation)) {
      const nav = JSON.parse(fs.readFileSync(navigation));
      if (nav.url === url && [404, 410].includes(nav.status)) return null;
      if (nav.url === url && nav.status >= 400)
        throw new Error("WhoSampled lookup failed: HTTP " + nav.status);
    }
    throw new Error("WhoSampled sample page missing");
  }
  if (fs.realpathSync(file) !== file || fs.statSync(file).size > 32 * 1024 * 1024)
    throw new Error("Invalid WhoSampled document");
  const page = require("node-html-parser").parse(fs.readFileSync(file, "utf8"));
  const href = page.querySelector('link[rel="canonical"]')?.getAttribute("href");
  if (!href || new URL(href, WHO).href !== canonical.href)
    throw new Error("WhoSampled sample page did not match the saved URL");
  function recording(role) {
    const block = page.querySelector("#sampleWrap_" + role);
    const link = block?.querySelector("a.trackName[href]");
    const title = text(link),
      artist = text(block?.querySelector(".sampleTrackArtists"));
    if (!title || !artist) throw new Error("Incomplete WhoSampled recording");
    const whosampled_url = new URL(link.getAttribute("href"), WHO).href;
    if (!whosampled_url.startsWith(WHO + "/")) throw new Error("Invalid WhoSampled recording URL");
    return { artist, title, whosampled_url };
  }
  const track = recording("dest");
  const sources = [{ ...recording("source"), url: canonical.href }];
  // A second table on the same page contains the reverse relationship.
  for (const section of page.querySelectorAll("section.subsection")) {
    if (!text(section.querySelector("h3")).startsWith("Other songs sampled in ")) continue;
    if (section.querySelector('a[rel="next"],.pagination'))
      throw new Error("Incomplete WhoSampled listing");
    sources.push(...creditRows(section.querySelector("table.tdata")));
  }
  track.samples = confirmedSamples(sources);
  track.album = text(page.querySelector("#sampleWrap_dest .release-name"));
  // Only use embedded cover bytes. The signed-in document must stay private.
  const image = page.querySelector('#sampleWrap_dest img[itemprop="thumbnailUrl"]');
  for (const attr of ["srcset", "src"]) {
    const encoded = image
      ?.getAttribute(attr)
      ?.match(/^data:image\/jpeg;base64,([A-Za-z0-9+/=]+)/)?.[1];
    if (!encoded || encoded.length >= 2 ** 21) continue;
    const cover = Buffer.from(encoded, "base64");
    if (
      cover.toString("base64") !== encoded ||
      !cover.subarray(0, 3).equals(Buffer.from([255, 216, 255]))
    )
      continue;
    track.cover = "cover-0.jpg";
    writeFileAtomic(path.join(dir, track.cover), cover);
    break;
  }
  return track;
}

async function catalogPage(tab, url, config, budget, signal, trackPage = false) {
  // Validate the requested and committed documents. Request interception
  // here also interferes with frames, forms and installed extensions.
  if (!url.startsWith(WHO + "/")) throw new Error("Invalid WhoSampled URL");
  const timeout = Math.min(config.CHROME_TIMEOUT * 1000, budget.deadline - Date.now());
  if (timeout <= 0) throw new Error("WhoSampled lookup timed out");
  const deadline = Date.now() + timeout;
  let response = await tab.goto(url, {
    waitUntil: "domcontentloaded",
    timeout,
    signal,
  });
  if (!response) throw new Error("No WhoSampled response");
  if (response.headers()["cf-mitigated"] === "challenge") {
    const message = "WhoSampled Cloudflare challenge (HTTP " + response.status() + ")";
    console.error(message);
    // Leave the page visible for inspection. A replacement document only
    // counts if the operator returns to the exact catalog URL we requested.
    while (!config.CHROME_HEADLESS && Date.now() < deadline && !tab.isClosed()) {
      response = await tab
        .waitForNavigation({
          // Updating history changes the URL without replacing the blocked document.
          ignoreSameDocumentNavigation: true,
          waitUntil: "domcontentloaded",
          timeout: Math.max(1, deadline - Date.now()),
          signal,
        })
        .catch(() => null);
      if (!response) break;
      if (response.headers()["cf-mitigated"] !== "challenge") {
        if (response.url() !== url) throw new Error("Unexpected WhoSampled navigation");
        break;
      }
    }
    if (!response || response.headers()["cf-mitigated"] === "challenge") throw new Error(message);
  }
  if (!tab.url().startsWith(WHO + "/")) throw new Error("Unexpected WhoSampled redirect");
  if (trackPage && [404, 410].includes(response.status())) return null;
  if (!response.ok()) throw new Error("WhoSampled lookup failed: HTTP " + response.status());
  const html = await tab.evaluate(() => {
    if (
      [...document.querySelectorAll('input[type="password"]')].some(
        (i) => i.getClientRects().length,
      )
    )
      return null;
    return (document.querySelector("main") || document.body).innerHTML;
  });
  if (html === null) throw new Error("WhoSampled sign-in required");
  const size = Buffer.byteLength(html);
  if (size > Math.min(budget.remaining, 8 * 1024 * 1024))
    throw new Error("WhoSampled capture limit reached");
  budget.remaining -= size;
  return require("node-html-parser").parse(html);
}

async function whosampled(track, getPage) {
  let url = track.whosampled_url;
  if (!url) {
    const search = await getPage(
      WHO + "/search/?" + new URLSearchParams({ q: track.artist + " " + track.title }),
    );
    // A login or error document can arrive with HTTP 200. Only a real
    // search page can establish that the catalog has no matching song.
    if (
      !search.querySelector(".topHit") &&
      !search
        .querySelectorAll("h1,h2")
        .some((h) => /search|results|^tracks$|top hit/i.test(text(h)))
    )
      throw new Error("Unrecognized WhoSampled search page");
    for (const row of search.querySelectorAll(".topHit,li,tr")) {
      const links = new Map();
      for (const a of row.querySelectorAll("a[href]"))
        if (text(a)) links.set(new URL(a.getAttribute("href"), WHO).href, text(a));
      for (const [href, title] of links) {
        if (!trackURL.test(href)) continue;
        const artist = links.get(new URL("../", href).href);
        if (artist && sameTrack(track, artist, title)) {
          url = href;
          break;
        }
      }
      if (url) break;
    }
    if (!url) return null;
    track.whosampled_url = url;
  }
  let page = await getPage(url, true);
  if (!page) return null;
  const heading = normalized(text(page.querySelector("h1")));
  if (![track.title, track.artist].every((field) => heading.includes(normalized(field))))
    throw new Error("Unrecognized WhoSampled track page");
  // The next heading may introduce covers or songs sampling this track.
  // Never spill into that table when the forward listing is incomplete.
  const sections = page.querySelectorAll("h2,h3,table");
  const index = sections.findIndex(
    (node) => node.tagName !== "TABLE" && /contains samples? of/i.test(text(node)),
  );
  if (index === -1) return [];
  const count = Number(text(sections[index]).match(/(\d+)\s*song/i)?.[1] || 0);
  let table = sections[index + 1];
  if (table?.tagName !== "TABLE") throw new Error("Missing WhoSampled listing");
  const samples = new Map(),
    visited = new Set();
  let listing = url + "samples/";
  while (table) {
    for (const credit of creditRows(table)) samples.set(credit.url, credit);
    if (samples.size >= count) break;
    if (visited.size) {
      const next = page.querySelector('a[rel="next"],.pagination a.next')?.getAttribute("href");
      if (!next) break;
      listing = new URL(next, listing).href;
    }
    if (visited.has(listing) || !listing.startsWith(url + "samples/")) break;
    visited.add(listing);
    page = await getPage(listing);
    table = page.querySelector("table.tdata");
  }
  if (samples.size < count)
    throw new Error("Incomplete WhoSampled listing (" + samples.size + " of " + count + ")");
  return [...samples.values()];
}

async function apple(track, get) {
  const query = track.apple_id
    ? "/lookup?" + new URLSearchParams({ id: track.apple_id, entity: "song" })
    : "/search?" +
      new URLSearchParams({
        term: track.artist + " " + track.title,
        entity: "song",
        limit: 10,
      });
  const { results } = await get("https://itunes.apple.com" + query);
  for (const song of results) {
    const {
      trackId,
      trackViewUrl,
      artistName,
      trackName,
      collectionName,
      trackTimeMillis,
      artworkUrl100,
    } = song;
    if (
      song.kind !== "song" ||
      !(String(trackId) === track.apple_id || sameTrack(track, artistName, trackName))
    )
      continue;
    const result = {
      trackId,
      trackViewUrl,
      artistName,
      trackName,
      collectionName,
      trackTimeMillis,
    };
    if (
      Number.isSafeInteger(trackId) &&
      artworkUrl100?.startsWith("https://") &&
      new URL(artworkUrl100).hostname.endsWith(".mzstatic.com")
    )
      result.artworkUrl100 = artworkUrl100;
    return result;
  }
  return null;
}

async function musicbrainz(track, get) {
  const inc = "?fmt=json&inc=recording-rels+artist-credits+url-rels+work-rels";
  if (track.isrc) {
    // One ISRC can resolve to unrelated recordings. Verify both artist
    // and title before using its credited relationships.
    const data = await get(MB + "/ws/2/isrc/" + encodeURIComponent(track.isrc) + inc).catch(
      (error) => {
        if (error.status !== 404) throw error;
      },
    );
    if (data) {
      const sources = sampleSources(track, data.recordings);
      if (sources !== null) return sources;
    }
  }
  const query =
    'artist:"' +
    track.artist.replaceAll('"', " ") +
    '" AND recording:"' +
    track.title.replaceAll('"', " ") +
    '"';
  const result = await get(
    MB + "/ws/2/recording?" + new URLSearchParams({ query, fmt: "json", limit: 10 }),
  );
  for (const r of result.recordings) {
    if (!sameTrack(track, r["artist-credit"][0].name, r.title)) continue;
    const data = await get(
      MB + "/ws/2/recording/" + encodeURIComponent(r.id) + inc + "+work-level-rels",
    );
    return sampleSources(track, [data]);
  }
  return null;
}

async function enrich(files, tab, dir, config, signal) {
  const matched = new Map(),
    last = new Map(),
    unavailable = new Map();
  const budget = {
    remaining: 32 * 1024 * 1024,
    deadline: Date.now() + config.WHOSAMPLED_TIMEOUT * 1000,
  };
  async function pace(origin, delay) {
    const wait = (last.get(origin) || 0) + delay - Date.now();
    if (wait > 0) await sleep(wait, undefined, { signal });
    signal.throwIfAborted();
    if (Date.now() >= budget.deadline) throw new Error("WhoSampled lookup timed out");
    last.set(origin, Date.now());
  }
  async function get(url, image = false) {
    // Keep the persona scoped to WhoSampled. Other catalogs get anonymous
    // requests with a shared byte budget and per-provider pacing.
    const origin = new URL(url).origin;
    if (unavailable.has(origin)) throw unavailable.get(origin);
    await pace(origin, origin === MB ? 1000 : 3000);
    const response = await fetch(url, {
      headers: {
        "User-Agent": "ArchiveBox/0.9 (+https://github.com/ArchiveBox/ArchiveBox)",
        Accept: image ? "image/*" : "application/json",
      },
      signal: AbortSignal.any([
        signal,
        AbortSignal.timeout(Math.max(1, budget.deadline - Date.now())),
      ]),
    });
    if (!response.ok) {
      const error = Object.assign(new Error("HTTP " + response.status), {
        status: response.status,
      });
      if ([403, 429, 503].includes(response.status)) unavailable.set(origin, error);
      await response.body?.cancel();
      throw error;
    }
    const chunks = [];
    let size = 0;
    for await (const chunk of response.body) {
      size += chunk.length;
      budget.remaining -= chunk.length;
      if (size > 8 * 1024 * 1024 || budget.remaining < 0) throw new Error("Capture limit reached");
      chunks.push(chunk);
    }
    const data = Buffer.concat(chunks);
    return image ? data : JSON.parse(data);
  }
  async function getPage(url, trackPage) {
    await pace(WHO, 1000);
    return catalogPage(tab, url, config, budget, signal, trackPage);
  }
  for (const file of files) {
    const candidates = file.tracks;
    file.tracks = [];
    for (const track of candidates) {
      const key = identity(track) + "\n" + (track.isrc || "");
      if (!matched.has(key)) {
        const song = await apple(track, get).catch(() => null);
        const candidate = song
          ? { ...track, artist: song.artistName, title: song.trackName }
          : { ...track };
        const relations = await musicbrainz(candidate, get).catch(() => null);
        // Let any incomplete WhoSampled lookup fail the whole snapshot.
        // No partial list should be mistaken for a complete set of credits.
        const samples = confirmedSamples(await whosampled(candidate, getPage), relations);
        const artwork = song?.artworkUrl100;
        if (artwork) delete song.artworkUrl100;
        if (samples.length && artwork) {
          const bytes = await get(artwork, true).catch(() => null);
          const ext = bytes?.subarray(0, 3).equals(Buffer.from([255, 216, 255]))
            ? "jpg"
            : bytes?.subarray(0, 4).equals(Buffer.from([137, 80, 78, 71]))
            ? "png"
            : bytes?.toString("ascii", 0, 4) === "RIFF" && bytes.toString("ascii", 8, 12) === "WEBP"
            ? "webp"
            : null;
          if (ext) {
            song.cover = "cover-" + song.trackId + "." + ext;
            writeFileAtomic(path.join(dir, song.cover), bytes);
          }
        }
        matched.set(key, {
          apple: song,
          whosampled_url: candidate.whosampled_url,
          samples,
        });
      }
      const credits = matched.get(key);
      if (!credits.samples.length) continue;
      const song = credits.apple;
      file.tracks.push({
        ...track,
        ...credits,
        album: song?.collectionName || track.album,
        cover: song?.cover,
        apple_url: song?.trackViewUrl,
        duration: (song?.trackTimeMillis || 0) / 1000,
      });
    }
  }
}

async function lookup(files, dir, config, signal) {
  const chrome = loadConfig(path.join(__dirname, "../chrome/config.json"));
  if (!config.CRAWL_DIR || chrome.CHROME_ISOLATION !== "crawl")
    throw new Error("WhoSampled requires a crawl browser");
  // The snapshot tab has closed by the time audio is ready. Use Chrome's
  // crawl connection and its existing persona for all tracks in this file.
  const {
    getBrowserCdpUrl,
    resolvePuppeteerModule,
    withConnectedBrowser,
  } = require("../chrome/chrome_utils.js");
  const cdpUrl = await getBrowserCdpUrl(path.join(config.CRAWL_DIR, "chrome"), {
    requireTargetId: false,
    timeoutMs: chrome.CHROME_TIMEOUT * 1000,
  });
  await withConnectedBrowser(
    {
      puppeteer: resolvePuppeteerModule(),
      cdpUrl,
      connectOptions: { defaultViewport: null },
    },
    async (browser) => {
      // A new window avoids inheriting a child recorder from another snapshot.
      // Only this target belongs to the hook, even if SIGTERM arrives while
      // the browser is still creating it.
      const tab = await browser.newPage({ type: "window", background: false });
      let closing;
      const close = () => (closing ??= tab.isClosed() ? Promise.resolve() : tab.close());
      const cancel = () => void close().catch(() => {});
      signal.addEventListener("abort", cancel, { once: true });
      try {
        signal.throwIfAborted();
        await tab.bringToFront();
        await enrich(files, tab, dir, { ...config, ...chrome }, signal);
      } finally {
        signal.removeEventListener("abort", cancel);
        await close();
      }
    },
  );
}

async function transferLink(tracks, key, signal) {
  // Send the credential only to the fixed endpoint, after the full list
  // is known. A failure later in a mix must never create a partial playlist.
  const entries = new Map();
  for (const track of tracks)
    for (const song of [track, ...track.samples]) {
      if (!entries.has(identity(song)))
        entries.set(identity(song), {
          artist: song.artist,
          name: song.title,
          isrc: song.isrc,
        });
    }
  const response = await fetch("https://api.tunemymusic.com/v2/api/share-music", {
    method: "POST",
    redirect: "error",
    headers: {
      Authorization: "Bearer " + key,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      playlists: [{ playlist_name: "ArchiveBox", tracks: [...entries.values()] }],
    }),
    signal: AbortSignal.any([signal, AbortSignal.timeout(15000)]),
  });
  if (!response.ok) throw new Error("HTTP " + response.status);
  return (await response.json()).data.shareLink;
}

async function main(signal) {
  const config = loadConfig();
  if (!config.WHOSAMPLED_ENABLED)
    return emitArchiveResultRecord("skipped", "WHOSAMPLED_ENABLED=False");
  const { url = "" } = parseArgs();
  const root = fs.realpathSync(config.SNAP_DIR || ".");
  const dir = path.join(root, "whosampled");
  fs.mkdirSync(dir, { recursive: true });
  if (fs.realpathSync(dir) !== dir) throw new Error("Invalid WhoSampled output directory");
  const output = path.join(dir, "whosampled.json");
  // A failed retry must not leave a successful manifest in the viewer.
  fs.rmSync(output, { force: true });
  let files = [];
  if (url.startsWith(WHO + "/sample/")) {
    const track = savedSample(root, url, dir);
    if (track) files.push({ tracks: [track] });
  } else {
    files = await recordings(root, config.FFPROBE_BINARY);
    signal.throwIfAborted();
    if (!files.some((item) => item.tracks.length))
      return emitArchiveResultRecord(
        "noresults",
        files.length ? "No identified recordings" : "No eligible audio",
      );
    await lookup(files, dir, config, signal);
  }
  signal.throwIfAborted();
  const tracks = files.flatMap((f) => f.tracks);
  if (!tracks.length) return emitArchiveResultRecord("noresults", "No samples found");
  const manifest = { files };
  if (config.TUNEMYMUSIC_API_KEY)
    manifest.tunemymusic = await transferLink(
      tracks,
      config.TUNEMYMUSIC_API_KEY,
      signal,
    ).catch((error) => ({ error: error.name }));
  signal.throwIfAborted();
  writeFileAtomic(output, JSON.stringify(manifest, null, 2));
  emitArchiveResultRecord("succeeded", "whosampled/whosampled.json");
}

module.exports = { sameTrack, sampleSources, confirmedSamples };
if (require.main === module) {
  const onShutdown = require("../base/daemon_lifecycle.js").captureShutdownSignals({
    keepAlive: false,
  });
  const controller = new AbortController();
  onShutdown(() => controller.abort(new Error("WhoSampled lookup cancelled")));
  main(controller.signal).catch((error) => {
    // Browser errors can contain private endpoints or signed redirect URLs.
    const message = controller.signal.aborted
      ? "WhoSampled lookup cancelled"
      : /WhoSampled/.test(error.message) && !error.message.includes("://")
      ? error.message
      : "WhoSampled lookup failed";
    console.error(message);
    emitArchiveResultRecord("failed", message);
    process.exitCode = 1;
  });
}
