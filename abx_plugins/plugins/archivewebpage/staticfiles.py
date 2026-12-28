"""Helpers for serving an in-browser WACZ/WARC full card.

The viewer is fully hermetic: every asset (``ui.js``, ``sw.js``, the embed
HTML, and the WACZ itself) is served from the snapshot host. We rely on the
``archivewebpage`` Chrome extension already being installed via the
chromewebstore provider — that extension ships pre-built ``ui.js`` and
``sw.js`` bundles (replayweb.page UI + wabac service worker) we can reuse.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import mimetypes
import os
import stat
from email.utils import formatdate
from functools import lru_cache
from importlib.metadata import version
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import SimpleNamespace

# Plugin install pins ``--name=archivewebpage`` in config.json, so the
# unpacked extension dir is always ``*__archivewebpage``.
_EXTENSION_NAME = "archivewebpage"
StaticAssetResponse = tuple[bytes, str, dict[str, str]]

# Mapping of URL tail under ``/_static/`` to filename inside the unpacked
# archivewebpage extension. The replayweb.page replay frame (intercepted by
# the registered service worker) is what the iframe actually loads; ``sw.js``
# and ``ui.js`` are the static assets it boots from.
_STATIC_ASSETS = {
    "sw.js": "sw.js",
    "sw-index.js": "sw.js",
    "ui.js": "ui.js",
}

# Static fallbacks for the two bootstrap iframes the replayweb.page SW
# normally synthesizes (see ``sw.js`` near "replay.html"/"record.html"). The
# iframe ``<replay-web-page>`` creates points at ``/_static/replay.html?...``
# *before* the SW has finished activating, so without these the first iframe
# fetch 404s and ui.js silently reloads the iframe up to twice (~200ms each)
# while waiting for the SW to claim its scope. Serving the same HTML the SW
# would synthesize makes the first iframe load succeed regardless of SW
# lifecycle state — once the SW is active it intercepts these paths itself
# and our handler is never reached.
_WACZ_STATIC_HTML = {
    "replay.html": (
        '<!doctype html>\n<html class="no-overflow">\n  <head>\n'
        "    <title>ReplayWeb.page</title>\n"
        '    <meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        '    <script src="./ui.js"></script>\n'
        "  </head>\n  <body>\n    <replay-app-main></replay-app-main>\n  </body>\n</html>\n"
    ),
    "record.html": (
        "<!doctype html>\n<html>\n  <head>\n"
        '    <meta charset="utf-8">\n'
        '    <script src="ui.js"></script>\n'
        "  </head>\n  <body>\n    <archive-web-page-app></archive-web-page-app>\n  </body>\n</html>\n"
    ),
}

_PLUGIN_DIR = Path(__file__).resolve().parent


@lru_cache(maxsize=1)
def _wacz_worker_body(body: bytes) -> bytes:
    # The official workers embed Wombat's Storage proxy. Archived apps
    # can remove Object.prototype.__proto__; use actual prototype lookup so
    # their hardening does not disable localStorage/sessionStorage in replay.
    # Fail visibly on a dependency change instead of editing an unknown bundle.
    # Replay can precede the next CrawlSetup, which upgrades the extension.
    # Both released workers have the same lookup, redirect and Storage call sites.
    if hashlib.sha256(body).hexdigest() not in {
        "47c5b047ad03953673230f8449e293a12797df32846ca708f5b2865560337ca7",  # 0.17.4
        "9df627537abb5cc6e4af55d38b963b6fa202729911b647a3d3ca830d8c72b166",  # 0.17.5
    }:
        raise RuntimeError(
            "ArchiveWeb.page replay storage fix requires a pinned 0.17.4 or 0.17.5 worker bundle",
        )
    for before, after in (
        # Wabac saves the fragment for playback but leaves it in loadUrl.
        # The archive only contains the HTTP request (e.g. video.mp4, not
        # video.mp4#t=0.001). Keep any separate lookup prefix and query.
        (
            b"this.hash=this.url.slice(g),this.url=this.url.substring(0,g)",
            b'this.hash=this.url.slice(g),this.url=this.url.substring(0,g),this.loadUrl=this.loadUrl.split("#",1)[0]',
        ),
        # Wabac redirects to the selected WACZ record after looking it up.
        # Keep its milliseconds (QH), because truncating to seconds (ap) can
        # select an earlier Chrome HTTPS upgrade instead of the final page.
        (
            b"r=(0,M.ap)(l.date.toISOString()),c=t,s=l",
            b"r=(0,M.QH)(l.date.toISOString()),c=t,s=l",
        ),
        (
            b"var proto = target.__proto__;",
            b"var proto = Object.getPrototypeOf(target);",
        ),
        (
            b"(proto.__proto__ && proto.__proto__.hasOwnProperty(prop))",
            b"(Object.getPrototypeOf(proto) && Object.getPrototypeOf(proto).hasOwnProperty(prop))",
        ),
        (
            b"if (target.__proto__.hasOwnProperty(prop))",
            b"if (Object.getPrototypeOf(target).hasOwnProperty(prop))",
        ),
    ):
        if body.count(before) != 1:
            raise RuntimeError(
                "ArchiveWeb.page replay storage fix does not match the pinned worker bundle",
            )
        body = body.replace(before, after)
    return body


def find_extension_dir(config) -> Path | None:
    """Resolve the unpacked archivewebpage chrome extension on disk."""
    ext_root = (
        Path(config.ABXPKG_LIB_DIR).expanduser() / "chromewebstore" / "extensions"
    )
    for child in ext_root.glob(f"*__{_EXTENSION_NAME}"):
        return child
    return None


def serve_static_asset(rel_path: str, config) -> StaticAssetResponse | None:
    """Serve ``/_static/{sw,ui}.js`` from the locally installed extension."""
    if rel_path == "_static":
        asset = ""
    elif rel_path.startswith("_static/"):
        asset = rel_path[len("_static/") :]
    else:
        asset = rel_path

    static_html = _WACZ_STATIC_HTML.get(asset)
    if static_html is not None:
        return (
            static_html.encode("utf-8"),
            "text/html; charset=utf-8",
            {"Cache-Control": "public, max-age=31536000, immutable"},
        )

    target = _STATIC_ASSETS.get(asset)
    if target is None:
        return None
    ext_dir = find_extension_dir(config)
    if ext_dir is None:
        return None
    file_path = ext_dir / target
    if not file_path.is_file():
        return None

    body = file_path.read_bytes()
    modified = file_path.stat().st_mtime
    if target == "sw.js":
        index_path = _PLUGIN_DIR / "wacz_index.js"
        body = _wacz_worker_body(body) + b"\n" + index_path.read_bytes()
        # The worker synthesizes document responses outside the HTTP server.
        # Apply the host's replay policy there too, before activating it.
        if getattr(config, "SHOULD_NEUTER_RISKY_REPLAY", False):
            policy = _PLUGIN_DIR / "wacz_nojs.js"
            body += b"\n" + policy.read_bytes()
            modified = max(modified, policy.stat().st_mtime)
        # The installed extension can stay unchanged when our served worker
        # changes. Its HTTP validator must include the transformation sources.
        modified = max(
            modified,
            index_path.stat().st_mtime,
            Path(__file__).stat().st_mtime,
        )
    content_type = (
        "application/javascript; charset=utf-8"
        if file_path.suffix == ".js"
        else mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
    )
    headers = {
        "Cache-Control": "public, max-age=31536000, immutable",
        "Last-Modified": formatdate(modified, usegmt=True),
    }
    if file_path.name == "sw.js":
        # Only isolated full replay owns the entire snapshot host. Keep
        # the shared origin's worker inside the installed viewer directory.
        headers["Service-Worker-Allowed"] = (
            "./" if getattr(config, "SHOULD_NEUTER_RISKY_REPLAY", False) else "/"
        )
        headers["Cache-Control"] = "public, no-cache"
    return body, content_type, headers


def serve_static_asset_response(rel_path: str, config, response_factory):
    """Build a framework response for an archivewebpage /_static/* viewer asset."""
    static_asset = serve_static_asset(rel_path, config)
    if static_asset is None:
        return None

    body, content_type, headers = static_asset
    response = response_factory(body, content_type=content_type)
    for key, value in headers.items():
        response.headers[key] = value
    response = _add_wacz_resource_fallbacks(response)
    if "text/html" not in content_type:
        # The final worker includes local repairs absent from the installed
        # bundle. Validate these exact bytes without downloading them again.
        # The host may still transform HTML bootstrap documents afterward.
        response.headers["ETag"] = f'"{hashlib.sha256(response.content).hexdigest()}"'
    return response


# ReplayWeb.page registers its installed script again from the embed. Keep its
# URL and scope stable while distinguishing worker requests from arbitrary queries.
INSTALLED_STATIC_ASSET_ROUTES = (
    ("_static/ui.js", b""),
    ("_static/sw-index.js", b"serveIndex=1"),
)


def _prepared_asset_directory(lib_dir):
    return Path(lib_dir) / "cache" / "archivewebpage" / "_static"


@lru_cache(maxsize=1)
def _prepared_asset_version():
    return version("abx-plugins")


def _installed_asset_generation(lib_dir):
    lib_dir = Path(lib_dir).resolve()
    extension = find_extension_dir(SimpleNamespace(ABXPKG_LIB_DIR=lib_dir))
    if extension is None:
        return None
    try:
        # The optimized bytes must come from the installed extension,
        # never from links to files in a user's saved capture.
        if extension.resolve(strict=True) != extension:
            return None
        files = [extension / name for name in ("ui.js", "sw.js")]
        stamps = [entry.stat(follow_symlinks=False) for entry in files]
        if any(not stat.S_ISREG(info.st_mode) for info in stamps):
            return None
        return [
            _prepared_asset_version(),
            [[info.st_size, info.st_mtime_ns] for info in stamps],
        ]
    except OSError:
        return None


def prepare_installed_static_assets(config, response_factory, *, max_asset_bytes):
    """Prepare reusable local files after the ArchiveWeb.page binary is installed."""
    from abx_plugins.plugins.base.utils import write_text_atomic

    lib_dir = Path(config["ABXPKG_LIB_DIR"]).resolve()
    generation = _installed_asset_generation(lib_dir)
    if generation is None:
        return
    directory = _prepared_asset_directory(lib_dir)
    directory.mkdir(parents=True, exist_ok=True)
    if directory.resolve(strict=True) != directory:
        return
    metadata_path = directory / "assets.json"
    existing = _read_asset_metadata(lib_dir)
    if existing and all(
        record["size"] <= max_asset_bytes and (directory / record["filename"]).is_file()
        for record in existing["assets"].values()
    ):
        return
    assets = {}
    for path, _ in INSTALLED_STATIC_ASSET_ROUTES:
        response = serve_static_asset_response(
            path,
            SimpleNamespace(ABXPKG_LIB_DIR=lib_dir),
            response_factory,
        )
        if response is None:
            return
        compressed = gzip.compress(response.content, compresslevel=6, mtime=0)
        if len(compressed) > max_asset_bytes:
            continue
        # Identity and gzip are different representations. A content-named file
        # also lets an in-flight response finish while a new install publishes.
        validator = hashlib.sha256(compressed).hexdigest()
        filename = f"{validator}.js.gz"
        final = directory / filename
        if not final.is_file():
            with NamedTemporaryFile(dir=directory, delete=False) as temporary:
                try:
                    temporary.write(compressed)
                    temporary.flush()
                    os.fchmod(temporary.fileno(), 0o644)
                    Path(temporary.name).replace(final)
                finally:
                    Path(temporary.name).unlink(missing_ok=True)
        headers = dict(response.headers)
        headers.update(
            {
                "ETag": f'"{validator}"',
                "Content-Encoding": "gzip",
                "Vary": "Accept-Encoding",
            },
        )
        assets[path] = {
            "filename": filename,
            "size": len(compressed),
            "headers": headers,
        }
    if generation == _installed_asset_generation(lib_dir):
        write_text_atomic(
            metadata_path,
            json.dumps({"generation": generation, "assets": assets}),
        )


def _read_asset_metadata(lib_dir):
    try:
        with (_prepared_asset_directory(lib_dir) / "assets.json").open("rb") as source:
            raw = source.read(4097)
        if len(raw) > 4096:
            return None
        metadata = json.loads(raw)
        if metadata["generation"] == _installed_asset_generation(lib_dir):
            return metadata
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def installed_static_asset(config, path):
    """Describe one already-prepared representation without loading its body."""
    lib_dir = config.ABXPKG_LIB_DIR
    metadata = _read_asset_metadata(lib_dir)
    if metadata and (record := metadata["assets"].get(path)):
        return _prepared_asset_directory(lib_dir) / record["filename"], record[
            "headers"
        ]


def _add_wacz_resource_fallbacks(response):
    """Repair failed image/GET API lookups using only the same local WACZ.

    The worker adapter preserves successful responses and captured bytes.
    """
    if (
        response.status_code != 200
        or response.streaming
        or not response.has_header("Service-Worker-Allowed")
        or "javascript" not in response.get("Content-Type", "")
    ):
        return response
    script = rb"""
;(() => {
  try {
    const replay = self.sw;
    if (!replay || typeof replay.handleFetch !== "function" ||
        typeof replay.getResponseFor !== "function" || !replay.collections ||
        replay.proxyOriginMode || replay.topFramePassthrough || replay.__abxArchiveFallbacks) return;
    const original = replay.handleFetch;
    const documents = new Map();
    const decode = value => value.replace(/&(?:amp|quot|apos|lt|gt|#\d+|#x[\da-f]+);/gi, entity => {
      const named = {"&amp;":"&", "&quot;":'"', "&apos;":"'", "&lt;":"<", "&gt;":">"};
      return named[entity.toLowerCase()] || String.fromCodePoint(
        entity[2].toLowerCase() === "x" ? parseInt(entity.slice(3), 16) : parseInt(entity.slice(2), 10));
    });
    const attributes = tag => {
      const attrs = {};
      for (const m of tag.matchAll(/([^\s=/>]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))/g)) {
        attrs[m[1].toLowerCase()] = decode(m[2] ?? m[3] ?? m[4]);
      }
      return attrs;
    };
    const sourceSet = value => {
      // URLs may contain commas (e.g. image-CDN transforms). Like HTML's
      // srcset tokenizer, consume a URL through whitespace, then descriptors.
      const urls = [];
      let rest = value || "";
      while (rest && urls.length < 64) {
        rest = rest.replace(/^[\s,]+/, "");
        const token = rest.match(/^\S+/)?.[0];
        if (!token) break;
        urls.push(token.replace(/,+$/, ""));
        rest = rest.slice(token.length);
        if (!token.endsWith(",")) rest = rest.replace(/^[^,]*(?:,|$)/, "");
      }
      return urls;
    };
    const splitReplay = (url, prefix) => {
      if (!url.startsWith(prefix)) return null;
      return url.slice(prefix.length).match(/^((?::[^/]+\/)?\d{0,17})(?:[a-z]+_)?\/((?:https?:)?\/\/.+)$/);
    };
    replay.handleFetch = async function(event) {
      // Never catch/retry the original operation: preserve its normal behavior.
      const response = await original.call(this, event);
      const request = event.request;
      if (response.status !== 404 || request.method !== "GET" ||
          !["image", ""].includes(request.destination)) return response;
      let expired = false, timer;
      try {
        const repair = async () => {
          if (!request.url.startsWith(this.replayPrefix)) return response;
          const name = this.collections.root || request.url.slice(this.replayPrefix.length).split("/", 1)[0];
          const collection = await this.collections.getColl(name);
          // Do not operate on live/proxy collections or remote source archives.
          // lookupUrl is the archive index API, absent on the live proxy store.
          if (!collection || typeof collection.store?.lookupUrl !== "function" || collection.liveRedirectOnNotFound ||
              new URL(collection.config.sourceUrl).origin !== self.location.origin) return response;
          const missing = splitReplay(request.url, collection.prefix);
          const referring = splitReplay(request.referrer, collection.prefix);
          if (!missing || !referring) return response;
          const archiveURL = url => collection.prefix + referring[1] + "id_/" + url;
          const read = url => this.getResponseFor(new Request(archiveURL(url), {
            credentials: "same-origin", redirect: "manual", signal: request.signal,
          }), event);
          if (request.destination !== "image") {
            const api = missing[2].match(/^https:\/\/api\.(x|twitter)\.com(\/graphql\/[\w-]+\/\w+)(\?.*)?$/);
            if (!api || new URL(referring[2]).origin !== `https://${api[1]}.com`) return response;
            const url = `https://${api[1]}.com/i/api${api[2]}${api[3] || ""}`;
            const alternative = await read(url);
            // Reading loads the relevant WACZ index block. Require an exact
            // indexed URL too: upstream fuzzy matching must not substitute a
            // different GraphQL query, operation, or authenticated response.
            const indexed = await collection.store.lookupUrl(url, 0);
            if (expired || !indexed || indexed.url !== url || alternative.status !== 200 ||
                !alternative.headers.get("content-type")?.includes("application/json")) return response;
            const headers = new Headers(alternative.headers);
            headers.set("X-ArchiveBox-API-Alias", url);
            headers.set("Cache-Control", "no-store");
            return new Response(alternative.body, {status:200, headers});
          }
          const key = archiveURL(referring[2]);
          if (!documents.has(key)) {
            // Cache only candidate metadata, never whole HTML or image bodies.
            // Both entry count and HTML reads are bounded; WACZ range loading
            // remains the upstream replay engine's responsibility.
            if (documents.size >= 16) documents.delete(documents.keys().next().value);
            documents.set(key, (async () => {
              const html = await read(referring[2]);
              if (html.status !== 200 || !html.headers.get("content-type")?.includes("text/html")) return [];
              const reader = html.body.getReader(), decoder = new TextDecoder();
              let text = "", size = 0;
              try {
                while (true) {
                  const chunk = await reader.read();
                  if (chunk.done) break;
                  size += chunk.value.byteLength;
                  if (expired || size > 2 * 1024 * 1024) return [];
                  text += decoder.decode(chunk.value, {stream:true});
                }
                text += decoder.decode();
              } finally {await reader.cancel().catch(() => {});}
              // Ignore tag-shaped strings in scripts/comments. Parsing is
              // intentionally conservative; an odd/malformed page stays broken
              // instead of acquiring an unrelated "similar looking" image.
              text = text.replace(/<!--[\s\S]*?-->|<(script|style)\b[^>]*>[\s\S]*?<\/\1\s*>/gi, "");
              const groups = [];
              let base = referring[2], picture = null;
              const absolute = value => {
                try {
                  const url = new URL(value, base);
                  if (!/^https?:$/.test(url.protocol) || url.username || url.password) return null;
                  url.hash = "";
                  return url.href;
                } catch {return null;}
              };
              for (const token of text.matchAll(/<\/?(?:base|picture|source|img)\b(?:"[^"]*"|'[^']*'|[^'">])*>/gi)) {
                const tag = token[0], attrs = attributes(tag);
                if (/^<base\b/i.test(tag)) {if (attrs.href) base = absolute(attrs.href) || base; continue;}
                if (/^<picture\b/i.test(tag)) {picture = []; continue;}
                if (/^<\/picture\b/i.test(tag)) {picture = null; continue;}
                const urls = [...new Set([attrs.src, ...sourceSet(attrs.srcset)].filter(Boolean).map(absolute).filter(Boolean))];
                if (/^<source\b/i.test(tag)) {if (picture) picture.push(...urls); continue;}
                if (!attrs.srcset && !picture?.length) continue;
                groups.push([...new Set([...urls, ...(picture || [])])].slice(0, 64));
                if (groups.length >= 512) break;
              }
              return groups;
            })());
          }
          const groups = await documents.get(key);
          const failed = new URL(missing[2], referring[2]); failed.hash = "";
          const candidates = groups.find(group => group.includes(failed.href));
          if (!candidates) return response;
          // Prefer the img's explicit src, then alternatives in declaration
          // order. Limit extra archive lookups, and never follow redirects.
          for (const url of candidates.filter(url => url !== failed.href).slice(0, 6)) {
            if (expired) break;
            const alternative = await read(url);
            if (alternative.status !== 200 || !alternative.headers.get("content-type")?.startsWith("image/")) continue;
            if (expired) break;
            const headers = new Headers(alternative.headers);
            headers.set("X-ArchiveBox-Image-Fallback", url);
            headers.set("Cache-Control", "no-store");
            return new Response(alternative.body, {status:200, headers});
          }
          return response;
        };
        return await Promise.race([
          repair().catch(() => response),
          new Promise(resolve => {timer = setTimeout(() => {expired = true; resolve(response);}, 1500);}),
        ]);
      } catch {return response;}
      finally {expired = true; clearTimeout(timer);}
    };
    replay.__abxArchiveFallbacks = true;
  } catch { /* Optional repair must never prevent the worker from starting. */ }
})();
"""
    try:
        body = response.content
        if b"self.sw=" not in body or b"__abxArchiveFallbacks" in body:
            return response
        response.content = body + script
        # Upstream headers describe the unmodified worker. Revalidate this
        # generated asset so existing captures can receive the repair too.
        for header in ("ETag", "Last-Modified", "Content-Length"):
            if response.has_header(header):
                del response[header]
        response["Cache-Control"] = "no-cache"
    except Exception:
        pass
    return response
