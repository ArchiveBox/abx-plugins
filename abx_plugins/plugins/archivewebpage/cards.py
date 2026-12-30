"""Helpers for serving an in-browser WACZ/WARC full card.

The viewer is fully hermetic: every asset (``ui.js``, ``sw.js``, the embed
HTML, and the WACZ itself) is served from the snapshot host. We rely on the
``archivewebpage`` Chrome extension already being installed via the
chromewebstore provider — that extension ships pre-built ``ui.js`` and
``sw.js`` bundles (replayweb.page UI + wabac service worker) we can reuse.
"""

from __future__ import annotations

import base64
import json
import struct
import zipfile
from functools import lru_cache
from html import escape as html_escape
from os import stat_result
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .staticfiles import _PLUGIN_DIR


def matches_full_card(filename_or_path: str) -> bool:
    """Return True for a path the plugin renders an embedded replay for."""
    name = filename_or_path.lower()
    return name.endswith((".wacz", ".warc", ".warc.gz"))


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


def _wacz_file_version(file_stat: stat_result) -> str:
    # Replacing a file can preserve its size and mtime and land in the same
    # filesystem clock tick, so timestamps alone do not identify the file.
    return (
        f"{file_stat.st_mtime_ns}-{file_stat.st_ctime_ns}-{file_stat.st_size}-"
        f"{file_stat.st_dev}-{file_stat.st_ino}"
    )


def _wacz_index(wacz_path: Path) -> dict:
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
        version = _wacz_file_version(before)
        if version != _wacz_file_version(wacz_path.stat()):
            return {}
        return {
            "size": before.st_size,
            "version": version,
            "ranges": ranges,
        }
    except (OSError, ValueError, zipfile.BadZipFile):
        return {}


@lru_cache(maxsize=32)
def _wacz_metadata(
    source_path: Path,
    source_revision: str,
    fallback_url: str,
    source_version: str,
    navigation_version: str | None,
) -> tuple[str, dict]:
    """Reuse metadata while the archive, navigation, and hash generation match."""
    archived_url = _first_archived_url(source_path, fallback_url)
    wacz_index = _wacz_index(source_path)
    # Page selection and ZIP inspection must describe the same file version,
    # including a replacement between the initial stat and either ZIP read.
    # Exceptions leave no LRU entry, so transient failures can recover even
    # when the next viewer sees the same file identity.
    if not wacz_index or wacz_index["version"] != source_version:
        raise OSError("WACZ metadata is unavailable or changed during replay")
    try:
        navigation = (source_path.parent.parent / "chrome/navigation.json").stat()
        current_navigation = _wacz_file_version(navigation)
    except OSError:
        current_navigation = None
    if current_navigation != navigation_version:
        raise OSError("Navigation metadata changed during replay")
    return archived_url, wacz_index


def render_wacz_html(
    filename: str,
    output_path: str,
    source_path: Path | None = None,
    fallback_url: str = "",
    *,
    static_base: str = "/_static/",
    source_revision: str = "",
) -> str:
    """Render the plugin's private replay template for a saved WACZ.

    ``templates/full.html`` owns the replay document. This response hook limits
    it to replay archives and supplies the inspected page URL and static asset
    base. Other outputs from the plugin, such as ``recording.json``, continue
    through their ordinary MIME-specific renderer.

    Prefer the recorded final navigation for ``fallback_url``, then that URL,
    over incidental pages in the WACZ. Otherwise use the first archived URL.
    Falls back to
    ``fallback_url`` (typically ``Snapshot.url``) if the WACZ has no readable
    pages index.
    """
    archived_url = ""
    wacz_index = {}
    if source_path is not None and source_path.suffix.lower() == ".wacz":
        try:
            current = source_path.stat()
            try:
                navigation = (
                    source_path.parent.parent / "chrome/navigation.json"
                ).stat()
                navigation_version = _wacz_file_version(navigation)
            except OSError:
                navigation_version = None
            # The ZIP stat also versions captures without a hashes result.
            # Warm viewers only stat these files instead of reopening a remote
            # ZIP and scanning its page/index members on every navigation.
            archived_url, wacz_index = _wacz_metadata(
                source_path,
                source_revision,
                fallback_url,
                _wacz_file_version(current),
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
    wacz_revision = "-".join(
        filter(None, (source_revision, wacz_index.get("version", ""))),
    )
    if filename.lower().endswith(".wacz") and not wacz_index.get("version"):
        # An incomplete replacement must not reopen an older hash-only browser
        # collection. A saved hashes row cannot validate an unreadable ZIP.
        wacz_revision = ""
    if wacz_index and source_revision:
        # The worker can fetch its very first range from another replica.
        # Pin the served ETag without modifying the cached ZIP metadata.
        wacz_index = {**wacz_index, "etag": f'"{source_revision}"'}
    if wacz_revision:
        # A distinct collection enables payload caching for viewers previously
        # opened with noCache. Replacing the archive also creates a new identity.
        source = urlsplit(output_path)
        query = dict(parse_qsl(source.query))
        query["replay-cache"] = wacz_revision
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
        .replace("{{ static_base }}", html_escape(static_base, quote=True))
        .replace("{{ wacz_index }}", json.dumps(wacz_index, separators=(",", ":")))
        .replace("{{ wacz_cache_attribute }}", "" if wacz_revision else "noCache")
    )


def render_full_response(
    filename: str,
    output_path: str,
    *,
    source_path: Path | None = None,
    fallback_url: str = "",
    static_base: str,
    last_modified: str = "",
    etag: str = "",
    cache_control: str = "",
    content_encoding: str = "",
) -> tuple[str, str, dict[str, str]] | None:
    if not matches_full_card(filename):
        return None

    headers = {
        "Content-Disposition": f'inline; filename="{Path(filename).stem}.html"',
        **full_card_headers(),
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
        render_wacz_html(
            filename,
            output_path,
            source_path=source_path,
            fallback_url=fallback_url,
            static_base=static_base,
            source_revision=etag.strip('"'),
        ),
        "text/html; charset=utf-8",
        headers,
    )


def full_card_headers() -> dict[str, str]:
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
