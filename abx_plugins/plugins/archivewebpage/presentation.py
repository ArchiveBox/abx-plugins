"""Helpers for serving an in-browser WACZ/WARC replay viewer.

The viewer is fully hermetic: every asset (``ui.js``, ``sw.js``, the embed
HTML, and the WACZ itself) is served from the snapshot host. We rely on the
``archivewebpage`` Chrome extension already being installed via the
chromewebstore provider — that extension ships pre-built ``ui.js`` and
``sw.js`` bundles (replayweb.page UI + wabac service worker) we can reuse.
"""

from __future__ import annotations

import json
import base64
import gzip
import hashlib
import mimetypes
import os
import stat
import struct
from email.utils import formatdate
from functools import lru_cache
from importlib.metadata import version
from html import escape as html_escape
from os import stat_result
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import zipfile
from pathlib import Path

# Plugin install pins ``--name=archivewebpage`` in config.json, so the
# unpacked extension dir is always ``*__archivewebpage``.
_EXTENSION_NAME = "archivewebpage"
ReplayAssetResponse = tuple[bytes, str, dict[str, str]]

# Mapping of URL tail under ``/replay/`` to filename inside the unpacked
# archivewebpage extension. The replayweb.page replay frame (intercepted by
# the registered service worker) is what the iframe actually loads; ``sw.js``
# and ``ui.js`` are the static assets it boots from.
_REPLAY_ASSETS = {
    "sw.js": "sw.js",
    "sw-index.js": "sw.js",
    "ui.js": "ui.js",
}

# Static fallbacks for the two bootstrap iframes the replayweb.page SW
# normally synthesizes (see ``sw.js`` near "replay.html"/"record.html"). The
# iframe ``<replay-web-page>`` creates points at ``/replay/replay.html?...``
# *before* the SW has finished activating, so without these the first iframe
# fetch 404s and ui.js silently reloads the iframe up to twice (~200ms each)
# while waiting for the SW to claim its scope. Serving the same HTML the SW
# would synthesize makes the first iframe load succeed regardless of SW
# lifecycle state — once the SW is active it intercepts these paths itself
# and our handler is never reached.
_REPLAY_STATIC_HTML = {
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
def _replay_worker_body(body: bytes) -> bytes:
    # The official 0.17.3 worker embeds Wombat's Storage proxy. Archived apps
    # can remove Object.prototype.__proto__; use actual prototype lookup so
    # their hardening does not disable localStorage/sessionStorage in replay.
    # Fail visibly on a dependency change instead of editing an unknown bundle.
    if (
        hashlib.sha256(body).hexdigest()
        != "68742eaa7d06925e8cad7619c1349f239bdf93371a14725d6b16f60f752b3c04"
    ):
        raise RuntimeError(
            "ArchiveWeb.page replay storage fix requires the pinned 0.17.3 worker bundle",
        )
    for before, after in (
        # Wabac redirects to the selected WACZ record after looking it up.
        # Keep its milliseconds (QH), because truncating to seconds (ap) can
        # select an earlier Chrome HTTPS upgrade instead of the final page.
        (
            b"r=(0,M.ap)(l.date.toISOString()),c=t,o=l",
            b"r=(0,M.QH)(l.date.toISOString()),c=t,o=l",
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


def is_replay_target(filename_or_path: str) -> bool:
    """Return True for a path the plugin renders an embedded replay for."""
    name = filename_or_path.lower()
    return name.endswith((".wacz", ".warc", ".warc.gz"))


def find_extension_dir(config) -> Path | None:
    """Resolve the unpacked archivewebpage chrome extension on disk."""
    ext_root = (
        Path(config.ABXPKG_LIB_DIR).expanduser() / "chromewebstore" / "extensions"
    )
    for child in ext_root.glob(f"*__{_EXTENSION_NAME}"):
        return child
    return None


def serve_replay_asset(rel_path: str, config) -> ReplayAssetResponse | None:
    """Serve ``/replay/{sw,ui}.js`` from the locally installed extension."""
    if rel_path == "replay":
        asset = ""
    elif rel_path.startswith("replay/"):
        asset = rel_path[len("replay/") :]
    else:
        asset = rel_path

    static_html = _REPLAY_STATIC_HTML.get(asset)
    if static_html is not None:
        return (
            static_html.encode("utf-8"),
            "text/html; charset=utf-8",
            {"Cache-Control": "public, max-age=31536000, immutable"},
        )

    target = _REPLAY_ASSETS.get(asset)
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
        index_path = _PLUGIN_DIR / "replay_index.js"
        body = _replay_worker_body(body) + b"\n" + index_path.read_bytes()
        # The worker synthesizes document responses outside the HTTP server.
        # Apply the host's replay policy there too, before activating it.
        if getattr(config, "SHOULD_NEUTER_RISKY_REPLAY", False):
            policy = _PLUGIN_DIR / "replay_nojs.js"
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


def serve_replay_asset_response(rel_path: str, config, response_factory):
    """Build a framework response for an archivewebpage /replay/* viewer asset."""
    replay_asset = serve_replay_asset(rel_path, config)
    if replay_asset is None:
        return None

    body, content_type, headers = replay_asset
    response = response_factory(body, content_type=content_type)
    for key, value in headers.items():
        response.headers[key] = value
    response = _add_replay_archive_fallbacks(response)
    if "text/html" not in content_type:
        # The final worker includes local repairs absent from the installed
        # bundle. Validate these exact bytes without downloading them again.
        # The host may still transform HTML bootstrap documents afterward.
        response.headers["ETag"] = f'"{hashlib.sha256(response.content).hexdigest()}"'
    return response


# ReplayWeb.page registers its installed script again from the embed. Keep its
# URL and scope stable while distinguishing worker requests from arbitrary queries.
INSTALLED_REPLAY_ASSET_ROUTES = (
    ("replay/ui.js", b""),
    ("replay/sw-index.js", b"serveIndex=1"),
)


def _prepared_replay_directory(lib_dir):
    return Path(lib_dir) / "cache" / "archivewebpage" / "replay"


@lru_cache(maxsize=1)
def _prepared_replay_version():
    return version("abx-plugins")


def _installed_replay_generation(lib_dir):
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
            _prepared_replay_version(),
            [[info.st_size, info.st_mtime_ns] for info in stamps],
        ]
    except OSError:
        return None


def prepare_installed_replay_assets(config, response_factory, *, max_asset_bytes):
    """Prepare reusable local files after the ArchiveWeb.page binary is installed."""
    from abx_plugins.plugins.base.utils import write_text_atomic

    lib_dir = Path(config["ABXPKG_LIB_DIR"]).resolve()
    generation = _installed_replay_generation(lib_dir)
    if generation is None:
        return
    directory = _prepared_replay_directory(lib_dir)
    directory.mkdir(parents=True, exist_ok=True)
    if directory.resolve(strict=True) != directory:
        return
    metadata_path = directory / "assets.json"
    existing = _read_installed_replay_metadata(lib_dir)
    if existing and all(
        record["size"] <= max_asset_bytes and (directory / record["filename"]).is_file()
        for record in existing["assets"].values()
    ):
        return
    assets = {}
    for path, _ in INSTALLED_REPLAY_ASSET_ROUTES:
        response = serve_replay_asset_response(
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
    if generation == _installed_replay_generation(lib_dir):
        write_text_atomic(
            metadata_path,
            json.dumps({"generation": generation, "assets": assets}),
        )


def _read_installed_replay_metadata(lib_dir):
    try:
        with (_prepared_replay_directory(lib_dir) / "assets.json").open("rb") as source:
            raw = source.read(4097)
        if len(raw) > 4096:
            return None
        metadata = json.loads(raw)
        if metadata["generation"] == _installed_replay_generation(lib_dir):
            return metadata
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def installed_replay_asset(config, path):
    """Describe one already-prepared representation without loading its body."""
    lib_dir = config.ABXPKG_LIB_DIR
    metadata = _read_installed_replay_metadata(lib_dir)
    if metadata and (record := metadata["assets"].get(path)):
        return _prepared_replay_directory(lib_dir) / record["filename"], record[
            "headers"
        ]


def _page_request_url(url: str) -> str:
    """Drop the recorder's ``__wb_method=POST&<body>`` suffix from a page URL."""
    for marker in ("?__wb_method=", "&__wb_method="):
        if marker in url:
            return url.split(marker, 1)[0]
    return url


def _first_archived_url(wacz_path: Path, preferred_url: str = "") -> str:
    """Prefer the latest capture of the requested page, otherwise the first page.

    The snapshot's ``Snapshot.url`` is the URL the user *asked* to archive,
    but the WACZ records whatever URL the browser actually navigated to (e.g.
    the final URL after redirects). replayweb.page's ``url=`` param has to
    match a recorded page. Page index order is not navigation order: an
    incidental page can appear before the requested page.

    Optional Chrome navigation metadata identifies the final redirected page.
    Ignore missing, malformed, unrelated, or unrecorded navigation metadata.

    One URL can be recorded more than once: a bot-check interstitial is the
    first GET of it, and the page that cleared it may be a later form POST back
    to it (listed with a ``__wb_method=POST`` suffix). Replay the latest capture,
    the document the browser settled on.
    """
    preferred_urls = [preferred_url]
    # Navigation records the settled document before later scrolling can visit
    # unrelated pages. Use it only for this capture and only if the WACZ has it.
    try:
        navigation = json.loads(
            (wacz_path.parent.parent / "chrome/navigation.json").read_text(),
        )
        if (
            isinstance(navigation, dict)
            and navigation.get("url") == preferred_url
            and isinstance(navigation.get("finalUrl"), str)
        ):
            preferred_urls.insert(0, navigation["finalUrl"])
    except (OSError, ValueError):
        pass
    first_url = ""
    latest = {}
    try:
        with zipfile.ZipFile(wacz_path) as zf:
            for name in ("pages/pages.jsonl", "pages/extraPages.jsonl"):
                try:
                    member = zf.open(name)
                except KeyError:
                    continue
                member_first = ""
                member_latest = {}
                # Stream bytes so only LF splits records, never Unicode separators in page text.
                with member:
                    for raw_line in member:
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line or not line.startswith("{"):
                            continue
                        try:
                            record = json.loads(line)
                        except ValueError:
                            continue
                        if record.get("format") == "json-pages-1.0":
                            continue  # header row, not a real page entry
                        url = record.get("url")
                        if url:
                            request_url = _page_request_url(url)
                            if request_url in preferred_urls:
                                ts = str(record.get("ts") or "")
                                if (
                                    request_url not in member_latest
                                    or ts >= member_latest[request_url][0]
                                ):
                                    member_latest[request_url] = (ts, url)
                            if not member_first:
                                member_first = url
                # Match ZipFile.read(): do not use any row until the whole member passes CRC.
                first_url = first_url or member_first
                for request_url, candidate in member_latest.items():
                    if (
                        request_url not in latest
                        or candidate[0] >= latest[request_url][0]
                    ):
                        latest[request_url] = candidate
    except (zipfile.BadZipFile, OSError):
        pass
    return next((latest[url][1] for url in preferred_urls if url in latest), first_url)


def _replay_file_version(file_stat: stat_result) -> str:
    # Replacing a file can preserve its size and mtime and land in the same
    # filesystem clock tick, so timestamps alone do not identify the file.
    return (
        f"{file_stat.st_mtime_ns}-{file_stat.st_ctime_ns}-{file_stat.st_size}-"
        f"{file_stat.st_dev}-{file_stat.st_ino}"
    )


def _replay_index(wacz_path: Path) -> dict:
    """Inline bounded ZIP headers and indexes, never archived response bytes.

    Wabac normally fetches these small ranges sequentially over the network.
    Supplying the exact compressed index bytes with the viewer preserves its
    ZIP parser/hash verification and leaves WARC response reads on demand.
    """
    limit = 512 * 1024
    try:
        before = wacz_path.stat()
        ranges = []
        with zipfile.ZipFile(wacz_path) as archive, wacz_path.open("rb") as source:
            for entry in archive.infolist():
                if limit < 30:
                    break  # No local header fits; do not read the remaining entries.
                is_index = entry.filename in {
                    "datapackage.json",
                    "datapackage-digest.json",
                } or entry.filename.startswith(("pages/", "indexes/"))
                # A remote seek can fetch a whole VFS chunk just to read this
                # 30-byte header. WARC members are not needed to bootstrap the
                # viewer: the central directory locates them and wabac reads
                # their local headers on demand with the response payload.
                if not is_index:
                    continue
                source.seek(entry.header_offset)
                header = source.read(30)
                if len(header) != 30 or header[:4] != b"PK\x03\x04":
                    return {}
                name_size, extra_size = struct.unpack_from("<HH", header, 26)
                length = 30 + name_size + extra_size
                if length + entry.compress_size <= limit:
                    length += entry.compress_size
                if length > limit:
                    break
                source.seek(entry.header_offset)
                data = source.read(length)
                ranges.append(
                    [entry.header_offset, base64.b64encode(data).decode("ascii")],
                )
                limit -= length
            directory_size = before.st_size - archive.start_dir
            if 0 < directory_size <= limit:
                source.seek(archive.start_dir)
                # Reject growth below without first reading an unbounded append.
                ranges.append(
                    [
                        archive.start_dir,
                        base64.b64encode(source.read(directory_size)).decode("ascii"),
                    ],
                )
        version = _replay_file_version(before)
        if version != _replay_file_version(wacz_path.stat()):
            return {}
        return {
            "size": before.st_size,
            "version": version,
            "ranges": ranges,
        }
    except (OSError, ValueError, zipfile.BadZipFile):
        return {}


@lru_cache(maxsize=32)
def _hashed_replay_metadata(
    source_path: Path,
    source_revision: str,
    fallback_url: str,
    source_version: str,
    navigation_version: str | None,
) -> tuple[str, dict]:
    """Reuse metadata while the archive, navigation, and hash generation match."""
    archived_url = _first_archived_url(source_path, fallback_url)
    replay_index = _replay_index(source_path)
    # Page selection and ZIP inspection must describe the same file version,
    # including a replacement between the initial stat and either ZIP read.
    # Exceptions leave no LRU entry, so transient failures can recover even
    # when the next viewer sees the same file identity.
    if not replay_index or replay_index["version"] != source_version:
        raise OSError("WACZ metadata is unavailable or changed during replay")
    try:
        navigation = (source_path.parent.parent / "chrome/navigation.json").stat()
        current_navigation = _replay_file_version(navigation)
    except OSError:
        current_navigation = None
    if current_navigation != navigation_version:
        raise OSError("Navigation metadata changed during replay")
    return archived_url, replay_index


def render_replay_html(
    filename: str,
    output_path: str,
    source_path: Path | None = None,
    fallback_url: str = "",
    *,
    replay_base: str = "/replay/",
    source_revision: str = "",
) -> str:
    """Render the plugin's private replay template for a saved WACZ.

    ``templates/full.html`` owns the replay document. This response hook limits
    it to replay archives and supplies the inspected page URL and replay asset
    base. Other outputs from the plugin, such as ``recording.json``, continue
    through their ordinary MIME-specific renderer.

    Prefer the recorded final navigation for ``fallback_url``, then that URL,
    over incidental pages in the WACZ. Otherwise use the first archived URL.
    Falls back to
    ``fallback_url`` (typically ``Snapshot.url``) if the WACZ has no readable
    pages index.
    """
    archived_url = ""
    replay_index = {}
    if source_path is not None and source_path.suffix.lower() == ".wacz":
        try:
            current = source_path.stat()
            try:
                navigation = (
                    source_path.parent.parent / "chrome/navigation.json"
                ).stat()
                navigation_version = _replay_file_version(navigation)
            except OSError:
                navigation_version = None
            # The ZIP stat also versions captures without a hashes result.
            # Warm viewers only stat these files instead of reopening a remote
            # ZIP and scanning its page/index members on every navigation.
            archived_url, replay_index = _hashed_replay_metadata(
                source_path,
                source_revision,
                fallback_url,
                _replay_file_version(current),
                navigation_version,
            )
        except OSError:
            pass
    if not archived_url:
        archived_url = fallback_url or ""

    # A completed ZIP has its own version even when the optional hashes plugin
    # is disabled. Reuse wabac's payload cache for that version; checking the
    # stat above still detects replacement on every viewer load, including
    # manual edits which did not regenerate a completed hashes result.
    replay_revision = "-".join(
        filter(None, (source_revision, replay_index.get("version", ""))),
    )
    if filename.lower().endswith(".wacz") and not replay_index.get("version"):
        # An incomplete replacement must not reopen an older hash-only browser
        # collection. A saved hashes row cannot validate an unreadable ZIP.
        replay_revision = ""
    if replay_index and source_revision:
        # The worker can fetch its very first range from another replica.
        # Pin the served ETag without modifying the cached ZIP metadata.
        replay_index = {**replay_index, "etag": f'"{source_revision}"'}
    if replay_revision:
        # A distinct collection enables payload caching for viewers previously
        # opened with noCache. Replacing the archive also creates a new identity.
        source = urlsplit(output_path)
        query = dict(parse_qsl(source.query))
        query["replay-cache"] = replay_revision
        output_path = urlunsplit(source._replace(query=urlencode(query)))
    archived_url_attr = (
        f'url="{html_escape(archived_url, quote=True)}"' if archived_url else ""
    )
    return (
        (_PLUGIN_DIR / "templates" / "full.html")
        .read_text(encoding="utf-8")
        .replace(
            '{% if archived_url %}url="{{ archived_url }}"{% endif %}',
            archived_url_attr,
        )
        .replace("{{ output_path_raw }}", html_escape(filename, quote=True))
        .replace("{{ output_path }}", html_escape(output_path, quote=True))
        .replace("{{ archived_url }}", html_escape(archived_url, quote=True))
        .replace("{{ replay_base }}", html_escape(replay_base, quote=True))
        .replace("{{ replay_index }}", json.dumps(replay_index, separators=(",", ":")))
        .replace("{{ replay_cache_attribute }}", "" if replay_revision else "noCache")
    )


def render_full_response(
    filename: str,
    output_path: str,
    *,
    source_path: Path | None = None,
    fallback_url: str = "",
    replay_base: str,
    last_modified: str = "",
    etag: str = "",
    cache_control: str = "",
    content_encoding: str = "",
) -> tuple[str, str, dict[str, str]] | None:
    if not is_replay_target(filename):
        return None

    headers = {
        "Content-Disposition": f'inline; filename="{Path(filename).stem}.html"',
        **replay_response_headers(),
    }
    if last_modified:
        headers["Last-Modified"] = last_modified
    # The supplied ETag identifies saved bytes, not this generated viewer.
    # Use it for replay persistence without freezing the HTML across deploys.
    # Revalidate the viewer on navigation so file replacements select a fresh
    # collection. Cached archived payloads remain available inside that version.
    headers["Cache-Control"] = (
        f"{cache_control}, no-cache" if cache_control else "no-cache"
    )
    if content_encoding:
        headers["Content-Encoding"] = content_encoding
    return (
        render_replay_html(
            filename,
            output_path,
            source_path=source_path,
            fallback_url=fallback_url,
            replay_base=replay_base,
            source_revision=etag.strip('"'),
        ),
        "text/html; charset=utf-8",
        headers,
    )


def replay_response_headers() -> dict[str, str]:
    """Headers ArchiveBox should attach to the rendered replay HTML."""
    return {
        "Content-Security-Policy": (
            "default-src 'self' data: blob:; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; "
            "style-src 'self' 'unsafe-inline'; "
            "connect-src 'self' data: blob:; "
            "img-src 'self' data: blob:; "
            "frame-src 'self' data: blob:; "
            "worker-src 'self' blob:; "
            "object-src 'none'; "
            "base-uri 'none';"
        ),
        "X-Content-Type-Options": "nosniff",
    }


def _add_replay_archive_fallbacks(response):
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
