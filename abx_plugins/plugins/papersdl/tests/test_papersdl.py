"""
Integration tests for papersdl plugin

Tests verify:
1. Hook script exists
2. Dependencies installed via validation hooks
3. Verify deps with abxpkg
4. Paper extraction works on paper URLs
5. JSONL output is correct
6. Config options work
7. Handles non-paper URLs gracefully
"""

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
import pytest

from abx_plugins.plugins.base.testing import (
    install_required_binary_from_config,
    parse_jsonl_output,
)

PLUGIN_DIR = Path(__file__).parent.parent
_PAPERSDL_HOOK = next(PLUGIN_DIR.glob("on_Snapshot__*_papersdl.*"), None)
if _PAPERSDL_HOOK is None:
    raise FileNotFoundError(f"Hook not found in {PLUGIN_DIR}")
PAPERSDL_HOOK = _PAPERSDL_HOOK
TEST_URL = "https://archivebox.io/tests/"

# Module-level cache for binary path
_papersdl_binary_path = None
_papersdl_install_error = None
_papersdl_lib_root = None


def check_papersdl_proxy_environment(tmp_path, no_proxy):
    binary = require_papersdl_binary()
    # A closed real port proves the CLI uses the configured proxy rather than
    # silently making a direct request. NO_PROXY must still allow direct access.
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        proxy = f"http://127.0.0.1:{unavailable.getsockname()[1]}"
    result = subprocess.run(
        [
            binary,
            "-v",
            "fetch",
            "10.21105/joss.01112",
            "--providers",
            "unpaywall",
            "--output",
            str(tmp_path),
        ],
        env={
            **os.environ,
            "PYTHONPATH": str(PLUGIN_DIR / "papers-dl-patches"),
            "UNPAYWALL_EMAIL": "unpaywall-papersdl@archivebox.io",
            "HTTP_PROXY": proxy,
            "HTTPS_PROXY": proxy,
            "http_proxy": proxy,
            "https_proxy": proxy,
            "NO_PROXY": no_proxy,
            "no_proxy": no_proxy,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    pdfs = list(tmp_path.glob("*.pdf"))
    if no_proxy:
        assert result.returncode == 0, result.stdout + result.stderr
        assert len(pdfs) == 1, result.stdout + result.stderr
        assert pdfs[0].read_bytes().startswith(b"%PDF-")
        assert pdfs[0].stat().st_size > 10000
    else:
        assert result.returncode != 0, result.stdout + result.stderr
        assert "ClientProxyConnectionError" in result.stderr, result.stderr
        assert "Cannot connect to host 127.0.0.1" in result.stderr, result.stderr
        assert not pdfs, pdfs


def check_provider_connection_failure(tmp_path, providers):
    binary = require_papersdl_binary()
    # Close before connecting: a bound, non-listening socket can time out on macOS.
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{unavailable.getsockname()[1]}/10.21105/joss.01112"
    result = subprocess.run(
        [
            binary,
            "-v",
            "fetch",
            url,
            "--providers",
            providers,
            "--output",
            str(tmp_path),
        ],
        env={
            **os.environ,
            "PYTHONPATH": str(PLUGIN_DIR / "papers-dl-patches"),
            "UNPAYWALL_EMAIL": "unpaywall-papersdl@archivebox.io",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    pdfs = list(tmp_path.glob("*.pdf"))
    if providers.startswith("scidb"):
        # Retired names must not trigger either the old provider or the
        # directory lookup used to resolve unknown mirror names.
        assert "scidb is disabled" in result.stderr
        assert "Cannot connect to host 127.0.0.1" not in result.stderr
        assert "matching scihub urls" not in result.stderr
        assert "annas-archive" not in result.stderr
    else:
        assert "Cannot connect to host 127.0.0.1" in result.stderr
    if providers in {"publisher", "scidb"}:
        assert result.returncode != 0, result.stdout + result.stderr
        assert "No papers found" not in result.stdout
        assert not pdfs
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Successfully downloaded paper" in result.stdout
        assert len(pdfs) == 1
        assert pdfs[0].read_bytes().startswith(b"%PDF-")
        assert pdfs[0].stat().st_size > 10000


def test_papersdl_does_not_refetch_failed_document(
    tmp_path,
    httpserver,
    ensure_chrome_test_prereqs,
):
    from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
        CHROME_NAVIGATE_HOOK,
        chrome_session,
    )

    binary = require_papersdl_binary()
    url = httpserver.url_for("/article")
    with chrome_session(tmp_path, test_url=url, navigate=False, timeout=30) as (
        _,
        _,
        chrome,
        env,
    ):
        httpserver.stop()
        try:
            navigation = subprocess.run(
                [str(CHROME_NAVIGATE_HOOK), f"--url={url}"],
                cwd=chrome,
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )
        finally:
            httpserver.start()
        assert navigation.returncode != 0, navigation.stdout
        recorded = json.loads((chrome / "navigation.json").read_text())
        assert "ERR_CONNECTION_REFUSED" in recorded["error"], recorded
        assert recorded["status"] is None, recorded
        assert recorded["url"] == url
        assert httpserver.url_for("/article") == url
        body = "<html><body><article>No paper citations in this article.</article></body></html>"
        httpserver.expect_request("/article").respond_with_data(
            body,
            content_type="text/html",
        )
        httpserver.expect_request("/other").respond_with_data(
            body,
            content_type="text/html",
        )

        def run(source_url):
            result = subprocess.run(
                [str(PAPERSDL_HOOK), f"--url={source_url}"],
                cwd=chrome.parent,
                env={**env, "PAPERSDL_BINARY": binary},
                capture_output=True,
                text=True,
                timeout=20,
            )
            assert result.returncode == 0, result.stderr
            assert parse_jsonl_output(result.stdout) == {
                "type": "ArchiveResult",
                "status": "noresults",
                "output_str": "No papers found",
            }

        run(url)
        assert not httpserver.log, "Paper discovery retried the failed capture"
        # A failed capture of another URL does not suppress standalone discovery.
        run(httpserver.url_for("/other"))
        assert len(httpserver.log) == 1
        assert httpserver.log[0][0].path == "/other"
        # Saved source still wins over the failed browser navigation.
        source = chrome.parent / "dom/output.html"
        source.parent.mkdir(exist_ok=True)
        source.write_text(body)
        run(url)
        assert len(httpserver.log) == 1


def require_papersdl_binary() -> str:
    """Return papers-dl binary path or fail with actionable context."""
    binary_path = get_papersdl_binary_path()
    assert binary_path, (
        "papers-dl dependency resolution failed. required_binaries must resolve the real papers-dl package "
        f"from PyPI. {_papersdl_install_error or ''}".strip()
    )
    assert Path(binary_path).is_file(), f"papers-dl binary path invalid: {binary_path}"
    return binary_path


def get_papersdl_binary_path():
    """Get the installed papers-dl binary path from cache or by installing with abxpkg."""
    global _papersdl_binary_path, _papersdl_install_error, _papersdl_lib_root
    if _papersdl_binary_path and Path(_papersdl_binary_path).is_file():
        return _papersdl_binary_path

    if not _papersdl_lib_root:
        _papersdl_lib_root = tempfile.mkdtemp(prefix="papersdl-lib-")

    env = os.environ.copy()
    env["ABXPKG_LIB_DIR"] = str(Path(_papersdl_lib_root))

    try:
        loaded = install_required_binary_from_config(PLUGIN_DIR, "papers-dl", env=env)
    except Exception as err:
        _papersdl_install_error = f"abxpkg install failed: {err}"
        return None

    _papersdl_binary_path = str(loaded.loaded_abspath or "")
    return _papersdl_binary_path or None


@pytest.mark.parametrize("command", ["parse", "fetch"])
def test_citations_without_downloads_do_not_load_pdf_libraries(command):
    """Parsing and provider misses run before there are PDF bytes to inspect."""
    doi = "10.21105/joss.01112"
    args = (
        ["parse", "--match", "doi", "--format", "jsonl"]
        if command == "parse"
        else ["fetch", doi, "--providers", "arxiv"]
    )
    result = subprocess.run(
        [require_papersdl_binary(), *args],
        env={
            **os.environ,
            "PYTHONPATH": str(PLUGIN_DIR / "papers-dl-patches"),
            "PYTHONPROFILEIMPORTTIME": "1",
        },
        input=doi,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    imports = {
        line.rsplit("|", 1)[-1].strip()
        for line in result.stderr.splitlines()
        if line.startswith("import time:")
    }
    assert "papers_dl" in imports
    assert imports.isdisjoint({"pdf2doi", "fitz", "pymupdf"})
    if command == "parse":
        assert json.loads(result.stdout) == {"id": doi, "type": "doi"}
        assert "fetch.fetch" not in imports
    else:
        assert result.stdout.strip() == "No papers found"


def test_parse_jsonl_empty_and_unreadable_input(tmp_path):
    command = [require_papersdl_binary(), "parse", "--format", "jsonl"]
    env = {**os.environ, "PYTHONPATH": str(PLUGIN_DIR / "papers-dl-patches")}
    empty = subprocess.run(
        command,
        env=env,
        capture_output=True,
        input="",
        text=True,
        timeout=30,
    )
    assert empty.returncode == 0, empty.stderr
    assert empty.stdout == ""
    unreadable = subprocess.run(
        [*command, "--path", str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert unreadable.returncode != 0
    assert unreadable.stdout == ""
    assert "IsADirectoryError" in unreadable.stderr


@pytest.mark.parametrize("provider", ["publisher,", "unknown"])
def test_reject_invalid_provider_selection(provider):
    result = subprocess.run(
        [
            require_papersdl_binary(),
            "fetch",
            "10.21105/joss.01112",
            "--providers",
            provider,
        ],
        env={**os.environ, "PYTHONPATH": str(PLUGIN_DIR / "papers-dl-patches")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "Unknown provider" in result.stderr


def test_hook_script_exists():
    """Verify on_Snapshot hook exists."""
    assert PAPERSDL_HOOK.exists(), f"Hook not found: {PAPERSDL_HOOK}"


def test_wayback_timestamp_is_not_a_paper_identifier(tmp_path):
    """A real archived citation from Wikipedia must not become a bogus DOI."""
    (tmp_path / "dom").mkdir()
    (tmp_path / "dom/output.html").write_text(
        '<a href="https://web.archive.org/web/20100105152318/http://www.networkcomputing.com/1119/1119f1products_5.html">'
        "Network Computing</a>",
    )
    result = subprocess.run(
        [str(PAPERSDL_HOOK), "--url=https://en.wikipedia.org/wiki/Network_switch"],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "PAPERSDL_BINARY": require_papersdl_binary(),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert parse_jsonl_output(result.stdout) == {
        "type": "ArchiveResult",
        "status": "noresults",
        "output_str": "No papers found",
    }, result.stderr
    assert "Downloading paper:" not in result.stderr
    assert not list((tmp_path / "papersdl").glob("*.pdf"))


def test_verify_deps_with_abxpkg():
    """Verify papers-dl is installed by calling the REAL installation hooks."""
    binary_path = require_papersdl_binary()
    assert Path(binary_path).is_file(), (
        f"Binary path must be a valid file: {binary_path}"
    )
    help_result = subprocess.run(
        [binary_path, "--help"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert help_result.returncode == 0, (
        f"Installed papers-dl CLI must be runnable: stdout={help_result.stdout[:400]} "
        f"stderr={help_result.stderr[:400]}"
    )


def test_papersdl_replaces_cached_vulnerable_trust_bundle(tmp_path):
    from abx_plugins.plugins.base.utils import load_required_binary

    config = json.loads((PLUGIN_DIR / "config.json").read_text())
    current = config["required_binaries"][0]
    # The Chrome fixture puts a shared env/bin on PATH. Exercise the uv cache
    # in this test's lib even when an earlier capture installed papers-dl.
    current["binproviders"] = "uv"
    previous = json.loads(json.dumps(current))
    args = previous["overrides"]["uv"]["install_args"]
    args[args.index("certifi==2026.11.20")] = "certifi==2024.2.2"
    env = {**os.environ, "ABXPKG_LIB_DIR": str(tmp_path / "lib")}
    for declaration, expected in ((previous, "2024.2.2"), (current, "2026.11.20")):
        loaded = load_required_binary(
            declaration,
            config={**env, "PAPERSDL_BINARY": "papers-dl"},
            environ=env,
            install=True,
        )
        binary = Path(loaded.loaded_abspath).resolve()
        assert binary.is_relative_to(tmp_path / "lib")
        result = subprocess.run(
            [
                "uv",
                "run",
                "--no-project",
                "--no-sync",
                "--python",
                str(binary.with_name("python")),
                "python",
                # Ignore pytest's PYTHONPATH so we inspect the papers-dl venv.
                "-I",
                "-c",
                "import importlib.metadata; print(importlib.metadata.version('certifi'))",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected


def test_installed_papersdl_uses_patched_dependencies():
    binary = Path(require_papersdl_binary()).resolve()
    result = subprocess.run(
        [
            "uv",
            "run",
            "--no-project",
            "--no-sync",
            "--python",
            str(binary.with_name("python")),
            "python",
            "-I",
            "-c",
            """
import importlib.metadata
import ssl
import certifi
versions = {name: importlib.metadata.version(name) for name in
            ('certifi', 'cryptography', 'requests', 'urllib3', 'pdfminer.six', 'pypdf')}
print(versions)
assert versions['certifi'] == '2026.11.20'
assert versions['cryptography'] == '51.0.1'
assert versions['requests'] == '2.34.2'
assert versions['urllib3'] == '2.8.1'
assert versions['pdfminer.six'] == '20260107'
assert versions['pypdf'] == '7.4.2'
context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
context.load_verify_locations(cafile=certifi.where())
assert context.get_ca_certs()
assert not any(value == 'emSign ECC Root CA - G3'
               for cert in context.get_ca_certs()
               for rdn in cert['subject'] for _, value in rdn)
""",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_config_save_papersdl_false_skips():
    """Test that PAPERSDL_ENABLED=False exits without emitting JSONL."""
    with tempfile.TemporaryDirectory() as tmpdir:
        env = os.environ.copy()
        env["PAPERSDL_ENABLED"] = "False"

        result = subprocess.run(
            [
                str(PAPERSDL_HOOK),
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

        # Feature disabled should emit skipped JSONL
        assert "Skipping" in result.stderr or "False" in result.stderr, (
            "Should log skip reason to stderr"
        )

        result_json = parse_jsonl_output(result.stdout)
        assert result_json, "Expected skipped JSONL output"
        assert result_json["status"] == "skipped", result_json
        assert result_json["output_str"] == "PAPERSDL_ENABLED=False", result_json


@pytest.mark.parametrize("requested_suffix", ["", "e"])
@pytest.mark.parametrize("direct_pdf", [False, True])
def test_download_checks_pdf_declared_doi(
    tmp_path,
    httpserver,
    requested_suffix,
    direct_pdf,
):
    """A correction cites the original DOI but is a different document."""
    original_doi = "10.5555/abx-papersdl-original"
    declared_doi = original_doi + "e"
    pdf_bytes = (Path(__file__).parent / "fixtures/correction.pdf").read_bytes()
    assert pdf_bytes.startswith(b"%PDF-")
    requested_doi = original_doi + requested_suffix
    if direct_pdf:
        httpserver.expect_request("/" + requested_doi).respond_with_data(
            pdf_bytes,
            content_type="application/octet-stream",
        )
    else:
        httpserver.expect_request("/" + requested_doi).respond_with_data(
            '<html><head><meta name="citation_pdf_url" content="/paper.pdf"></head></html>',
            content_type="text/html",
        )
        httpserver.expect_request("/paper.pdf").respond_with_data(
            pdf_bytes,
            content_type="application/pdf",
        )
    result = subprocess.run(
        [
            require_papersdl_binary(),
            "fetch",
            httpserver.url_for("/" + requested_doi),
            "--providers",
            "publisher",
            "--output",
            str(tmp_path),
        ],
        env={**os.environ, "PYTHONPATH": str(PLUGIN_DIR / "papers-dl-patches")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    pdfs = list(tmp_path.glob("*.pdf"))
    assert len(pdfs) == 1, result.stdout + result.stderr
    assert pdfs[0].read_bytes() == pdf_bytes
    assert [req.path for req, _ in httpserver.log] == (
        ["/" + requested_doi] if direct_pdf else ["/" + requested_doi, "/paper.pdf"]
    )
    if requested_suffix:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Successfully downloaded paper" in result.stdout
    else:
        assert result.returncode != 0, result.stdout + result.stderr
        assert "Successfully downloaded paper" not in result.stdout
        assert (
            f"PDF declares DOI {declared_doi}, requested {original_doi}"
            in result.stderr
        )
        assert pdfs[0].stem == hashlib.md5(pdf_bytes).hexdigest()


def test_fetches_non_ascii_article_url(tmp_path, httpserver):
    """A page URL like /über must be fetched, not crash http.client's ASCII encode."""
    httpserver.expect_request("/über/artikel").respond_with_data(
        "<html><body><p>No citations here.</p></body></html>",
        content_type="text/html; charset=utf-8",
    )
    result = subprocess.run(
        [str(PAPERSDL_HOOK), "--url", httpserver.url_for("/über/artikel")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PAPERSDL_BINARY": require_papersdl_binary(),
            "SNAP_DIR": str(tmp_path),
        },
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert parse_jsonl_output(result.stdout) == {
        "type": "ArchiveResult",
        "status": "noresults",
        "output_str": "No papers found",
    }, result.stdout + result.stderr
    assert [request.environ["REQUEST_URI"] for request, _ in httpserver.log] == [
        "/%C3%BCber/artikel",
    ]


def test_reports_cited_papers_that_could_not_be_downloaded(tmp_path, httpserver):
    """A cited paper with no downloadable PDF is not 'No papers found'."""
    doi = "10.5555/abx-papersdl-undownloadable"
    httpserver.expect_request("/news/article").respond_with_data(
        f'<html><body><p>A study <a href="https://doi.org/{doi}">reported today</a>.</p></body></html>',
        content_type="text/html; charset=utf-8",
    )
    result = subprocess.run(
        [str(PAPERSDL_HOOK), "--url", httpserver.url_for("/news/article")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PAPERSDL_BINARY": require_papersdl_binary(),
            "PAPERSDL_TIMEOUT": "120",
            # The synthetic DOI has no arXiv ID. Keep live provider checks separate.
            "PAPERSDL_ARGS_EXTRA": '["--providers", "arxiv"]',
            "SNAP_DIR": str(tmp_path),
        },
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Downloading paper: {doi}" in result.stderr, result.stderr
    assert parse_jsonl_output(result.stdout) == {
        "type": "ArchiveResult",
        "status": "noresults",
        "output_str": f"Found 1 paper, none downloadable: {doi}",
    }, result.stdout + result.stderr
    assert not list((tmp_path / "papersdl").glob("*.pdf"))


def test_definition_list_keeps_citation_text_separate(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import runpy, sys; "
                "parser = runpy.run_path(sys.argv[1])['PaperReferences'](); "
                "parser.feed(sys.stdin.read()); "
                "print(''.join(parser.text))"
            ),
            str(PAPERSDL_HOOK.resolve()),
        ],
        cwd=tmp_path,
        input=(
            '<a href="https://doi.org/10.6028/jres.126.014">10.6028/jres.126.014</a>'
            "<svg><title>(link is external)</title></svg>"
            "<dl><dt>DOI:</dt><dd><a>10.18653/v1/<em>D19-5409</em></a></dd>"
            "<dt>Bibkey:</dt><dd><button>gliwa-etal-2019-samsum</button></dd></dl>"
        ),
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                filter(
                    None,
                    [str(PLUGIN_DIR.parents[2]), os.environ.get("PYTHONPATH")],
                ),
            ),
            "SNAP_DIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert result.stdout.split() == [
        "10.6028/jres.126.014",
        "(link",
        "is",
        "external)",
        "DOI:",
        "10.18653/v1/D19-5409",
        "Bibkey:",
        "gliwa-etal-2019-samsum",
    ]


def test_citation_markup_does_not_create_extra_provider_searches(tmp_path):
    # Fragments from ACM, Nature, PMC, bioRxiv and Zenodo. Check the actual
    # fetches because deduplication happens after both URL and text parsing.
    (tmp_path / "dom").mkdir()
    (tmp_path / "dom/output.html").write_text(
        '<span class="doi">10.1145/3727123</span><span><b class="volume bold">9</b>'
        '<span class="issue">:2</span></span><span class="page-range">(1-36)</span>'
        '<span class="pub-date">Online publication date: 3-Jun-2025</span>'
        '<a href="https://doi.org/10.1145/3727123">10.1145/3727123</a>'
        "<svg><title>(link is external)</title></svg>"
        '<a href="https://scholar.google.com/scholar_lookup?doi=10.1002%2Fana.25642&amp;volume=87">Scholar</a>'
        '<a href="https://doi.org/10.1002/pds.1926">10.1002/pds.1926</a>'
        '<a href="?pmid=20681003&amp;doi=10.1002/pds.1926&amp;">PubMed</a>'
        "<svg><text>doi:10.1371/journal.pone.0033693</text><text>Editor:</text>"
        "<text>doi:10.1371/journal.pone.0033693.g002</text><text>Effects of Methylphenidate</text></svg>"
        "<p>10.1021/ci300367a<sup>31</sup></p>"
        "<p>10.1021/ci300367a<span>(link is external)</span></p>"
        "<p>10.1016/<span>S0021-8502(99)00536-4</span></p>"
        '<a href="/lookup/suppl/doi:10.1073/pnas.2217864120/-/DCSupplemental">Supplement</a>'
        '<a href="/content/10.1101/837526v1-0" rel="next">Next</a>'
        "<p>10.18653/v1/<em>D19-5409</em><button>Copy</button></p>"
        '<a href="/art%3A10.1038%2Fs43587-021-00138-z/MediaObjects/43587_2021_138_MOESM1_ESM.pdf">Supplement</a>'
        '<link rel="alternate" href="/content/10.1101/2020.05.27.117226v1.full.pdf">'
        '<a href="/content/10.1101/2020.05.27.117226v1.article-metrics">Metrics</a>'
        '<a href="/content/10.1101/2020.05.27.117226v4">Latest</a>'
        "<pre>[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.4805461.svg)]"
        "(https://doi.org/10.5281/zenodo.4805461)</pre>",
    )
    result = subprocess.run(
        [str(PAPERSDL_HOOK), "--url", "https://dl.acm.org/citation.cfm?id=796390"],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "PAPERSDL_BINARY": require_papersdl_binary(),
            # Exercise discovery without depending on PDF availability.
            "PAPERSDL_ARGS_EXTRA": '["--providers", "arxiv"]',
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    expected = {
        "10.1371/journal.pone.0033693",
        "10.1371/journal.pone.0033693.g002",
        "10.1016/s0021-8502(99)00536-4",
        "10.1073/pnas.2217864120",
        "10.1101/837526v1",
        "10.1145/3727123",
        "10.1002/ana.25642",
        "10.1002/pds.1926",
        "10.1021/ci300367a",
        "10.18653/v1/d19-5409",
        "10.1038/s43587-021-00138-z",
        "10.1101/2020.05.27.117226v1",
        "10.1101/2020.05.27.117226v4",
        "10.5281/zenodo.4805461",
    }
    assert sorted(re.findall(r"Downloading paper: (\S+)", result.stderr)) == sorted(
        expected,
    )
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "noresults"


def test_versioned_preprint_urls_do_not_require_metadata_discovery():
    """An explicit preprint version already identifies the download endpoint."""
    binary = Path(require_papersdl_binary()).resolve()
    result = subprocess.run(
        [
            "uv",
            "run",
            "--no-project",
            "--no-sync",
            "--python",
            str(binary.with_name("python")),
            "python",
            "-c",
            """
import asyncio
import aiohttp
from providers.biorxiv import get_urls

async def main():
    requests = []
    trace = aiohttp.TraceConfig()
    async def record_request(session, context, params):
        requests.append(str(params.url))
    trace.on_request_start.append(record_request)
    async with aiohttp.ClientSession(trace_configs=[trace]) as session:
        for server, identifier in [
            ('biorxiv', '10.1101/833400v1.full.pdf'),
            ('biorxiv', '10.1101/833400v1.abstract'),
            ('medrxiv', '10.1101/2020.02.24.20027201v2'),
        ]:
            url = f'https://www.{server}.org/content/{identifier}'
            urls = await get_urls(session, url, server=server)
            expected = url.removesuffix('.full.pdf').removesuffix('.abstract') + '.full.pdf'
            assert not requests, requests
            assert urls == [expected], urls

asyncio.run(main())
""",
        ],
        env={**os.environ, "PYTHONPATH": str(PLUGIN_DIR / "papers-dl-patches")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_arxiv_provider_uses_canonical_pdf_urls():
    """The real provider removes citation labels without losing arXiv versions."""
    binary = Path(require_papersdl_binary()).resolve()
    result = subprocess.run(
        [
            "uv",
            "run",
            "--no-project",
            "--no-sync",
            "--python",
            str(binary.with_name("python")),
            "python",
            "-c",
            """
import asyncio
from providers.arxiv import get_url

async def main():
    for identifier, expected in [
        ('arXiv:1706.03762', 'https://arxiv.org/pdf/1706.03762.pdf'),
        ('arxiv:1810.04805', 'https://arxiv.org/pdf/1810.04805.pdf'),
        ('ARXIV:1810.04805v2', 'https://arxiv.org/pdf/1810.04805v2.pdf'),
        ('arXiv:hep-th/9901001', 'https://arxiv.org/pdf/hep-th/9901001.pdf'),
        ('arXiv:math.GT/0309136v1', 'https://arxiv.org/pdf/math.GT/0309136v1.pdf'),
        ('10.1038/nature12373', None),
    ]:
        actual = await get_url(identifier)
        assert actual == expected, (identifier, actual, expected)

asyncio.run(main())
""",
        ],
        env={
            **os.environ,
            "PYTHONPATH": str(PLUGIN_DIR / "papers-dl-patches"),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def test_science_brain_sleep_article_discovers_primary_citation(tmp_path):
    """Keep the exact real archived news markup and assert its primary DOI."""
    import shutil

    doi = "10.1016/j.cell.2024.11.027"
    (tmp_path / "dom").mkdir()
    shutil.copyfile(
        PLUGIN_DIR / "tests/fixtures/science-brain-sleep-citation.html",
        tmp_path / "dom/output.html",
    )
    result = subprocess.run(
        [
            str(PAPERSDL_HOOK),
            "--url",
            "https://www.science.org/content/article/scientists-uncover-how-brain-washes-itself-during-sleep",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "PAPERSDL_BINARY": require_papersdl_binary(),
            "PAPERSDL_ARGS_EXTRA": '["--providers", "arxiv"]',
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    # The article's actual DOI has no arXiv ID. Validate discovery independently
    # of the live manuscript mirrors, which may not have an accessible PDF.
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"Downloading paper: {doi}" in result.stderr
    assert parse_jsonl_output(result.stdout) == {
        "type": "ArchiveResult",
        "status": "noresults",
        "output_str": f"Found 1 paper, none downloadable: {doi}",
    }
    assert not list((tmp_path / "papersdl").glob("*.pdf"))


def test_discovered_publisher_pdf_outage_is_not_an_empty_search(tmp_path, httpserver):
    """Exercise real publisher discovery and download without external outages."""
    doi = "10.5555/abx-papersdl-unavailable"
    httpserver.expect_ordered_request(f"/{doi}").respond_with_data(
        '<html><head><meta name="citation_pdf_url" content="/paper.pdf"></head></html>',
        content_type="text/html",
    )
    httpserver.expect_ordered_request("/paper.pdf").respond_with_data(
        "Service unavailable",
        status=503,
    )
    result = subprocess.run(
        [
            require_papersdl_binary(),
            "fetch",
            httpserver.url_for(f"/{doi}"),
            "--providers",
            "publisher",
            "--output",
            str(tmp_path),
        ],
        env={**os.environ, "PYTHONPATH": str(PLUGIN_DIR / "papers-dl-patches")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    httpserver.check_assertions()
    assert result.returncode == 1, result.stdout + result.stderr
    assert (
        "No PDF downloaded; 1 provider request(s) failed (ClientResponseError)"
        in result.stderr
    )
    assert "No papers found" not in result.stdout
    assert not list(tmp_path.glob("*.pdf"))


# Keep local failure semantics in the release gate; the matching successful
# provider requests run in the public-provider workflow against real services.
@pytest.mark.parametrize("no_proxy", [""])
def test_papersdl_respects_proxy_environment(tmp_path, no_proxy):
    check_papersdl_proxy_environment(tmp_path, no_proxy)


@pytest.mark.parametrize("providers", ["publisher", "scidb"])
def test_provider_connection_failure_is_not_an_empty_search(tmp_path, providers):
    check_provider_connection_failure(tmp_path, providers)
