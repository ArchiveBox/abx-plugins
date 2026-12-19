# ci-runner: hosted
# Parsing the 16 MB GitHub releases DOM exhausts the 1 GiB Node heap
# available inside the shared workers' 2 GiB containers.
"""
Integration tests for mercury plugin

Tests verify:
1. Hook script exists
2. Dependencies installed via validation hooks
3. Verify deps with abxpkg
4. Mercury extraction works on deterministic local fixture HTML
5. JSONL output is correct
6. Filesystem output contains extracted content
7. Config options work
"""

import json
import gzip
import lzma
import os
import re
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
import pytest

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    get_plugin_dir,
    install_required_binary_from_config,
    parse_jsonl_output,
)


PLUGIN_DIR = get_plugin_dir(__file__)
PLUGINS_ROOT = PLUGIN_DIR.parent
_MERCURY_HOOK = get_hook_script(PLUGIN_DIR, "on_Snapshot__*_mercury.*")
if _MERCURY_HOOK is None:
    raise FileNotFoundError(f"Hook not found in {PLUGIN_DIR}")
MERCURY_HOOK = _MERCURY_HOOK
CAPTURE_FIXTURES = PLUGIN_DIR / "tests" / "fixtures"
TEST_URL = "https://example.com"

# Module-level cache for binary path
_mercury_binary_path = None


def require_mercury_binary() -> str:
    """Return mercury-parser binary path or fail with actionable context."""
    binary_path = get_mercury_binary_path()
    assert binary_path, (
        "mercury-parser dependency resolution failed. required_binaries should resolve "
        "the binary automatically in this test environment."
    )
    assert Path(binary_path).is_file(), (
        f"mercury-parser binary path invalid: {binary_path}"
    )
    return binary_path


def get_mercury_binary_path() -> str | None:
    """Get mercury-parser binary path, installing via abxpkg if needed."""
    global _mercury_binary_path
    if _mercury_binary_path and Path(_mercury_binary_path).is_file():
        return _mercury_binary_path

    binary = install_required_binary_from_config(PLUGIN_DIR, "mercury-parser")
    if binary and binary.abspath:
        _mercury_binary_path = str(binary.abspath)
        return _mercury_binary_path

    return None


def test_hook_script_exists():
    """Verify on_Snapshot hook exists."""
    assert MERCURY_HOOK.exists(), f"Hook not found: {MERCURY_HOOK}"


def test_verify_deps_with_abxpkg():
    """Verify mercury-parser resolves through the real dependency preflight."""
    from abxpkg import NpmProvider, PnpmProvider

    binary_path = Path(require_mercury_binary())
    entrypoint = (
        PnpmProvider.host_projection_target(binary_path) or binary_path.resolve()
    )
    installed = NpmProvider.package_bin(entrypoint)
    assert installed is not None, entrypoint
    package = json.loads(installed[2].read_text())
    assert (installed[2].parent / package["main"]).is_file()
    assert package["name"] == "@jocmp/mercury-parser", package
    assert package["version"] == "3.1.2", package
    assert binary_path.is_file(), f"Binary path must be a valid file: {binary_path}"


def test_extracts_with_mercury_parser(httpserver, tmp_path):
    """Test full workflow: extract with mercury-parser from local fixture HTML."""
    binary_path = require_mercury_binary()
    test_url = httpserver.url_for("/mercury-article")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        snap_dir = tmpdir
        env = os.environ.copy()
        env["SNAP_DIR"] = str(snap_dir)
        env["MERCURY_BINARY"] = binary_path

        private = tmp_path / "private-images"
        private.mkdir()
        (private / "secret.svg").write_text("synthetic private image")
        images = (
            snap_dir / "responses/image" / str(urlsplit(test_url).hostname) / "images"
        )
        images.parent.mkdir(parents=True)
        images.symlink_to(private, target_is_directory=True)
        (snap_dir / "mercury").mkdir()
        (snap_dir / "mercury/images").symlink_to(private, target_is_directory=True)

        # Serve deterministic HTML source that mercury can parse.
        httpserver.expect_request("/mercury-article").respond_with_data(
            "<html><head><title>Test Article</title></head><body>"
            "<article><h1>Example Article</h1><p>This is test content for mercury parser.</p></article>"
            "</body></html>",
            content_type="text/html; charset=utf-8",
        )

        # Run mercury extraction hook
        result = subprocess.run(
            [
                str(MERCURY_HOOK),
                "--url",
                test_url,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

        assert result.returncode == 0, f"Extraction failed: {result.stderr}"

        # Parse clean JSONL output
        result_json = parse_jsonl_output(result.stdout)

        assert result_json, "Should have ArchiveResult JSONL output"
        assert result_json["status"] == "succeeded", f"Should succeed: {result_json}"

        # Verify filesystem output (hook writes to current directory)
        output_file = snap_dir / "mercury" / "content.html"
        assert output_file.exists(), "content.html not created"

        content = output_file.read_text()
        assert "mercury parser" in content.lower(), content[:500]
        content_txt = snap_dir / "mercury" / "content.txt"
        assert content_txt.exists(), "content.txt not created"
        assert "mercury parser" in content_txt.read_text(errors="ignore").lower()
        article_json = snap_dir / "mercury" / "article.json"
        assert article_json.exists(), "article.json not created"
        metadata = json.loads(article_json.read_text())
        assert metadata.get("title") == "Example Article", metadata
        assert not (snap_dir / "mercury/images").is_symlink()


def test_mercury_strips_large_inline_image_from_saved_singlefile(tmp_path):
    """Parse large saved pages without passing their base64 images into Mercury."""
    binary_path = require_mercury_binary()
    test_url = "https://example.com/large-inline-article"
    snap_dir = tmp_path
    source_dir = snap_dir / "singlefile"
    source_dir.mkdir()
    payload = "A" * (1024 * 1024 + 128)
    source_html = (
        "<!doctype html><html><head><title>Large Inline Article</title></head><body><article>"
        "<h1>Large Inline Article</h1>"
        "<p>This article keeps its readable words while a large inline image is present.</p>"
        f'<img alt="large image" src="data:image/png;base64,{payload}">'
        "<p>This second paragraph completes the article content for the parser.</p>"
        "</article></body></html>"
    )
    source_path = source_dir / "singlefile.html"
    source_path.write_text(source_html, encoding="utf-8")

    env = os.environ.copy()
    env["SNAP_DIR"] = str(snap_dir)
    env["MERCURY_BINARY"] = binary_path
    result = subprocess.run(
        [str(MERCURY_HOOK), "--url", test_url],
        cwd=snap_dir,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )

    record = parse_jsonl_output(result.stdout)
    assert result.returncode == 0, result.stderr
    assert record is not None and record["status"] == "succeeded", result.stderr
    content = (snap_dir / "mercury" / "content.html").read_text(encoding="utf-8")
    text = (snap_dir / "mercury" / "content.txt").read_text(encoding="utf-8")
    assert (
        "inline-images-stripped-by-archivebox-because-size-limit-exceeded==" in content
    )
    assert payload not in content
    assert "keeps its readable words" in text
    assert "This second paragraph completes the article content" in text
    assert source_path.read_text(encoding="utf-8") == source_html


def test_extracts_owned_cookie_dilemma_from_captured_rendered_dom(httpserver):
    """Use the owned site's archived DOM instead of re-fetching its raw Markdown."""
    binary_path = require_mercury_binary()
    test_url = httpserver.url_for("/cookie-dilemma")
    with gzip.open(
        CAPTURE_FIXTURES / "docs-sweeting-cookie-dilemma-dom.html.gz",
        "rt",
        encoding="utf-8",
    ) as fixture:
        captured_html = fixture.read()
    httpserver.expect_request("/cookie-dilemma").respond_with_data(
        captured_html,
        content_type="text/html; charset=utf-8",
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        snapshot_dir = Path(tmpdir)
        dom_dir = snapshot_dir / "dom"
        dom_dir.mkdir()
        (dom_dir / "output.html").write_text(captured_html, encoding="utf-8")

        env = os.environ.copy()
        env["SNAP_DIR"] = str(snapshot_dir)
        env["MERCURY_BINARY"] = binary_path
        result = subprocess.run(
            [str(MERCURY_HOOK), "--url", test_url],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

        record = parse_jsonl_output(result.stdout)
        assert result.returncode == 0, result.stderr
        assert record is not None, result.stdout
        assert record["status"] == "succeeded", record

        content = (snapshot_dir / "mercury" / "content.html").read_text()
        metadata = json.loads((snapshot_dir / "mercury" / "article.json").read_text())
        assert (
            metadata["title"]
            == "The Scraping & Internet Archiving Cookie Dilemma - HedgeDoc"
        )
        assert "Archiving Approaches" in content
        assert re.search(
            r"<h[1-6]\b[^>]*>.*?Archiving Approaches.*?</h[1-6]>",
            content,
            re.S,
        )
        assert "<ul" in content and "<li" in content
        assert (
            "docs.monadical.com/uploads/ffdbd213-5b16-4742-8b61-c779a9636ab8.png"
            in content
        )
        assert "width:727.984px" in content
        assert "# The Scraping-With-Cookies Dilemma" not in content
        assert not any(
            request.path == "/cookie-dilemma" for request, _ in httpserver.log
        )


def test_mercury_handles_legacy_resolver_invalid_link_in_captured_wikipedia_dom():
    """A real captured MediaWiki template-style link must not crash URL.resolve."""
    binary_path = require_mercury_binary()
    test_url = "https://en.wikipedia.org/wiki/Commitment_scheme"
    with gzip.open(
        CAPTURE_FIXTURES / "wikipedia-commitment-scheme-dom.html.gz",
        "rt",
        encoding="utf-8",
    ) as fixture:
        captured_html = fixture.read()
    assert 'href="mw-data:TemplateStyles:r1364180890"' in captured_html

    with tempfile.TemporaryDirectory() as tmpdir:
        snapshot_dir = Path(tmpdir)
        dom_dir = snapshot_dir / "dom"
        dom_dir.mkdir()
        (dom_dir / "output.html").write_text(captured_html, encoding="utf-8")
        env = os.environ.copy()
        env["SNAP_DIR"] = str(snapshot_dir)
        env["MERCURY_BINARY"] = binary_path
        result = subprocess.run(
            [str(MERCURY_HOOK), "--url", test_url],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

        record = parse_jsonl_output(result.stdout)
        assert result.returncode == 0, result.stderr
        assert record is not None, result.stdout
        assert record["status"] == "succeeded", record
        content = (snapshot_dir / "mercury" / "content.html").read_text()
        assert "Commitment scheme" in content
        # Older Node versions warn about this URL; newer ones throw. Both
        # must preserve the article, regardless of whether cleanup was needed.
        metadata = json.loads((snapshot_dir / "mercury" / "article.json").read_text())
        assert metadata["title"] == "Commitment scheme"
        assert metadata["word_count"] > 5000
        assert "https://en.wikipedia.org/wiki/Cryptographic_primitive" in content
        assert "commit phase" in content and "reveal phase" in content
        assert re.search(r"<ol\b[^>]*>.*?<li\b", content, re.S)


def test_extracts_from_served_test_url_html(httpserver):
    """Mercury should parse a specific served HTML file with mercury-parser."""
    binary_path = require_mercury_binary()
    test_url = httpserver.url_for("/test_url.html")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        test_url_html = tmpdir / "test_url.html"
        test_url_html.write_text(
            "<html><head><title>Served Source</title></head><body>"
            "<article><h1>Served Source Marker</h1><p>Served test URL fixture content for mercury parser.</p></article>"
            "</body></html>",
            encoding="utf-8",
        )

        httpserver.expect_request("/test_url.html").respond_with_data(
            test_url_html.read_text(encoding="utf-8"),
            content_type="text/html; charset=utf-8",
        )

        env = os.environ.copy()
        env["SNAP_DIR"] = str(tmpdir)
        env["MERCURY_BINARY"] = binary_path

        saved = tmpdir / "wget/images"
        saved.mkdir(parents=True)
        (saved / "image.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
        images = (
            tmpdir / "responses/image" / str(urlsplit(test_url).hostname) / "images"
        )
        images.parent.mkdir(parents=True)
        images.symlink_to(saved, target_is_directory=True)

        result = subprocess.run(
            [
                str(MERCURY_HOOK),
                "--url",
                test_url,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

        assert result.returncode == 0, f"Extraction failed: {result.stderr}"

        result_json = parse_jsonl_output(result.stdout)

        assert result_json, "Should have ArchiveResult JSONL output"
        assert result_json["status"] == "succeeded", f"Should succeed: {result_json}"

        output_file = tmpdir / "mercury" / "content.html"
        assert output_file.exists(), "content.html not created"

        extracted_html = output_file.read_text(errors="ignore")
        extracted_lower = extracted_html.lower()
        assert len(extracted_html) > 50, "Extracted HTML should not be trivially short"
        assert "<" in extracted_lower and ">" in extracted_lower, (
            f"Extracted HTML does not look like HTML. Output: {extracted_html[:500]}"
        )

        content_txt = tmpdir / "mercury" / "content.txt"
        assert content_txt.exists(), "content.txt not created"
        extracted_text = content_txt.read_text(errors="ignore").strip()
        extracted_text_lower = extracted_text.lower()
        assert "served test url fixture content" in extracted_text_lower

        article_json = tmpdir / "mercury" / "article.json"
        assert article_json.exists(), "article.json not created"
        metadata = json.loads(article_json.read_text())
        assert metadata.get("title") == "Served Source Marker", metadata
        assert (tmpdir / "mercury/images").is_symlink()
        assert (tmpdir / "mercury/images").resolve() == saved.resolve()
        assert any(
            request.path == "/test_url.html" for request, _response in httpserver.log
        ), "Mercury did not fetch the served test_url.html fixture"


def test_config_save_mercury_false_skips():
    """Test that MERCURY_ENABLED=False exits with skipped JSONL."""
    import os

    with tempfile.TemporaryDirectory() as tmpdir:
        snap_dir = Path(tmpdir)
        env = os.environ.copy()
        env["MERCURY_ENABLED"] = "False"
        env["SNAP_DIR"] = str(snap_dir)

        result = subprocess.run(
            [
                str(MERCURY_HOOK),
                "--url",
                TEST_URL,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

        assert result.returncode == 0, (
            f"Should exit 0 when feature disabled: {result.stderr}"
        )

        assert "Skipping" in result.stderr or "False" in result.stderr, (
            "Should log skip reason to stderr"
        )

        record = parse_jsonl_output(result.stdout)
        assert record, "Should emit JSONL when disabled"
        assert record["type"] == "ArchiveResult"
        assert record["status"] == "skipped"


def test_extracts_without_local_html_source(httpserver):
    """Test real mercury extraction from fetched HTML when no local source file exists."""
    binary_path = require_mercury_binary()
    test_url = httpserver.url_for("/mercury-no-html-source")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        httpserver.expect_request("/mercury-no-html-source").respond_with_data(
            "<html><head><title>No Local HTML Source</title></head><body>"
            "<article><h1>Remote Article</h1><p>Fetched directly by mercury parser.</p></article>"
            "</body></html>",
            content_type="text/html; charset=utf-8",
        )

        # Ensure this path tests remote fetch extraction (no local singlefile source exists).
        assert not (tmpdir / "singlefile" / "singlefile.html").exists()

        env = os.environ.copy()
        env["MERCURY_BINARY"] = binary_path
        env["SNAP_DIR"] = str(tmpdir)
        result = subprocess.run(
            [
                str(MERCURY_HOOK),
                "--url",
                test_url,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )

        assert result.returncode == 0, f"Mercury fetch/parse failed: {result.stderr}"

        # Mercury fetches URL directly with mercury-parser, doesn't need local HTML source
        # Parse clean JSONL output
        result_json = parse_jsonl_output(result.stdout)

        assert result_json, "Should emit ArchiveResult"
        assert result_json["status"] == "succeeded", f"Should succeed: {result_json}"

        output_file = tmpdir / "mercury" / "content.html"
        assert output_file.exists(), "content.html not created"

        extracted_html = output_file.read_text(errors="ignore")
        extracted_lower = extracted_html.lower()
        assert len(extracted_html) > 50, "Extracted HTML should not be trivially short"
        assert (
            "remote article" in extracted_lower or "fetched directly" in extracted_lower
        ), f"Expected extracted article content missing. Output: {extracted_html[:500]}"


def test_keeps_first_page_when_following_page_fails(httpserver):
    """A broken pagination target must not discard a parsed first page."""
    binary_path = require_mercury_binary()
    test_url = httpserver.url_for("/")
    httpserver.expect_request("/", query_string="").respond_with_data(
        "<html><head><title>First Page Article</title></head><body>"
        "<article><h1>First Page Article</h1><p>Durable first page article content.</p></article>"
        f'<a href="{test_url}?p=2" class="morelink" rel="next">More</a>'
        "</body></html>",
        content_type="text/html; charset=utf-8",
    )
    httpserver.expect_request("/", query_string="p=2").respond_with_data(
        "Second page unavailable",
        status=503,
        content_type="text/plain",
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        env = os.environ.copy()
        env["SNAP_DIR"] = tmpdir
        env["MERCURY_BINARY"] = binary_path
        result = subprocess.run(
            [str(MERCURY_HOOK), "--url", test_url],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        record = parse_jsonl_output(result.stdout)
        assert result.returncode == 0, result.stderr
        assert record is not None, result.stdout
        assert record["status"] == "succeeded", record
        assert "saved the requested page only" in result.stderr
        assert (
            "Durable first page article content"
            in (Path(tmpdir) / "mercury" / "content.txt").read_text()
        )
        assert any(request.query_string == b"p=2" for request, _ in httpserver.log)


def test_successful_pagination_still_collects_following_page(httpserver):
    binary_path = require_mercury_binary()
    test_url = httpserver.url_for("/")
    httpserver.expect_request("/", query_string="").respond_with_data(
        "<html><head><title>Two Page Article</title></head><body>"
        "<article><p>Durable first page article content.</p></article>"
        f'<a href="{test_url}?p=2" class="morelink" rel="next">More</a>'
        "</body></html>",
        content_type="text/html; charset=utf-8",
    )
    httpserver.expect_request("/", query_string="p=2").respond_with_data(
        "<html><head><title>Two Page Article</title></head><body>"
        "<article><p>Durable second page article content.</p></article>"
        "</body></html>",
        content_type="text/html; charset=utf-8",
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        env = os.environ.copy()
        env["SNAP_DIR"] = tmpdir
        env["MERCURY_BINARY"] = binary_path
        result = subprocess.run(
            [str(MERCURY_HOOK), "--url", test_url],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        assert result.returncode == 0, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record is not None, result.stdout
        assert record["status"] == "succeeded"
        assert "saved the requested page only" not in result.stderr
        content = (Path(tmpdir) / "mercury" / "content.txt").read_text()
        assert "Durable first page article content" in content
        assert "Durable second page article content" in content
        metadata = json.loads((Path(tmpdir) / "mercury" / "article.json").read_text())
        assert metadata["total_pages"] == 2
        assert any(request.query_string == b"p=2" for request, _ in httpserver.log)


def test_primary_page_failure_is_not_fallback_success(httpserver):
    binary_path = require_mercury_binary()
    test_url = httpserver.url_for("/unavailable")
    httpserver.expect_request("/unavailable").respond_with_data(
        "Unavailable",
        status=503,
        content_type="text/plain",
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        env = os.environ.copy()
        env["SNAP_DIR"] = tmpdir
        env["MERCURY_BINARY"] = binary_path
        result = subprocess.run(
            [str(MERCURY_HOOK), "--url", test_url],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        record = parse_jsonl_output(result.stdout)
        assert record is not None, result.stdout
        assert record["status"] != "succeeded"
        assert "saved the requested page only" not in result.stderr
        assert not (Path(tmpdir) / "mercury" / "content.html").exists()


def test_custom_mercury_args_are_not_dropped_on_pagination_failure(httpserver):
    binary_path = require_mercury_binary()
    test_url = httpserver.url_for("/")
    httpserver.expect_request("/", query_string="").respond_with_data(
        "<html><head><title>Custom Arguments Article</title></head><body>"
        "<article><p>Custom argument first page content.</p></article>"
        f'<a href="{test_url}?p=2" class="morelink" rel="next">More</a>'
        "</body></html>",
        content_type="text/html; charset=utf-8",
    )
    httpserver.expect_request("/", query_string="p=2").respond_with_data(
        "Unavailable",
        status=503,
        content_type="text/plain",
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        env = os.environ.copy()
        env["SNAP_DIR"] = tmpdir
        env["MERCURY_BINARY"] = binary_path
        env["MERCURY_ARGS_EXTRA"] = json.dumps(["--header.X-Test=custom"])
        result = subprocess.run(
            [str(MERCURY_HOOK), "--url", test_url],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        assert result.returncode == 1
        record = parse_jsonl_output(result.stdout)
        assert record is not None, result.stdout
        assert record["status"] == "failed"
        assert "TypeError: $.html is not a function" in result.stderr
        assert "saved the requested page only" not in result.stderr
        assert not (Path(tmpdir) / "mercury" / "content.html").exists()


def test_large_saved_github_releases_preserves_article_and_code(tmp_path):
    """Real release DOM whitespace must not exhaust the ordinary capture deadline."""
    binary = require_mercury_binary()
    captured = lzma.decompress(
        (CAPTURE_FIXTURES / "github-archivebox-releases-dom.html.xz").read_bytes(),
    )
    assert len(captured) > 16_000_000
    source = tmp_path / "dom" / "output.html"
    source.parent.mkdir()
    source.write_bytes(captured)
    result = subprocess.run(
        [
            str(MERCURY_HOOK),
            "--url",
            "https://github.com/ArchiveBox/ArchiveBox/releases",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "MERCURY_BINARY": binary,
            "MERCURY_TIMEOUT": "120",
            "TIMEOUT": "120",
        },
        capture_output=True,
        text=True,
        timeout=125,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record is not None and record["status"] == "succeeded", result.stdout
    content = (tmp_path / "mercury/content.html").read_text()
    text = (tmp_path / "mercury/content.txt").read_text()
    metadata = json.loads((tmp_path / "mercury/article.json").read_text())
    assert metadata["title"] == "Releases · ArchiveBox/ArchiveBox"
    assert metadata["word_count"] > 600
    assert "ArchiveBox 0.9 brings an entirely new archiving engine" in text
    assert "It's been a long time since our last major release back in 2024!" in text
    assert "docker compose run archivebox update --migrate-only" in text
    assert "<pre" in content and "<code" in content
    assert source.read_bytes() == captured


def test_captured_original_article_keeps_complete_body(tmp_path):
    source = gzip.decompress(
        (CAPTURE_FIXTURES / "techcrunch-infinite-scroll-before.html.gz").read_bytes(),
    )
    (tmp_path / "dom").mkdir()
    saved = tmp_path / "dom" / "output.html"
    saved.write_bytes(source)
    result = subprocess.run(
        [
            str(MERCURY_HOOK),
            "--url",
            "https://techcrunch.com/2026/06/30/the-father-of-the-internet-is-finally-retiring/",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record is not None, result.stdout
    assert record["status"] == "succeeded", result.stdout
    assert saved.read_bytes() == source
    expected = json.loads(
        (CAPTURE_FIXTURES / "techcrunch-original-article.json").read_text(),
    )
    assert (tmp_path / "mercury/content.txt").read_text() == expected
    metadata = json.loads((tmp_path / "mercury/article.json").read_text())
    assert metadata["author"] == "Tim Fernholz"
    assert "Father of the Internet" in metadata["title"]


def test_overflow_clipped_article_keeps_complete_body(tmp_path):
    source = gzip.decompress(
        (CAPTURE_FIXTURES / "posthog-sql-parser-dom.html.gz").read_bytes(),
    )
    saved = tmp_path / "dom" / "output.html"
    saved.parent.mkdir()
    saved.write_bytes(source)
    result = subprocess.run(
        [str(MERCURY_HOOK), "--url", "https://posthog.com/blog/sql-parser"],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "MERCURY_BINARY": require_mercury_binary(),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout
    text = (tmp_path / "mercury/content.txt").read_text()
    paragraphs = json.loads(
        (CAPTURE_FIXTURES / "posthog-sql-parser-paragraphs.json").read_text(),
    )
    assert len(paragraphs) == 42
    for paragraph in paragraphs:
        assert paragraph in text, paragraph
    assert "Legally-required cookie banner" not in text
    metadata = json.loads((tmp_path / "mercury/article.json").read_text())
    assert (
        metadata["title"]
        == "I wrote a 70x faster SQL parser while barely looking at the code"
    )
    assert saved.read_bytes() == source


def test_hidden_alert_does_not_replace_captured_issue_body(tmp_path):
    source = gzip.decompress(
        (CAPTURE_FIXTURES / "github-issue-2272-dom.html.gz").read_bytes(),
    )
    saved = tmp_path / "dom" / "output.html"
    saved.parent.mkdir()
    saved.write_bytes(source)
    result = subprocess.run(
        [
            str(MERCURY_HOOK),
            "--url",
            "https://github.com/browserbase/stagehand/issues/2272",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "MERCURY_BINARY": require_mercury_binary(),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout
    expected = json.loads(
        (CAPTURE_FIXTURES / "github-issue-2272-text.json").read_text(),
    )
    text = (tmp_path / "mercury/content.txt").read_text()
    assert re.sub(r"\s+", " ", text).strip() == expected
    assert saved.read_bytes() == source


@pytest.mark.parametrize("state", [None, "until-found", "UNTIL-FOUND"])
def test_hidden_state_preserves_visible_and_findable_article_content(tmp_path, state):
    paragraphs = [
        f"Article paragraph {index} explains the complete finding, with several sentences and important details. "
        "The article must remain available for reading and searching in the saved document."
        for index in range(4)
    ]
    attribute = "" if state is None else f' hidden="{state}"'
    source = (
        "<!doctype html><title>Findable article</title><article>"
        + "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs)
        + f"<div{attribute}><p>Findable explanation retains its meaningful details alongside the visible article.</p></div>"
        + "</article>"
        + "<div hidden><p>Hidden alert should never replace the actual article.</p></div>"
    )
    saved = tmp_path / "dom" / "output.html"
    saved.parent.mkdir()
    saved.write_text(source)
    result = subprocess.run(
        [str(MERCURY_HOOK), "--url", "https://example.com/article"],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "MERCURY_BINARY": require_mercury_binary(),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout
    text = (tmp_path / "mercury/content.txt").read_text()
    for paragraph in paragraphs:
        assert paragraph in text
    assert "Findable explanation retains its meaningful details" in text
    assert "Hidden alert" not in text
    assert saved.read_text() == source


def test_overflow_clipping_preserves_hidden_and_sidebar_exclusion(tmp_path):
    paragraphs = [
        f"Visible paragraph {index} explains a complete native article, with enough prose to exercise the parser's ordinary scoring. "
        "Layout clipping controls the scroll container while the article itself remains visible and readable."
        for index in range(4)
    ]
    source = (
        "<!doctype html><title>Clipped article</title><div class='overflow-hidden'><article>"
        + "".join(f"<p>{paragraph}</p>" for paragraph in paragraphs)
        + "</article></div>"
        + "".join(
            f"<div class='{classes}'>"
            + "<p>Unwanted navigation and hidden promotional text must never replace the visible article.</p>"
            * 12
            + "</div>"
            for classes in ("hidden", "sidebar", "overflow-hidden hidden")
        )
    )
    saved = tmp_path / "dom" / "output.html"
    saved.parent.mkdir()
    saved.write_text(source)
    result = subprocess.run(
        [str(MERCURY_HOOK), "--url", "https://example.com/article"],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "MERCURY_BINARY": require_mercury_binary(),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    text = (tmp_path / "mercury/content.txt").read_text()
    for paragraph in paragraphs:
        assert paragraph in text
    assert "Unwanted navigation" not in text
    assert saved.read_text() == source


def test_saved_reddit_thread_keeps_post_and_nested_replies(tmp_path):
    # A removed post can still have an entire conversation, even when
    # Mercury's generic paragraph scorer only finds the author's avatar.
    saved = tmp_path / "dom" / "output.html"
    saved.parent.mkdir()
    source = """<!doctype html><title>Discussion</title>
        <shreddit-post>
          <div slot="credit-bar"><img src="/avatar.png"></div>
          <h1 slot="title">Archiving a discussion</h1>
          <div slot="post-removed-banner">Post removed</div>
        </shreddit-post>
        <shreddit-comment-tree>
          <shreddit-comment>
            <div slot="comment"><p>Save the original discussion.</p></div>
            <shreddit-comment>
              <div slot="comment"><p>Keep the <a href="/wiki">linked wiki</a> too.</p></div>
            </shreddit-comment>
          </shreddit-comment>
        </shreddit-comment-tree>
        <aside>More communities</aside>"""
    saved.write_text(source)
    result = subprocess.run(
        [str(MERCURY_HOOK), "--url", "https://www.reddit.com/r/ArchiveBox/comments/"],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "MERCURY_BINARY": require_mercury_binary(),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record is not None, result.stdout
    assert record["status"] == "succeeded", record
    content = (tmp_path / "mercury/content.html").read_text()
    text = (tmp_path / "mercury/content.txt").read_text()
    assert "Post removed" in text
    assert "Save the original discussion." in text
    assert text.count("linked wiki") == 1
    assert 'href="https://www.reddit.com/wiki"' in content
    assert "More communities" not in text
    assert "avatar.png" not in content
    assert saved.read_text() == source


def test_saved_article_keeps_short_body_next_to_inline_script(tmp_path):
    saved = tmp_path / "dom" / "output.html"
    saved.parent.mkdir()
    # On a short article Mercury scores the original HTML again. A sidebar's
    # embedded page state can outscore every visible paragraph on that pass.
    related = "Explore more items, see the catalog, or browse related news. " * 1000
    source = (
        '<html><head><title>Recording a page</title></head><body><div id="app">'
        "<article><h1>Recording a page</h1><p>Save the page, then open the archive.</p>"
        "<p>Check the saved file.</p></article></div>"
        '<div class="related"><div><script>window.pageState = {"description":"'
        + related
        + '"};</script><style>.item {display: block;}</style></div></div></body></html>'
    )
    saved.write_text(source)
    result = subprocess.run(
        [str(MERCURY_HOOK), "--url", "https://archivebox.io/"],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "MERCURY_BINARY": require_mercury_binary(),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record is not None, result.stdout
    assert record["status"] == "succeeded", record
    text = (tmp_path / "mercury/content.txt").read_text()
    assert "Save the page, then open the archive." in text
    assert "Check the saved file." in text
    assert "Explore more items" not in text
    assert saved.read_text() == source


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
