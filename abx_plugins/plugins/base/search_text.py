"""Bound search input after removing inline data and encoded binary payloads."""

import codecs
import io
import re
import stat
import sys
from collections.abc import Iterable, Iterator
from functools import lru_cache
from pathlib import Path

from .utils import PLUGINS_DIR, _load_schema, walk_output_dir


_DATA_START = re.compile(r"\bdata:", re.IGNORECASE)
_DATA_PREFIX = re.compile(r"d(?:a(?:t(?:a)?)?)?\Z", re.IGNORECASE)
_DATA_END = re.compile(r"[\s<>\"'`)\]}\\]")
_ENCODED_RUN = re.compile(r"[A-Za-z0-9+/_=-]+")
_ENCODED_TAIL = re.compile(r"(?<![A-Za-z0-9+/_=-])[A-Za-z0-9+/_=-]+\Z")
_ENCODED_BLOB = re.compile(r"[A-Za-z0-9+/_=-]{256,}")


def _without_data_urls(chunks: Iterable[str]) -> Iterator[str]:
    carry = ""
    dropping = False
    for chunk in chunks:
        text = carry + chunk
        carry = ""
        if dropping:
            end = _DATA_END.search(text)
            if end is None:
                continue
            text = text[end.start() :]
            dropping = False
        position = 0
        while match := _DATA_START.search(text, position):
            yield text[position : match.start()]
            end = _DATA_END.search(text, match.end())
            if end is None:
                dropping = True
                position = len(text)
                break
            position = end.start()
        if not dropping:
            remaining = text[position:]
            # Keep only an incomplete scheme and its preceding character. A
            # fixed tail can cut "metadata:x" into a false "data:x" URL.
            partial = _DATA_PREFIX.search(remaining)
            boundary = max(0, (partial.start() if partial else len(remaining)) - 1)
            carry = remaining[boundary:]
            yield remaining[:boundary]
    if carry:
        yield carry


def _without_encoded_blobs(chunks: Iterable[str]) -> Iterator[str]:
    carry = ""
    dropping = False
    for chunk in chunks:
        text = carry + chunk
        carry = ""
        if dropping:
            run = _ENCODED_RUN.match(text)
            if run:
                text = text[run.end() :]
            if not text:
                continue
            dropping = False
        tail = _ENCODED_TAIL.search(text)
        if tail:
            trailing = tail.group()
            text = text[: tail.start()]
            if len(trailing) >= 256:
                dropping = True
            else:
                carry = trailing
        yield _ENCODED_BLOB.sub("", text)
    if carry:
        yield carry


def clean_index_text(text: str) -> str:
    """Remove data URLs and long ASCII payloads without changing other text."""
    return "".join(_without_encoded_blobs(_without_data_urls((text,))))


def read_indexable_text(path: Path, max_bytes: int) -> str:
    """Read cleaned UTF-8 text, retaining one whole character past the limit.

    An over-limit result has at most ``max_bytes + 4`` UTF-8 bytes so callers
    can reject it without confusing a split multibyte character with EOF.
    Raw embedded data never counts toward this cleaned-input limit.
    """
    if max_bytes < 0:
        raise ValueError("max_bytes must be nonnegative")
    result = io.StringIO()
    total = 0
    with path.open("rb") as source:
        raw_chunks = iter(lambda: source.read(64 * 1024), b"")
        decoded = codecs.iterdecode(raw_chunks, "utf-8", errors="ignore")
        for piece in _without_encoded_blobs(_without_data_urls(decoded)):
            if not piece:
                continue
            encoded = piece.encode("utf-8")
            if total + len(encoded) > max_bytes:
                end = max_bytes + 1 - total
                # Advance only over the at-most-three UTF-8 continuation bytes.
                while end < len(encoded) and encoded[end] & 0xC0 == 0x80:
                    end += 1
                result.write(encoded[:end].decode("utf-8"))
                return result.getvalue()
            result.write(piece)
            total += len(encoded)
    return result.getvalue()


# File extensions eligible for full-text indexing
INDEXABLE_EXTENSIONS = (".txt", ".md")
# Search is a bounded derivative; embedded media must not exhaust the capture
# worker. All limits count bytes after data URL / encoded-blob removal.
MAX_INDEX_FILE_SIZE = 16 * 1024 * 1024
MAX_INDEX_TOTAL_SIZE = 64 * 1024 * 1024
MAX_INDEX_TEXT_SIZE = 5 * 1024 * 1024
MIN_INDEX_TEXT_SIZE = 10 * 1024
MAX_FALLBACK_HTML_SIZE = 100 * 1024
MAX_FALLBACK_TEXT_SIZE = 256 * 1024
# Nested runtime/build/cache directories that are never snapshot content
SKIP_NESTED_DIRS = {".cache", ".venv", "__pycache__", "site-packages", "node_modules"}
SKIP_NESTED_SUFFIXES = (".dist-info", ".egg-info")


def get_text_size_kb(texts: list[str]) -> int:
    total_bytes = sum(len(text.encode("utf-8")) for text in texts)
    return (total_bytes + 1023) // 1024 if total_bytes > 0 else 0


def strip_html_tags(html: str) -> str:
    """Remove HTML tags, keeping text content."""
    html = re.sub(
        r"<script[^>]*>.*?</script>",
        "",
        html,
        flags=re.DOTALL | re.IGNORECASE,
    )
    html = re.sub(r"<style[^>]*>.*?</style>", "", html, flags=re.DOTALL | re.IGNORECASE)
    # Quoted `>` characters do not end tags; leaking srcset data URLs here
    # can send megabytes of image bytes to the text index.
    # Consume unquoted attributes as runs, not one backtracking frame per byte.
    html = re.sub(r"""<(?:[^>"']++|"[^"]*"|'[^']*')++>""", " ", html)
    html = html.replace("&nbsp;", " ").replace("&amp;", "&")
    html = html.replace("&lt;", "<").replace("&gt;", ">")
    html = html.replace("&quot;", '"')
    html = re.sub(r"\s+", " ", html)
    return html.strip()


@lru_cache(maxsize=512)
def _source_config(name: str) -> dict:
    path = PLUGINS_DIR / name / "config.json"
    return _load_schema(path) if path.is_file() else {}


def should_skip_plugin_dir(name: str) -> bool:
    # The remote file inventory can outlive temporary session markers.
    # Use plugin declarations to omit setup metadata and search indexes
    # before fetching any of those files.
    if name.startswith(".") or name.endswith("_env"):
        return True
    config = _source_config(name)
    return "search_order" in config or (
        config.get("category") == "page_setup"
        and config.get("snapshot_output_group") == "metadata"
    )


def should_skip_nested_dir(name: str) -> bool:
    """Prune runtime/build artifacts before descending into their directories."""
    return (
        name.startswith(".")
        or name in SKIP_NESTED_DIRS
        or name.endswith(SKIP_NESTED_SUFFIXES)
    )


def find_indexable_content(snap_dir: Path) -> list[tuple[str, str, Path]]:
    """Auto-discover text content to index from all plugin output directories.

    Walks every subdirectory of SNAP_DIR and collects .txt, .md, .html, .htm
    files. Plain text and Markdown are discovered from any plugin; HTML is
    read first from article extractors and document exports. Small raw HTML
    is a fallback only when less than 10 KiB of cleaned extracted text exists.
    """
    results = []
    fallback_html = []
    input_bytes = 0
    text_bytes = 0

    def read_source(source_path: Path, is_html: bool, remaining: int) -> str:
        nonlocal input_bytes
        read_limit = min(MAX_INDEX_FILE_SIZE, MAX_INDEX_TOTAL_SIZE - input_bytes)
        if read_limit <= 0:
            return ""
        content = read_indexable_text(source_path, read_limit + 1)
        encoded = content.encode("utf-8")
        if len(encoded) > read_limit:
            print(
                f"Limiting {source_path}: search indexing limit ({read_limit} cleaned bytes)",
                file=sys.stderr,
            )
            content = encoded[:read_limit].decode("utf-8", errors="ignore")
        input_bytes += min(len(encoded), read_limit)
        if is_html:
            content = strip_html_tags(content)
        return (
            clean_index_text(content)
            .strip()
            .encode("utf-8")[:remaining]
            .decode("utf-8", errors="ignore")
        )

    if not snap_dir.is_dir():
        return results

    for plugin_dir in sorted(snap_dir.iterdir()):
        extractor = plugin_dir.name
        if should_skip_plugin_dir(extractor):
            continue
        # The boundary is the snapshot, not this plugin: response-file aliases
        # are valid inputs. Private .persona state is excluded even inside it.
        # Validate root aliases before walking, or indexing could copy secrets
        # into a public search database even when replay rejects the source.
        plugin_stat = plugin_dir.lstat()
        resolved_plugin = plugin_dir
        if stat.S_ISLNK(plugin_stat.st_mode):
            resolved_plugin = plugin_dir.resolve()
            if not resolved_plugin.is_relative_to(snap_dir) or any(
                part.casefold() == ".persona"
                for part in resolved_plugin.relative_to(snap_dir).parts
            ):
                continue
            if not resolved_plugin.is_dir():
                continue
        elif not stat.S_ISDIR(plugin_stat.st_mode):
            continue

        # Only extracted article HTML takes priority over raw page captures.
        config = _source_config(resolved_plugin.name)
        article_html = config.get(
            "snapshot_output_group",
        ) == "article_text" and config.get("default_output_path", "").endswith(
            (".html", ".htm"),
        )

        # Provider hooks publish native document exports under files/ together
        # with downloads.json. Those HTML documents are extracted content too.
        has_document_exports = (resolved_plugin / "downloads.json").is_file()

        # Match rglob's symlink behavior: follow a plugin-root alias and file
        # aliases, but never recurse through nested directory symlinks.
        # Path.walk lists links as files so unrelated extensions can be
        # rejected before fetching any link targets from remote storage.
        for directory, dirnames, filenames in walk_output_dir(plugin_dir):
            dirnames[:] = [
                name for name in dirnames if not should_skip_nested_dir(name)
            ]
            for filename in sorted(filenames):
                match = directory / filename
                is_html = match.suffix.lower() in (".html", ".htm")
                is_primary = True
                if is_html:
                    is_document_export = (
                        has_document_exports
                        and match.relative_to(plugin_dir).parts[0] == "files"
                    )
                    is_primary = article_html or is_document_export
                elif not filename.lower().endswith(INDEXABLE_EXTENSIONS):
                    continue
                # Path.walk does not follow nested directory links. Only root
                # aliases and file links need resolution; ordinary files reuse
                # one lstat for their type and size on slow archive storage.
                # stat would hide the link itself; resolving every normal file
                # would repeat metadata reads for every ancestor directory.
                resolved = resolved_plugin / match.relative_to(plugin_dir)
                try:
                    source_stat = resolved.lstat()
                    if stat.S_ISLNK(source_stat.st_mode):
                        resolved = resolved.resolve()
                        if not resolved.is_relative_to(snap_dir) or any(
                            part.casefold() == ".persona"
                            for part in resolved.relative_to(snap_dir).parts
                        ):
                            continue
                        source_stat = resolved.stat()
                except (OSError, RuntimeError):
                    continue
                if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_size == 0:
                    continue

                source_id = f"{extractor}/{match.relative_to(plugin_dir).as_posix()}"
                if not is_primary:
                    fallback_html.append((source_id, resolved))
                    continue
                try:
                    content = read_source(
                        resolved,
                        is_html,
                        MAX_INDEX_TEXT_SIZE - text_bytes,
                    )
                    if content:
                        results.append((source_id, content, resolved))
                        text_bytes += len(content.encode("utf-8"))
                        if text_bytes >= MAX_INDEX_TEXT_SIZE:
                            return results
                except (OSError, UnicodeError):
                    continue

    if text_bytes < MIN_INDEX_TEXT_SIZE:
        fallback_bytes = 0
        for source_id, resolved in fallback_html:
            try:
                # Admission is based on cleaned HTML, not embedded-media size.
                html = read_indexable_text(resolved, MAX_FALLBACK_HTML_SIZE)
                if len(html.encode("utf-8")) >= MAX_FALLBACK_HTML_SIZE:
                    continue
                content = clean_index_text(strip_html_tags(html)).strip()
                content = content.encode("utf-8")[
                    : MAX_FALLBACK_TEXT_SIZE - fallback_bytes
                ].decode("utf-8", errors="ignore")
                if content:
                    results.append((source_id, content, resolved))
                    fallback_bytes += len(content.encode("utf-8"))
                    if fallback_bytes >= MAX_FALLBACK_TEXT_SIZE:
                        break
            except (OSError, UnicodeError):
                continue

    return results
