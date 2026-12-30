import base64
import hashlib
import html
import json
import os
import posixpath
import re
import stat
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from itertools import batched
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urldefrag, urljoin, urlsplit

from abx_plugins.plugins.base.filesystem import resolve_contained_file
from abx_plugins.plugins.base.html import Resources
from abx_plugins.plugins.base.utils import TEXT_SOURCE_MIME_TYPES, _read_navigation


def captured_document_path(base: Path, url: str | None = None) -> Path | None:
    """Find the raw document for this navigation, retaining HTTP for unrelated URLs."""
    # HTML deliberately has no staticfile result. Reuse the exact raw response,
    # not DOM/SingleFile (which can transform feeds or bookmark exports). The
    # response index is reset for each capture and records only completed bodies.
    try:
        navigation = _read_navigation(base)
        if (
            (
                url is None
                or (navigation.get("url") == url and not navigation.get("error"))
            )
            and isinstance(navigation.get("finalUrl"), str)
            and 200 <= navigation.get("status", 0) < 300
        ):
            final_url = urldefrag(navigation["finalUrl"])[0]
            response_dir = base / "responses"
            document_paths: set[Path] = set()
            with (response_dir / "index.jsonl").open() as index:
                for line in index:
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    mime_type = str(entry.get("mimeType", "")).split(";", 1)[0].lower()
                    if (
                        entry.get("resourceType") == "document"
                        and entry.get("method") == "GET"
                        and entry.get("status") == 200
                        and isinstance(entry.get("url"), str)
                        and urldefrag(entry.get("url", ""))[0] == final_url
                        and (
                            mime_type.startswith("text/")
                            or mime_type in TEXT_SOURCE_MIME_TYPES
                        )
                        and isinstance(entry.get("path"), str)
                    ):
                        path = (response_dir / entry["path"]).resolve()
                        if (
                            path.is_relative_to(response_dir / "all")
                            and path.is_file()
                            and path.stat().st_size > 0
                        ):
                            # Responses records completed requests in order.
                            # Use the original top-level document even when a
                            # viewport change later reloads the same URL.
                            if entry.get("isMainNavigationResponse") is True:
                                return path
                            document_paths.add(path)
            # Older indexes do not identify frames. Multiple same-URL
            # documents can include an iframe, so retain HTTP if ambiguous.
            if len(document_paths) == 1:
                return document_paths.pop()
    except (OSError, ValueError, TypeError, KeyError):
        # Missing/malformed optional capture artifacts retain HTTP fallback.
        pass
    return None


def get_snapshot_canonical_html(
    *,
    snapshot_root: Path,
    url: str,
    output_str: str,
    **kwargs,
):
    """Prefer the captured navigation. Older results sometimes only stored a count."""
    if output_str.lower().endswith((".html", ".htm", ".xhtml")):
        yield output_str
    # Reading the index can be expensive on remote storage. Only consult it
    # when the result has no usable path or the recorded file is missing.
    path = captured_document_path(snapshot_root, url)
    if path:
        yield path.relative_to(snapshot_root).as_posix()


def _encoded_responses_image_url(image_url: str, page_url: str | None) -> str | None:
    raw_url = str(image_url or "").strip()
    if not raw_url or raw_url.startswith(
        ("#", "data:", "blob:", "about:", "javascript:"),
    ):
        return None

    absolute_url = urljoin(page_url or "", raw_url)
    if not absolute_url.startswith(("http://", "https://")):
        return None

    # GitHub serves README uploads from signed CDN URLs without a redirect
    # or data-canonical-src. Both paths retain the uploader and attachment ID.
    if "/assets/" in absolute_url or "githubusercontent.com/" in absolute_url:
        attachment = re.fullmatch(
            r"https://(?:github\.com/[^/?#]+/[^/?#]+/assets/|(?:private-)?user-images\.githubusercontent\.com/)"
            r"(\d+)/(?:\d+-)?([\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12})(?:\.\w+)?(?:[?#].*)?",
            absolute_url,
            flags=re.IGNORECASE,
        )
        if attachment:
            absolute_url = f"https://github.com/assets/{attachment[1]}/{attachment[2]}"

    return quote(absolute_url, safe="").replace("%", "_")


def _saved_response_records(index: Path, recorded_files=None) -> list[dict] | None:
    records = []
    try:
        if recorded_files and not index.is_file():
            recorded_files(["responses/index.jsonl"], restore=True)
        lines = index.open(errors="replace")
    except (FileNotFoundError, NotADirectoryError):
        return None
    with lines:
        for line in lines:
            try:
                record = json.loads(line)
                if isinstance(record, dict):
                    records.append(record)
            except ValueError:
                continue
    return records


# A cold FUSE lookup can cost a network round trip per body. Share the
# worker budget across concurrent replays instead of spawning a pool per page.
_response_lookups = ThreadPoolExecutor(max_workers=16)


def _index_responses_paths_for_html_images(
    snapshot_root: Path,
    html_rel_path: str,
    encoded_urls: set[str],
    records: list[dict] | None = None,
    recorded_files=None,
) -> dict[str, str]:
    responses_root = snapshot_root / "responses"
    if not encoded_urls:
        return {}

    best_matches: dict[str, str] = {}
    image_matches: set[str] = set()
    # Optional responses plugin file contract: index.jsonl records contain method,
    # url, status, and a path relative to responses/. No plugin code is imported.
    # Legacy captures without an index still use the filename lookup below.
    # The index retains complete URLs even when response filenames are shortened.
    index = responses_root / "index.jsonl"
    if records is None:
        records = _saved_response_records(index, recorded_files)
    if records is not None:
        requested: list[tuple[set[str], str]] = []
        for record in records:
            try:
                if record.get("method") != "GET" or record.get("status") != 200:
                    continue
                urls = {_encoded_responses_image_url(record.get("url", ""), None)}
                # Saved HTML still references the original request after a CDN
                # redirect. Its recorded GET alias must resolve to the same body.
                if (record.get("requestMethod") or record.get("method")) == "GET":
                    urls.add(
                        _encoded_responses_image_url(
                            record.get("requestUrl", ""),
                            None,
                        ),
                    )
                matches = encoded_urls & urls
                relative = record.get("path")
                if matches and isinstance(relative, str) and relative:
                    requested.append((matches, relative))
            except (ValueError, TypeError, AttributeError):
                continue

        if not requested:
            return {}
        if recorded_files:
            # The index names bodies relative to responses/. A cold serving
            # node can link the recorded keys without downloading any images.
            paths = {
                path: "responses/" + path.removeprefix("./") for _, path in requested
            }
            saved = recorded_files(paths.values())
            for matches, relative in requested:
                if paths[relative] in saved:
                    target = posixpath.relpath(
                        paths[relative],
                        posixpath.dirname(html_rel_path) or ".",
                    )
                    for encoded in matches:
                        best_matches[encoded] = target
            return best_matches
        # A snapshot may be reached through a timestamp or date symlink.
        # Compare targets against the physical directory, but emit URLs in
        # the snapshot's namespace. A filesystem path would send the browser
        # looking for the storage hierarchy inside the snapshot itself.
        if hasattr(os, "O_PATH"):
            fd = os.open(responses_root, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                resolved_root = Path(os.readlink(f"/proc/self/fd/{fd}"))
            finally:
                os.close(fd)
        else:
            resolved_root = responses_root.resolve()
        resolved_parents = {responses_root: resolved_root}

        def resolve_body(relative: str) -> str | None:
            try:
                if hasattr(os, "O_PATH"):
                    with resolve_contained_file(
                        responses_root,
                        relative,
                        resolved_root=resolved_root,
                    ) as (source, _info):
                        candidate = Path(os.readlink(source))
                else:
                    # Portable systems share resolved parents within this view.
                    path = responses_root / relative
                    parent = resolved_parents.get(path.parent)
                    if parent is None:
                        parent = resolved_parents[path.parent] = path.parent.resolve()
                    candidate = parent / path.name
                    if not candidate.is_relative_to(resolved_root):
                        return None
                    mode = candidate.lstat().st_mode
                    if stat.S_ISLNK(mode):
                        candidate = candidate.resolve()
                        if (
                            not candidate.is_relative_to(resolved_root)
                            or not candidate.is_file()
                        ):
                            return None
                    elif not stat.S_ISREG(mode):
                        return None
                return posixpath.relpath(
                    (
                        Path("responses") / candidate.relative_to(resolved_root)
                    ).as_posix(),
                    start=posixpath.dirname(html_rel_path) or ".",
                )
            except (OSError, ValueError, RuntimeError):
                return None

        # Check each distinct saved body once in this document, never across
        # requests. Bound queued work even for a very large response index.
        paths = dict.fromkeys(relative for _, relative in requested)
        resolved: dict[str, str | None] = {}
        for batch in batched(paths, 32):
            if hasattr(os, "O_PATH") and len(batch) > 1:
                results = _response_lookups.map(resolve_body, batch)
            else:
                results = map(resolve_body, batch)
            resolved.update(zip(batch, results, strict=True))

        # Apply index order, independent of completion order. The last valid
        # response wins even when several URLs or redirects share one body.
        for matches, relative in requested:
            if target := resolved[relative]:
                for encoded in matches:
                    best_matches[encoded] = target
        # The index lists every saved response, so walking responses/ (thousands
        # of files on possibly-remote archive storage, on every HTML page view)
        # is only for legacy captures that predate it.
        return best_matches
    image_suffixes = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico"}
    for candidate in responses_root.rglob("*"):
        if not any(
            f"__GET__{encoded}" in candidate.name
            for encoded in encoded_urls - image_matches
        ):
            continue
        if not candidate.is_file():
            continue
        try:
            rel_path = candidate.relative_to(snapshot_root)
        except ValueError:
            continue
        relative_match = posixpath.relpath(
            rel_path.as_posix(),
            start=posixpath.dirname(html_rel_path) or ".",
        )
        candidate_name = candidate.name
        is_image = candidate.suffix.lower() in image_suffixes
        for encoded_url in encoded_urls:
            if (
                encoded_url in image_matches
                or f"__GET__{encoded_url}" not in candidate_name
            ):
                continue
            best_matches[encoded_url] = relative_match
            if is_image:
                # Preserve the old rglob behavior: the first image match wins,
                # otherwise the last matching response file is used.
                image_matches.add(encoded_url)
    return best_matches


class _ResponseResources(Resources):
    """Collect canonical image aliases while finding rewritable resources."""

    def __init__(self, html_text):
        super().__init__(html_text)
        self.image_aliases: list[tuple[str, str]] = []
        self.srcsets = []
        self.initial_path = None

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == "head":
            line, col = self.getpos()
            self.head_end = (
                self.offsets[line - 1] + col + len(self.get_starttag_text() or "")
            )
        if not self.initial_path and "initial-path" in (self.get_starttag_text() or ""):
            self.initial_path = dict(attrs).get("initial-path")
        if tag not in {"img", "source", "link"}:
            return
        values = dict(attrs)
        # The browser selects a srcset candidate before falling back to src.
        # Keep each set together so missing widths never win at another DPR.
        name = "imagesrcset" if tag == "link" else "srcset"
        if values.get(name):
            line, col = self.getpos()
            offset = self.offsets[line - 1] + col
            for match in self.attribute.finditer(self.get_starttag_text() or ""):
                if match[1].lower() != name:
                    continue
                group = next(i for i in (2, 3, 4) if match[i] is not None)
                # Commas inside URLs (including data URLs) are not separators.
                candidates = re.findall(
                    r"(?:^|,)\s*([^,\s]\S*?)(?=,(?:\s|$)|\s|$)(?:\s+([^,]*))?",
                    html.unescape(match[group]),
                )
                self.srcsets.append(
                    (
                        offset + match.start(group),
                        offset + match.end(group),
                        candidates,
                    ),
                )
                break
        if tag == "img":
            if (original := values.get("data-canonical-src")) and (
                proxy := values.get("src")
            ):
                self.image_aliases.append((original, proxy))

    handle_startendtag = handle_starttag


def _rewrite_html_image_sources_to_responses(
    html_text: str,
    snapshot_root: Path,
    html_rel_path: str,
    page_url: str | None,
    document_url: str | None = None,
    source_html: str | None = None,
    recorded_files=None,
) -> tuple[str, int]:
    # Parse real start tags, preserving script/comment data and untouched bytes.
    same_dom_source = html_rel_path == "dom/output.html" and source_html == html_text
    resources = _ResponseResources(html_text)
    resources.feed(html_text)
    spans = resources.spans
    inserted_sources = resources.inserted_sources
    background_styles = resources.background_styles
    stylesheet_integrities = resources.stylesheet_integrities
    base_href = resources.base_href
    if not resources.srcsets and not any(
        src and not src.startswith(("#", "data:", "blob:", "about:", "javascript:"))
        for _, _, src in spans
    ):
        return html_text, 0

    # DOM is captured after navigation, so relative resources belong to the
    # settled page, not the URL that redirected to it. Existing captures can
    # recover that base from Chrome's optional navigation artifact.
    if html_rel_path == "dom/output.html":
        try:
            if (
                recorded_files
                and not (snapshot_root / "chrome/navigation.json").is_file()
            ):
                recorded_files(["chrome/navigation.json"], restore=True)
            navigation = json.loads(
                (snapshot_root / "chrome/navigation.json").read_text(),
            )
            if (
                isinstance(navigation, dict)
                and navigation.get("url") == page_url
                and isinstance(navigation.get("finalUrl"), str)
                and urlsplit(navigation["finalUrl"]).scheme in {"http", "https"}
            ):
                page_url = navigation["finalUrl"]
        except (OSError, ValueError):
            pass

    index = snapshot_root / "responses" / "index.jsonl"
    records = _saved_response_records(index, recorded_files)
    if records is not None:
        for record in records:
            # Response HTML can be a different page from the snapshot URL.
            if (
                posixpath.normpath("responses/" + str(record.get("path", "")))
                == html_rel_path
            ):
                page_url = record.get("url") or page_url
    page_url = urljoin(page_url or "", base_href) if base_href else page_url
    encoded_urls_by_src = {
        src: _encoded_responses_image_url(src, page_url) for _, _, src in spans
    }
    for _, _, candidates in resources.srcsets:
        for src, _ in candidates:
            encoded_urls_by_src[src] = _encoded_responses_image_url(src, page_url)
    wanted = {encoded for encoded in encoded_urls_by_src.values() if encoded}
    if not wanted:
        return html_text, 0

    # Optional dom plugin artifact: dom/output.html. Only image src and
    # data-canonical-src attributes are read; no scripts or plugin code execute.
    # Absence of this artifact simply disables proxy-to-original aliases.
    aliases: dict[str, str] = {}

    def record_alias(original, proxy):
        original_key = _encoded_responses_image_url(original, page_url)
        proxy_key = _encoded_responses_image_url(proxy, page_url)
        if original_key and proxy_key:
            aliases[original_key] = proxy_key

    class ImageAliases(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag == "img":
                values = dict(attrs)
                if (original := values.get("data-canonical-src")) and (
                    proxy := values.get("src")
                ):
                    record_alias(original, proxy)

    def record_dom_aliases(document: str) -> None:
        # Canonical aliases are optional; parsing a DOM without the required
        # attribute cannot change the replay.
        if re.search("data-canonical-src", document, re.IGNORECASE):
            ImageAliases().feed(document)

    if same_dom_source:
        for original, proxy in resources.image_aliases:
            record_alias(original, proxy)
    elif html_rel_path == "dom/output.html" and source_html is not None:
        record_dom_aliases(source_html)
    else:
        # Read the optional artifact directly. A bounded read preserves the
        # size limit without separate is_file/stat round trips to remote storage.
        try:
            with (snapshot_root / "dom" / "output.html").open("rb") as stream:
                dom_bytes = stream.read(10 * 1024 * 1024 + 1)
            if len(dom_bytes) <= 10 * 1024 * 1024:
                record_dom_aliases(dom_bytes.decode("utf-8", errors="replace"))
        except (FileNotFoundError, NotADirectoryError):
            pass
    response_paths = _index_responses_paths_for_html_images(
        snapshot_root,
        html_rel_path,
        wanted | {aliases[key] for key in wanted if key in aliases},
        records=records,
        recorded_files=recorded_files,
    )
    rewrites = 0

    edits = []
    if (
        resources.initial_path
        and page_url
        and document_url
        and resources.head_end
        and not base_href
    ):
        page = urlsplit(page_url)
        route = page.path + ("?" + page.query if page.query else "")
        if route == resources.initial_path:
            # Apps that hydrate against their original route must see it before
            # startup. Keep local assets relative to the served document.
            setup = f'''<script data-path="{html.escape(route, quote=True)}">
if (window.frameElement?.id === "document") {{
    const base = document.createElement("base");
    base.href = location.href;
    document.head.append(base);
    history.replaceState(history.state, "", location.origin + document.currentScript.dataset.path + location.hash);
}}
</script>'''
            edits.append((resources.head_end, resources.head_end, setup))
            rewrites += 1
    for start, end, candidates in resources.srcsets:
        kept = []
        changed = False
        for src, descriptor in candidates:
            local = response_paths.get(encoded_urls_by_src[src] or "")
            if local and (not base_href or document_url):
                src = (
                    urljoin(document_url, local)
                    if base_href and document_url
                    else local
                )
                changed = True
            elif not src.startswith("data:"):
                continue
            kept.append(f"{src} {descriptor}".rstrip())
        if changed:
            edits.append((start, end, html.escape(", ".join(kept), quote=True)))
            rewrites += 1
    for start, end, resource_url in spans:
        encoded_url = encoded_urls_by_src.get(resource_url)
        local_path = response_paths.get(encoded_url or "") or response_paths.get(
            aliases.get(encoded_url or "", ""),
        )
        if not local_path:
            continue
        stylesheet_body, changed_stylesheet = "", 0
        if start in stylesheet_integrities:
            stylesheet = snapshot_root / posixpath.normpath(
                posixpath.join(posixpath.dirname(html_rel_path), local_path),
            )
            if recorded_files and not stylesheet.is_file():
                recorded_files(
                    [stylesheet.relative_to(snapshot_root).as_posix()],
                    restore=True,
                )
            with stylesheet.open("rb") as stream:
                stylesheet_bytes = stream.read(10 * 1024 * 1024 + 1)
            if len(stylesheet_bytes) <= 10 * 1024 * 1024:
                stylesheet_body, changed_stylesheet = _rewrite_css_sources_to_responses(
                    stylesheet_bytes.decode("utf-8", errors="replace"),
                    snapshot_root,
                    posixpath.normpath(
                        posixpath.join(posixpath.dirname(html_rel_path), local_path),
                    ),
                    records=records,
                    recorded_files=recorded_files,
                )
        if base_href:
            # An external <base> must never send a rewritten local asset live.
            if not document_url:
                continue
            local_path = urljoin(document_url, local_path)
        value = html.escape(local_path, quote=True)
        if start in background_styles:
            css_url = local_path.replace("\\", "\\\\").replace('"', r"\"")
            value = html.escape(f';background-image:url("{css_url}")', quote=True)
            if background_styles[start]:
                value = f' style="{value}"'
        elif start in inserted_sources:
            value = f' src="{value}"'
        edits.append((start, end, value))
        if changed_stylesheet:
            # Preserve integrity checking for the exact enriched representation;
            # raw downloads and unchanged stylesheet/script digests stay intact.
            integrity_start, integrity_end = stylesheet_integrities[start]
            digest = base64.b64encode(
                hashlib.sha384(stylesheet_body.encode("utf-8")).digest(),
            ).decode("ascii")
            edits.append(
                (integrity_start, integrity_end, f' integrity="sha384-{digest}"'),
            )
        rewrites += 1
    chunks = []
    previous = 0
    for start, end, value in sorted(edits):
        chunks.extend((html_text[previous:start], value))
        previous = end
    chunks.append(html_text[previous:])
    return "".join(chunks), rewrites


def _rewrite_css_sources_to_responses(
    css_text: str,
    snapshot_root: Path,
    rel_path: str,
    *,
    records: list[dict] | None = None,
    recorded_files=None,
) -> tuple[str, int]:
    if records is None:
        index = snapshot_root / "responses" / "index.jsonl"
        records = _saved_response_records(index, recorded_files)
    if records is None:
        return css_text, 0
    page_url = next(
        (
            record.get("url")
            for record in records
            if posixpath.normpath("responses/" + str(record.get("path", "")))
            == rel_path
        ),
        None,
    )
    if not page_url:
        # Mirrored stylesheets already have their own resource layout. Only
        # recorded response bodies have the original URL needed for resolution.
        return css_text, 0
    # Consume comments and ordinary strings as whole tokens so their apparent
    # url() text is inert. Escaped CSS URLs are left unchanged, never guessed.
    token = re.compile(
        # Escaped quotes in selectors don't open strings. Missing this
        # consumes later font URLs as if they were part of a string.
        r"\\.|/\*[\s\S]*?\*/|(?P<prefix>url\(\s*|@import\s+(?=[\"']))(?:\"(?P<double>[^\"\\]*)\"|'(?P<single>[^'\\]*)'|(?P<bare>[^\s()'\"\\]+))"
        r"|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'",
        re.IGNORECASE,
    )
    matches = [
        match
        for match in token.finditer(css_text)
        if match.group("prefix")
        and (
            not match.group("prefix").lower().startswith("url")
            or re.match(r"\s*\)", css_text[match.end() :])
        )
    ]
    wanted = {
        _encoded_responses_image_url(
            next(value for value in match.groups()[1:] if value is not None),
            page_url,
        )
        for match in matches
    }
    paths = _index_responses_paths_for_html_images(
        snapshot_root,
        rel_path,
        {url for url in wanted if url},
        records=records,
        recorded_files=recorded_files,
    )
    chunks = []
    previous = 0
    for match in matches:
        value = next(value for value in match.groups()[1:] if value is not None)
        local = paths.get(_encoded_responses_image_url(value, page_url) or "")
        if local is None:
            continue
        chunks.extend(
            (
                css_text[previous : match.start()],
                match.group("prefix"),
                '"',
                local.replace("\\", "\\\\").replace('"', r"\""),
                '"',
            ),
        )
        previous = match.end()
    chunks.append(css_text[previous:])
    return "".join(chunks), len(chunks) // 5


def rewrite_document(
    text,
    *,
    snapshot_root,
    rel_path,
    content_type,
    page_url=None,
    document_url=None,
    source_text=None,
    recorded_files=None,
):
    """Resolve saved HTML/CSS resources using this plugin's recorded responses."""
    if content_type == "text/css":
        return _rewrite_css_sources_to_responses(
            text,
            snapshot_root,
            rel_path,
            recorded_files=recorded_files,
        )
    return _rewrite_html_image_sources_to_responses(
        text,
        snapshot_root,
        rel_path,
        page_url,
        document_url,
        source_html=source_text,
        recorded_files=recorded_files,
    )


def saved_page_roots(snapshot_root: Path, url: str) -> tuple[str, ...]:
    """Locate this capture's original-host URL aliases."""
    host = urlsplit(url).hostname
    return (f"responses/{host.lower()}",) if host else ()


def saved_resource_path(snapshot_root: Path, rel_path: str) -> str | None:
    """Recover relative module imports from this capture's successful GETs."""
    path = PurePosixPath(rel_path)
    # Older replay documents can resolve ./all/ against the snapshot URL
    # instead of responses/. The capture filename already identifies the body.
    if path.parent == PurePosixPath("all") and re.match(
        r"^\d{8}T\d{6}__GET__[0-9a-fA-F-]{36}__",
        path.name,
    ):
        return f"responses/{path}"
    if path.suffix not in {".js", ".mjs"} or len(path.parts) < 3:
        return None
    # A mirrored script retains its original host and directory. Under all/,
    # the browser has lost both. Only accept an unambiguous fingerprinted
    # filename there, never an arbitrary main.js from a different origin.
    mirrored = path.parts[0] == "wget"
    if not mirrored and not (
        path.parent == PurePosixPath("responses/all")
        # Vite also emits eight-character, URL-safe base64 hashes.
        and re.search(
            r"[.-](?:[0-9a-fA-F]{8,}|(?=[\w-]*[A-Z])(?=[\w-]*[a-z])[A-Za-z0-9_-]{8})\.m?js$",
            path.name,
        )
    ):
        return None
    target = path.name.encode()
    match = None
    try:
        # The actual filename can be truncated. Match the original URL and
        # stream the index without materializing every response for one import.
        with (
            resolve_contained_file(snapshot_root, "responses/index.jsonl") as (
                source,
                _info,
            ),
            source.open("rb") as lines,
        ):
            for line in lines:
                if target not in line:
                    continue
                try:
                    record = json.loads(line)
                    if (
                        not isinstance(record, dict)
                        or record.get("method") != "GET"
                        or record.get("status") != 200
                    ):
                        continue
                    url = urlsplit(str(record.get("url", "")))
                except ValueError:
                    continue
                if (
                    url.scheme not in {"https", "http"}
                    or posixpath.basename(url.path) != path.name
                ):
                    continue
                if mirrored and f"wget/{url.netloc}{url.path}" != rel_path:
                    continue
                saved = PurePosixPath(str(record.get("path", "")))
                if saved.parent != PurePosixPath("all") or saved.suffix != path.suffix:
                    continue
                if match and match != saved:
                    return None
                match = saved
    except (OSError, ValueError, RuntimeError):
        return None
    return f"responses/{match}" if match else None
