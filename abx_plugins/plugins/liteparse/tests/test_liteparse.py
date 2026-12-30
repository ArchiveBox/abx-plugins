# ci-runner: hosted
# The timeout test stops one parser while the other must finish 16 real PDFs.
# A CPU-capped worker can exhaust both parsers' budgets on healthy inputs.
"""
Integration tests for the liteparse plugin (lit v2+ CLI by LlamaIndex).

Tests verify:
1. Hook script exists
2. Crawl hook emits the correct BinaryRequest record for lit
3. required_binaries can resolve the lit binary via npm
4. Extraction runs end-to-end against a real PDF downloaded from the web
5. Multiple sources in pdf/ + responses/ are all processed
6. LITEPARSE_ENABLED=False short-circuits
7. Missing sources -> noresults
8. v2 OCR works end-to-end on a real scanned PDF
9. v2 OCR works end-to-end on a real PNG image
10. LITEPARSE_OCR_ENABLED=False suppresses the OCR pipeline
11. LITEPARSE_MIN_IMAGE_DIMENSION skips tiny images (favicons/thumbnails)
12. Documents under wget/<host>/... are auto-discovered

All network fixtures use real public URLs; nothing is mocked, faked, or stubbed.
"""

import json
import os
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path

import pytest
import requests

from abx_plugins.plugins.base.testing import (
    get_hydrated_required_binary,
    get_hydrated_required_binaries,
    install_required_binary_from_config,
    parse_jsonl_output,
)

PLUGIN_DIR = Path(__file__).parent.parent
PLUGINS_ROOT = PLUGIN_DIR.parent

_LITEPARSE_HOOK = next(PLUGIN_DIR.glob("on_Snapshot__*_liteparse.*"), None)
if _LITEPARSE_HOOK is None:
    raise FileNotFoundError(f"Snapshot hook not found in {PLUGIN_DIR}")
LITEPARSE_HOOK = _LITEPARSE_HOOK

TEST_URL = "https://example.com"

# Real-world public PDFs/images with known, deterministic text. The exact
# strings asserted below are intrinsic to each file, so assertions remain
# meaningful across lit versions.
#
# PDF_URL_A (w3.org dummy.pdf):
#   native text "Dummy PDF file"
# PDF_URL_B (pdfobject.com sample.pdf):
#   native text "This is a simple PDF file. Fun fun fun."
#   "Lorem ipsum dolor sit amet, consectetuer adipiscing elit."
# PDF_URL_OCR (fscrawler test-ocr.pdf):
#   2-page scanned PDF requiring OCR
#   page 1: "This file contains some words."
#   page 2: "This second part of the text is in Page 2"
# IMAGE_URL_OCR (tesseract eurotext.png):
#   classic Tesseract test image; contains "quick brown fox jumps" + spammer@website.com
PDF_URL_A = "https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf"
PDF_URL_B = "https://pdfobject.com/pdf/sample.pdf"
PDF_URL_OCR = (
    "https://raw.githubusercontent.com/dadoonet/fscrawler/master/"
    "test-documents/src/main/resources/documents/test-ocr.pdf"
)
IMAGE_URL_OCR = "https://tesseract-ocr.github.io/tessdoc/images/eurotext.png"

# Module-level caches so we resolve each binary / download each fixture once
# per test session.
_liteparse_binary_path: str | None = None
_tesseract_binary_path: str | None = None
_imagemagick_binary_path: str | None = None
_tessdata_dir: str | None = None
_downloaded_cache: dict[str, bytes] = {}


@pytest.fixture(scope="module", autouse=True)
def liteparse_dependencies(tmp_path_factory):
    # The executable hook's shebang installs every declared dependency before
    # Python can check LITEPARSE_ENABLED. Provision through that same config
    # before measuring hook behavior; first-time package provisioning is not
    # part of a document extraction's timeout budget.
    # Enumerating the declarations also keeps setup complete when tools are added.
    previous_lib_dir = os.environ.get("ABXPKG_LIB_DIR")
    os.environ["ABXPKG_LIB_DIR"] = previous_lib_dir or str(
        tmp_path_factory.mktemp("liteparse_lib"),
    )
    try:
        for record in get_hydrated_required_binaries(PLUGIN_DIR):
            binary = install_required_binary_from_config(PLUGIN_DIR, record["name"])
            assert binary and binary.abspath, record
            assert Path(binary.abspath).is_file(), binary.abspath
        yield
    finally:
        if previous_lib_dir is None:
            os.environ.pop("ABXPKG_LIB_DIR", None)
        else:
            os.environ["ABXPKG_LIB_DIR"] = previous_lib_dir


def get_liteparse_binary_path() -> str | None:
    """Resolve lit v2 binary path from LiteParse required_binaries config."""
    global _liteparse_binary_path
    if _liteparse_binary_path and Path(_liteparse_binary_path).is_file():
        return _liteparse_binary_path

    binary = install_required_binary_from_config(PLUGIN_DIR, "lit")
    if binary and binary.abspath:
        _liteparse_binary_path = str(binary.abspath)
        return _liteparse_binary_path

    return None


def require_liteparse_binary() -> str:
    """Return lit binary path or fail with actionable context."""
    binary_path = get_liteparse_binary_path()
    assert binary_path, (
        "lit (LiteParse) dependency resolution failed. required_binaries should resolve "
        "the binary automatically in this test environment."
    )
    assert Path(binary_path).is_file(), f"lit binary path invalid: {binary_path}"
    return binary_path


def install_tesseract_binary() -> str:
    """Auto-install tesseract via abxpkg (brew on macOS, apt on Linux).

    Mirrors the ``required_binaries`` declaration in the plugin's config.json
    so the test exercises the exact resolution path that runs in production.
    Hard-fails if abxpkg can't install — tests are expected to work in CI on
    Linux and macOS without manual setup.
    """
    global _tesseract_binary_path
    if _tesseract_binary_path and Path(_tesseract_binary_path).is_file():
        return _tesseract_binary_path

    binary = install_required_binary_from_config(PLUGIN_DIR, "tesseract")
    assert binary and binary.abspath, (
        "abxpkg failed to install tesseract via env/brew/apt — required_binaries "
        "auto-install must work on Linux and macOS CI without manual setup."
    )
    _tesseract_binary_path = str(binary.abspath)
    return _tesseract_binary_path


def install_imagemagick_binary() -> str:
    """Auto-install ImageMagick via abxpkg (brew on macOS, apt on Linux).

    Mirrors the ``required_binaries`` declaration in the plugin's config.json
    so image OCR tests cover the same dependency install path used by normal
    plugin preflight.
    """
    global _imagemagick_binary_path
    if _imagemagick_binary_path and Path(_imagemagick_binary_path).is_file():
        return _imagemagick_binary_path

    binary = install_required_binary_from_config(PLUGIN_DIR, "convert")
    assert binary and binary.abspath, (
        "abxpkg failed to install ImageMagick via env/brew/apt — "
        "required_binaries auto-install must work on Linux and macOS CI "
        "without manual setup."
    )
    _imagemagick_binary_path = str(binary.abspath)
    return _imagemagick_binary_path


def discover_tessdata_dir(tesseract_binary: str) -> str:
    """Ask the installed tesseract for its compiled-in tessdata path.

    Verifies that an ``eng.traineddata`` file actually exists there.
    Hard-fails if not — a successful tesseract install must always come with
    the English language data.
    """
    global _tessdata_dir
    if _tessdata_dir and (Path(_tessdata_dir) / "eng.traineddata").is_file():
        return _tessdata_dir

    proc = subprocess.run(
        [tesseract_binary, "--list-langs"],
        capture_output=True,
        text=True,
        timeout=10,
        env={**os.environ, "TESSDATA_PREFIX": ""},
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    import re as _re

    match = _re.search(r'available languages in "([^"]+)"', output)
    assert match, (
        f"Could not parse tessdata path from `tesseract --list-langs`: {output!r}"
    )
    path = Path(match.group(1).rstrip("/"))
    assert (path / "eng.traineddata").is_file(), (
        f"tesseract reports tessdata at {path} but eng.traineddata is missing. "
        f"On Debian/Ubuntu run: apt install tesseract-ocr-eng"
    )
    _tessdata_dir = str(path)
    return _tessdata_dir


def require_tessdata_dir() -> str:
    """Install tesseract via abxpkg and return its tessdata directory."""
    return discover_tessdata_dir(install_tesseract_binary())


def _download(url: str, *, expect_prefix: bytes | None = None) -> bytes:
    """Download a fixture once per session and cache the bytes in memory."""
    if url in _downloaded_cache:
        return _downloaded_cache[url]
    resp = requests.get(url, timeout=60)
    assert resp.status_code == 200, f"Failed to download {url}: HTTP {resp.status_code}"
    if expect_prefix is not None:
        assert resp.content[: len(expect_prefix)] == expect_prefix, (
            f"Unexpected content prefix for {url}: {resp.content[:8]!r}"
        )
    _downloaded_cache[url] = resp.content
    return resp.content


def _download_pdf(url: str) -> bytes:
    return _download(url, expect_prefix=b"%PDF-")


def _download_png(url: str) -> bytes:
    return _download(url, expect_prefix=b"\x89PNG\r\n\x1a\n")


def _read_all_liteparse_text(snap_dir: Path) -> str:
    """Concatenate every per-source ``.txt`` under ``liteparse/`` (lowercased).

    The hook intentionally writes one ``<input-name>.txt`` per source and no
    cumulative file, so tests that need to assert "any per-source output
    contains X" walk the per-source files directly here.
    """
    lit_dir = snap_dir / "liteparse"
    if not lit_dir.is_dir():
        return ""
    return "\n".join(
        p.read_text(errors="ignore") for p in sorted(lit_dir.glob("*.txt"))
    ).lower()


def _liteparse_output_stems(snap_dir: Path) -> set[str]:
    """Return the set of per-source output stems in ``liteparse/`` (no ext).

    Useful for asserting "X was processed" / "Y was skipped" without needing
    a manifest file.
    """
    lit_dir = snap_dir / "liteparse"
    if not lit_dir.is_dir():
        return set()
    return {p.stem for p in lit_dir.iterdir() if p.suffix in (".txt", ".json")}


def _make_png(width: int, height: int) -> bytes:
    """Build a minimal valid grayscale PNG of given dimensions (stdlib only).

    Used to fabricate exact-size test fixtures for the dimension filter
    without pulling Pillow into the test deps.
    """

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    signature = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00" * width for _ in range(height))
    idat = zlib.compress(raw)
    return (
        signature + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
    )


def _run_hook(
    snap_dir: Path,
    url: str,
    extra_env: dict[str, str] | None = None,
    *,
    install_tesseract: bool = True,
) -> subprocess.CompletedProcess:
    """Invoke the snapshot hook with snap_dir set.

    By default, also ensures tesseract has been installed via abxpkg and
    pins ``LITEPARSE_TESSERACT_BINARY`` to its absolute path, so the hook's
    tessdata auto-discovery is exercised end-to-end. Pass
    ``install_tesseract=False`` for tests that intentionally explore the
    no-tesseract failure path.
    """
    env = os.environ.copy()
    env["SNAP_DIR"] = str(snap_dir)
    env["LITEPARSE_BINARY"] = require_liteparse_binary()
    if install_tesseract:
        env["LITEPARSE_TESSERACT_BINARY"] = install_tesseract_binary()
        imagemagick_binary = install_imagemagick_binary()
        env["LITEPARSE_IMAGEMAGICK_BINARY"] = imagemagick_binary
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [str(LITEPARSE_HOOK), "--url", url],
        cwd=snap_dir.parent,
        capture_output=True,
        text=True,
        timeout=240,
        env=env,
    )


@pytest.mark.parametrize("extension", ["pdf", "zip"])
def test_source_filesystem_error_is_failed(tmp_path, extension):
    """A real unreadable source must not become a successful empty capture."""
    import sys

    source_dir = tmp_path / "responses"
    source_dir.mkdir()
    source = source_dir / f"document.{extension}"
    # A cyclic symlink raises a real filesystem error on every supported OS,
    # including root-run containers where chmod cannot deny access.
    source.symlink_to(source.name)
    try:
        # Python 3.12 rejects the loop during resolve; newer versions reach
        # stat. Require the hook to retain this runtime's exact native error.
        with pytest.raises((OSError, RuntimeError)) as source_error:
            source.resolve().stat()
        result = subprocess.run(
            [sys.executable, str(LITEPARSE_HOOK), "--url", TEST_URL],
            cwd=tmp_path,
            env={**os.environ, "SNAP_DIR": str(tmp_path)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        record = parse_jsonl_output(result.stdout)
        assert result.returncode != 0, result.stdout + result.stderr
        assert record and record["status"] == "failed", result.stdout + result.stderr
        assert str(source) in record["output_str"]
        assert record["output_str"] == (
            f"{type(source_error.value).__name__}: {source_error.value}"
        )
        assert not list((tmp_path / "liteparse").glob("*.txt"))
    finally:
        # Artifact uploaders walk the test directory after pytest completes.
        source.unlink()


def test_hook_scripts_exist():
    assert LITEPARSE_HOOK.exists(), f"Snapshot hook not found: {LITEPARSE_HOOK}"


def test_parser_runs_after_papersdl_finishes():
    papers_hook = next((PLUGINS_ROOT / "papersdl").glob("on_Snapshot__*.py"))
    assert papers_hook.name < LITEPARSE_HOOK.name


def test_crawl_hook_emits_lit_binary_request_record():
    binary = get_hydrated_required_binary(PLUGIN_DIR, "lit", env={})
    assert binary.get("type", "BinaryRequest") == "BinaryRequest"
    assert binary.get("name") == "lit"
    assert binary.get("overrides", {}).get("pnpm", {}).get("install_args") == [
        "@llamaindex/liteparse@2.26.0",
    ]


def test_crawl_hook_finds_lit_declaration_after_environment_hydration():
    lit_path = require_liteparse_binary()
    env = {**os.environ, "LITEPARSE_BINARY": lit_path}

    binary = get_hydrated_required_binary(PLUGIN_DIR, "lit", env=env)

    assert binary["name"] == lit_path


def test_verify_deps_with_install_hooks():
    """lit v2 and OCR support binaries can be installed and resolved via abxpkg."""
    binary_path = require_liteparse_binary()
    assert Path(binary_path).is_file()
    assert Path(install_tesseract_binary()).is_file()
    assert Path(install_imagemagick_binary()).is_file()

    # Confirm we actually got v2+, not legacy v1.
    result = subprocess.run(
        [binary_path, "--version"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    version = result.stdout.strip()
    major = int(version.split(".")[0])
    assert major >= 2, f"Expected lit >=2.0.0, got {version}"


def test_config_disabled_skips():
    """LITEPARSE_ENABLED=False short-circuits to a skipped record."""
    with tempfile.TemporaryDirectory() as tmpdir:
        env = os.environ.copy()
        env["LITEPARSE_ENABLED"] = "False"

        result = subprocess.run(
            [str(LITEPARSE_HOOK), "--url", TEST_URL],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

        assert result.returncode == 0, f"Should exit 0 when disabled: {result.stderr}"
        result_json = parse_jsonl_output(result.stdout)
        assert result_json, "Expected skipped JSONL output"
        assert result_json["status"] == "skipped", result_json
        assert result_json["output_str"] == "LITEPARSE_ENABLED=False", result_json


def test_extract_office_documents_without_pdf_conversion(tmp_path):
    # Native text does not need an Office renderer, even for CSV/TSV.
    declarations = json.loads((PLUGIN_DIR / "config.json").read_text())
    assert "soffice" not in json.dumps(declarations["required_binaries"])
    office = install_required_binary_from_config(PLUGIN_DIR, "sharepoint2text")
    assert office and office.abspath
    sources = {
        "table.csv": b'Name,Count\n"Copper, metal",42\nQuartz,17\n',
        "table.tsv": b"Name\tCount\nSilver\t36\nGarnet\t28\n",
        "document.rtf": b"{\\rtf1\\ansi Quartz and copper document.}",
    }
    documents = tmp_path / "responses"
    documents.mkdir()
    for name, content in sources.items():
        (documents / name).write_bytes(content)
    result = _run_hook(
        tmp_path,
        TEST_URL,
        extra_env={
            "LITEPARSE_OCR_ENABLED": "false",
            "LITEPARSE_FORMATS": '["text","json"]',
            "LITEPARSE_OFFICE_BINARY": str(office.abspath),
        },
        install_tesseract=False,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", (record, result.stderr)
    expected = {
        "table.csv": ("Copper", "metal", "42", "Quartz", "17"),
        "table.tsv": ("Silver", "36", "Garnet", "28"),
        "document.rtf": ("Quartz", "copper", "document"),
    }
    for name, words in expected.items():
        text = (tmp_path / "liteparse" / f"{name}.txt").read_text()
        envelopes = json.loads((tmp_path / "liteparse" / f"{name}.json").read_text())
        assert envelopes[0]["schema"] == "sharepoint2text.extraction"
        structured = "\n".join(
            unit["text"] for unit in envelopes[0]["document"]["units"]
        )
        for word in words:
            assert word in text
            assert word in structured
        assert (documents / name).read_bytes() == sources[name]


@pytest.mark.parametrize(
    ("resource", "words", "kind"),
    [
        (
            "legacy_ms/word_structure.doc",
            ("A title", "Sub-Section 1.1.1", "The text of chapter 2"),
            "section",
        ),
        (
            "modern_ms/word_structure.docx",
            ("blabla", "This is chapter 1", "This is chapter 3"),
            "section",
        ),
        ("legacy_ms/mwe.xls", ("colA", "colB", "1", "2"), "sheet"),
        ("modern_ms/mwe.xlsx", ("ColA", "ColB", "1", "2"), "sheet"),
        ("legacy_ms/slide_with_notes.ppt", ("Headline", "With reader notes"), "slide"),
        ("modern_ms/slide_titles.pptx", ("Title Slide 1", "Title Slide 2"), "slide"),
        (
            "open_office/sample_document.odt",
            ("Hello World", "Header 1", "Cell A"),
            "section",
        ),
        (
            "open_office/sample_presentation.odp",
            ("Hello World Presentation", "Content Slide", "Thank You"),
            "slide",
        ),
        (
            "open_office/sample_spreadsheet.ods",
            ("Sales Data", "Widget A", "7800"),
            "sheet",
        ),
    ],
)
def test_native_office_formats_preserve_text_and_structure(
    tmp_path,
    resource,
    words,
    kind,
):
    # Real author-created documents from the extractor's Apache-2.0 fixtures,
    # pinned to one revision so acceptance does not track a moving branch.
    url = (
        "https://raw.githubusercontent.com/Horsmann/sharepoint-to-text/"
        "6f2e77ca4b5fcf4e42550b9d1bb3cd51a4078dec/sharepoint2text/tests/resources/"
        + resource
    )
    source = tmp_path / "responses" / Path(resource).name
    source.parent.mkdir()
    original = _download(url)
    source.write_bytes(original)
    result = _run_hook(
        tmp_path,
        TEST_URL,
        extra_env={
            "LITEPARSE_OCR_ENABLED": "false",
            "LITEPARSE_FORMATS": '["text","json"]',
        },
        install_tesseract=False,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", (record, result.stderr)
    text = (tmp_path / "liteparse" / f"{source.name}.txt").read_text()
    data = json.loads((tmp_path / "liteparse" / f"{source.name}.json").read_text())
    assert len(data) == 1 and data[0]["schema"] == "sharepoint2text.extraction"
    units = data[0]["document"]["units"]
    assert any(unit["kind"] == kind for unit in units)
    assert "pages" not in data[0], (
        "Native Office units must not impersonate rendered PDF pages"
    )
    structured = json.dumps(units, ensure_ascii=False)
    for word in words:
        assert word in text
        assert word in structured
    if source.suffix in {".xls", ".xlsx", ".ods"}:
        assert any(unit["tables"] for unit in units)
    if source.name == "slide_with_notes.ppt":
        assert any(
            "example text in the notes section" in annotation["text"]
            for unit in units
            for annotation in unit["annotations"]
        )
    assert source.read_bytes() == original


def test_corrupt_office_file_fails_without_losing_other_text(tmp_path):
    url = (
        "https://raw.githubusercontent.com/Horsmann/sharepoint-to-text/"
        "6f2e77ca4b5fcf4e42550b9d1bb3cd51a4078dec/sharepoint2text/tests/resources/"
        "modern_ms/word_structure.docx"
    )
    sources = tmp_path / "responses"
    sources.mkdir()
    corrupt = _download(url)[:150]
    (sources / "truncated.docx").write_bytes(corrupt)
    (sources / "retained.csv").write_text("Material,Count\nQuartz,17\n")
    result = _run_hook(
        tmp_path,
        TEST_URL,
        extra_env={
            "LITEPARSE_OCR_ENABLED": "false",
            "LITEPARSE_FORMATS": '["text","json"]',
        },
        install_tesseract=False,
    )
    assert result.returncode == 1, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "failed", record
    assert "1 sources retained" in record["output_str"]
    assert "Quartz" in (tmp_path / "liteparse/retained.csv.txt").read_text()
    assert not (tmp_path / "liteparse/truncated.docx.txt").exists()
    assert not (tmp_path / "liteparse/truncated.docx.json").exists()
    assert (sources / "truncated.docx").read_bytes() == corrupt


def test_noresults_without_sources():
    """No sources -> noresults."""
    require_liteparse_binary()

    with tempfile.TemporaryDirectory() as tmpdir:
        snap_dir = Path(tmpdir) / "snap"
        snap_dir.mkdir(parents=True, exist_ok=True)

        result = _run_hook(snap_dir, TEST_URL)
        assert result.returncode == 0, "Should exit 0 without sources"
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "noresults"


@pytest.mark.parametrize(
    "source_dir",
    ["responses/application/pdfobject.com", "papersdl"],
)
def test_extract_single_pdf(source_dir):
    """End-to-end extraction on PDF_URL_B (pdfobject.com sample.pdf).

    Asserts the per-source flat layout (``<input-name>.txt`` directly in
    the plugin output dir, no merged content / manifest files). Opts into
    JSON output to also verify v2's spatial structure (pages, bounding
    boxes); JSON is non-default but supported.
    """
    pdf_content = _download_pdf(PDF_URL_B)

    with tempfile.TemporaryDirectory() as tmpdir:
        snap_dir = Path(tmpdir) / "snap"
        pdf_dir = snap_dir / source_dir
        pdf_dir.mkdir(parents=True, exist_ok=True)
        (pdf_dir / "output.pdf").write_bytes(pdf_content)

        result = _run_hook(
            snap_dir,
            PDF_URL_B,
            extra_env={"LITEPARSE_FORMATS": '["text","json"]'},
        )
        assert result.returncode == 0, f"Extraction failed: {result.stderr}"

        record = parse_jsonl_output(result.stdout)
        assert record, "Should have ArchiveResult JSONL output"
        assert record["status"] == "succeeded", (
            f"Should succeed: {record}. stderr: {result.stderr}"
        )

        output_dir = snap_dir / "liteparse"
        # Per-source flat layout. Output filename = full input filename
        # (incl. extension) + ``.txt`` / ``.json``. No merged content or
        # manifest files exist — search backends index each per-source
        # ``.txt`` directly.
        assert (output_dir / "output.pdf.txt").exists(), list(output_dir.iterdir())
        assert (output_dir / "output.pdf.json").exists(), list(output_dir.iterdir())
        assert not (output_dir / "content.txt").exists(), (
            "merged content.txt should not exist"
        )
        assert not (output_dir / "content.json").exists(), (
            "merged content.json should not exist"
        )
        assert not (output_dir / "metadata.json").exists(), (
            "metadata.json should not exist"
        )

        text_content = (
            (output_dir / "output.pdf.txt").read_text(errors="ignore").lower()
        )
        assert "this is a simple pdf file" in text_content, text_content[:500]
        assert "consectetuer adipiscing elit" in text_content, text_content[:500]

        # The pinned LiteParse 2.26.0 package emits structured pages with
        # spatial text_items.
        json_payload = json.loads((output_dir / "output.pdf.json").read_text())
        assert isinstance(json_payload, dict) and "pages" in json_payload, json_payload
        assert len(json_payload["pages"]) >= 1
        first_page = json_payload["pages"][0]
        assert "text_items" in first_page, first_page
        assert any("x" in item and "y" in item for item in first_page["text_items"])


def test_extract_multiple_pdfs():
    """All downloaded PDFs across responses/ + wget/ produce their own per-source files.

    The two PDFs land at different paths; each must produce its own
    ``output.txt`` / ``document.txt`` and they must contain the source-
    specific text (which has no overlap between the two fixtures).
    """
    pdf_a = _download_pdf(PDF_URL_A)
    pdf_b = _download_pdf(PDF_URL_B)

    with tempfile.TemporaryDirectory() as tmpdir:
        snap_dir = Path(tmpdir) / "snap"

        pdf_dir = snap_dir / "responses" / "application" / "w3.org"
        pdf_dir.mkdir(parents=True, exist_ok=True)
        (pdf_dir / "output.pdf").write_bytes(pdf_a)

        responses_dir = snap_dir / "wget" / "pdfobject.com" / "pdf"
        responses_dir.mkdir(parents=True, exist_ok=True)
        (responses_dir / "document.pdf").write_bytes(pdf_b)

        result = _run_hook(snap_dir, "https://example.com/docs")
        assert result.returncode == 0, f"Extraction failed: {result.stderr}"

        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "succeeded", record

        output_dir = snap_dir / "liteparse"
        stems = _liteparse_output_stems(snap_dir)
        assert "output.pdf" in stems, stems
        assert "document.pdf" in stems, stems

        # Unique text from PDF_URL_A (w3.org dummy.pdf):
        output_text = (output_dir / "output.pdf.txt").read_text(errors="ignore").lower()
        assert "dummy pdf file" in output_text, output_text[:500]

        # Unique text from PDF_URL_B (pdfobject.com sample.pdf):
        document_text = (
            (output_dir / "document.pdf.txt").read_text(errors="ignore").lower()
        )
        assert "this is a simple pdf file" in document_text, document_text[:500]
        assert "consectetuer adipiscing elit" in document_text, document_text[:500]


def test_multiple_batches_preserve_source_mapping(tmp_path):
    """Uneven batches retain every source's text, JSON, and original bytes."""
    pdfs = (_download_pdf(PDF_URL_A), _download_pdf(PDF_URL_B))
    sources = tmp_path / "responses"
    sources.mkdir()
    originals = {}
    for index in range(17):
        name = f"document-{index:02}.pdf"
        # Valid trailing comments distinguish the real PDFs for content dedup.
        content = pdfs[index % 2] + b"\n% " + b"x" * (index + 1) + b"\n"
        (sources / name).write_bytes(content)
        originals[name] = content

    result = _run_hook(
        tmp_path,
        "https://archivebox.io/tests/",
        {
            "LITEPARSE_FORMATS": '["text","json"]',
            "LITEPARSE_BATCH_SIZE": "8",
            "LITEPARSE_PARALLEL_WORKERS": "2",
            "LITEPARSE_OCR_ENABLED": "false",
        },
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", record
    output = tmp_path / "liteparse"
    assert len(list(output.glob("*.txt"))) == len(originals)
    assert len(list(output.glob("*.json"))) == len(originals)
    for index, (name, content) in enumerate(originals.items()):
        expected = "Dummy PDF file" if index % 2 == 0 else "This is a simple PDF file"
        assert expected in (output / f"{name}.txt").read_text()
        parsed = json.loads((output / f"{name}.json").read_text())
        assert parsed["pages"] and parsed["pages"][0]["text_items"], parsed
        assert (sources / name).read_bytes() == content


@pytest.mark.parametrize("with_document", [False, True])
@pytest.mark.parametrize("extension", ["png", "pdf", "zip"])
def test_document_discovery_uses_saved_response_type(
    tmp_path,
    with_document,
    extension,
):
    """URL aliases must not turn saved HTML into an image or PDF input."""
    responses = tmp_path / "responses"
    saved = responses / "all" / "response.html"
    saved.parent.mkdir(parents=True)
    html = (
        PLUGINS_ROOT / "singlefile/tests/fixtures/archivebox-test-page.html"
    ).read_bytes()
    saved.write_bytes(html)
    aliases = responses / "by-url"
    aliases.mkdir()
    (aliases / f"document.{extension}").symlink_to(saved)
    if with_document:
        (responses / "document.pdf").write_bytes(_download_pdf(PDF_URL_A))

    result = _run_hook(tmp_path, TEST_URL)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Cannot inspect embedded images" not in result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == (
        "succeeded" if with_document else "noresults"
    ), record
    outputs = list((tmp_path / "liteparse").glob("*.txt"))
    assert len(outputs) == int(with_document), outputs
    if with_document:
        assert "Dummy PDF file" in outputs[0].read_text()
    assert saved.read_bytes() == html
    assert all(path.is_symlink() for path in aliases.iterdir())


def test_document_discovery_distinguishes_ranges_and_previews(tmp_path):
    # Chrome fetches individual PDF ranges while document repositories
    # serve page images under the PDF filename.
    response = requests.get(PDF_URL_A, headers={"Range": "bytes=0-255"}, timeout=60)
    assert response.status_code == 206 and len(response.content) == 256
    responses = tmp_path / "responses"
    part = responses / "all" / "partial.pdf"
    part.parent.mkdir(parents=True)
    part.write_bytes(response.content)
    (responses / "alias.pdf").symlink_to(part)
    (responses / "index.jsonl").write_text(
        json.dumps({"status": response.status_code, "path": "./all/partial.pdf"})
        + "\n",
    )
    preview = tmp_path / "wget" / "preview" / "document.pdf"
    preview.parent.mkdir(parents=True)
    image = _download_png(IMAGE_URL_OCR)
    preview.write_bytes(image)
    result = _run_hook(tmp_path, PDF_URL_A)
    assert result.returncode == 0, result.stdout + result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record is not None and record["status"] == "succeeded", result.stdout
    output = tmp_path / "liteparse" / "document.pdf.txt"
    assert list(output.parent.glob("*.txt")) == [output]
    assert "quick" in output.read_text().lower()
    assert part.read_bytes() == response.content and preview.read_bytes() == image


def test_invalid_image_content_still_fails(tmp_path):
    # A producer declaring an image with invalid bytes is different from an
    # alias pointing to a known HTML response. Preserve the real parser error.
    source = tmp_path / "responses" / "invalid.png"
    source.parent.mkdir()
    html = (
        PLUGINS_ROOT / "singlefile/tests/fixtures/archivebox-test-page.html"
    ).read_bytes()
    source.write_bytes(html)
    result = _run_hook(tmp_path, TEST_URL)
    assert result.returncode != 0, result.stdout + result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "failed", record
    assert "image" in result.stderr.lower() and "error" in result.stderr.lower()
    assert not list((tmp_path / "liteparse").glob("*.txt"))
    assert source.read_bytes() == html


@pytest.mark.parametrize("target_suffix", [".pdf", ""])
def test_document_discovery_reads_siblings_not_parser_output(tmp_path, target_suffix):
    source = tmp_path / "01_responses" / "all" / "document.pdf"
    source.parent.mkdir(parents=True)
    saved = tmp_path / "git" / f"document{target_suffix}"
    saved.parent.mkdir()
    saved.write_bytes(_download_pdf(PDF_URL_A))
    source.symlink_to(saved)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "secret.pdf").write_bytes(_download_pdf(PDF_URL_A) + b"\n% private\n")
    (source.parent / "escape.pdf").symlink_to(outside / "secret.pdf")
    (tmp_path / "dropbox").symlink_to(outside, target_is_directory=True)
    export = tmp_path / "box"
    (export / "files").mkdir(parents=True)
    (export / "files/shared").symlink_to(outside, target_is_directory=True)
    (export / "downloads.json").write_text(
        json.dumps({"files": [{"path": "files/shared/secret.pdf"}]}),
    )
    private = tmp_path / ".persona"
    private.mkdir()
    (private / "private.pdf").write_bytes(_download_pdf(PDF_URL_A) + b"\n% persona\n")
    (source.parent / "private.pdf").symlink_to(private / "private.pdf")
    nested_private = source.parent / ".persona"
    nested_private.mkdir()
    (nested_private / "nested-private.pdf").write_bytes(
        (private / "private.pdf").read_bytes(),
    )

    # The parser's own output is not an upstream producer, even if a nested
    # directory happens to have a producer's name.
    ignored = tmp_path / "liteparse" / "responses" / "document.pdf"
    ignored.parent.mkdir(parents=True)
    ignored.symlink_to(ignored.name)
    try:
        result = _run_hook(
            tmp_path,
            "https://archivebox.io/tests/",
            {"LITEPARSE_OCR_ENABLED": "false"},
            install_tesseract=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "succeeded", record
        assert "Dummy PDF file" in (tmp_path / "liteparse/document.pdf.txt").read_text()
        assert source.read_bytes() == _download_pdf(PDF_URL_A)
        assert {path.name for path in (tmp_path / "liteparse").glob("*.txt")} == {
            "document.pdf.txt",
        }
    finally:
        ignored.unlink()


def test_extract_scanned_pdf_via_ocr():
    """End-to-end OCR on a real scanned PDF (no native text layer).

    Uses the fscrawler test-ocr.pdf — a 2-page raster PDF. lit v2 must run
    Tesseract to recover the text. Asserts text from both pages appears.
    Relies on abxpkg auto-installing tesseract + the hook auto-discovering
    its tessdata path; no manual LITEPARSE_TESSDATA_DIR is passed.
    """
    pdf_content = _download_pdf(PDF_URL_OCR)
    require_tessdata_dir()

    with tempfile.TemporaryDirectory() as tmpdir:
        snap_dir = Path(tmpdir) / "snap"
        pdf_dir = snap_dir / "responses" / "application" / "raw.githubusercontent.com"
        pdf_dir.mkdir(parents=True, exist_ok=True)
        (pdf_dir / "scanned.pdf").write_bytes(pdf_content)

        result = _run_hook(snap_dir, PDF_URL_OCR)
        assert result.returncode == 0, f"Extraction failed: {result.stderr}"

        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "succeeded", (
            f"OCR extraction should succeed: {record}. stderr: {result.stderr}"
        )

        text_content = (
            (snap_dir / "liteparse" / "scanned.pdf.txt")
            .read_text(errors="ignore")
            .lower()
        )
        assert "this file contains some words" in text_content, text_content[:500]
        assert "second part of the text is in page 2" in text_content, text_content[
            :500
        ]


def test_extract_image_via_ocr():
    """End-to-end OCR on a real PNG image (lit v2 supports raster image input).

    Uses the classic Tesseract eurotext.png test image and asserts a stable
    substring from its English line. Image is placed under responses/ to also
    cover that source-discovery path.
    """
    img_content = _download_png(IMAGE_URL_OCR)
    require_tessdata_dir()

    with tempfile.TemporaryDirectory() as tmpdir:
        snap_dir = Path(tmpdir) / "snap"
        responses_dir = snap_dir / "responses" / "image" / "tesseract-ocr.github.io"
        responses_dir.mkdir(parents=True, exist_ok=True)
        (responses_dir / "eurotext.png").write_bytes(img_content)

        result = _run_hook(snap_dir, IMAGE_URL_OCR)
        assert result.returncode == 0, f"Extraction failed: {result.stderr}"

        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "succeeded", (
            f"Image OCR should succeed: {record}. stderr: {result.stderr}"
        )

        text_content = (
            (snap_dir / "liteparse" / "eurotext.png.txt")
            .read_text(errors="ignore")
            .lower()
        )
        # eurotext.png English line: "The (quick) [brown] {fox} jumps!"
        assert (
            "quick" in text_content
            and "brown" in text_content
            and "fox" in text_content
        ), f"Expected 'quick brown fox' OCR output. Got: {text_content[:500]!r}"


def test_ocr_disabled_skips_image_sources():
    """LITEPARSE_OCR_ENABLED=False skips image-only sources.

    Images have no native text layer, so when OCR is disabled they cannot
    produce useful text output. The hook should avoid sending them to lit at
    all instead of burning runtime to produce empty files.
    """
    img_content = _download_png(IMAGE_URL_OCR)
    # Ensure tesseract is installed so the hook reaches the --no-ocr path
    # instead of failing for missing tessdata; we want to prove --no-ocr is
    # what suppresses OCR, not lack of trained data.
    require_tessdata_dir()

    with tempfile.TemporaryDirectory() as tmpdir:
        snap_dir = Path(tmpdir) / "snap"
        responses_dir = snap_dir / "responses" / "image" / "tesseract-ocr.github.io"
        responses_dir.mkdir(parents=True, exist_ok=True)
        (responses_dir / "eurotext.png").write_bytes(img_content)

        result = _run_hook(
            snap_dir,
            IMAGE_URL_OCR,
            extra_env={
                "LITEPARSE_OCR_ENABLED": "False",
            },
        )

        assert result.returncode == 0, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record, result.stdout
        assert record["status"] == "noresults", record

        text_content = _read_all_liteparse_text(snap_dir)
        assert text_content == ""
        assert not (snap_dir / "liteparse" / "eurotext.png.txt").exists()


def test_min_image_dimension_skips_thumbnails():
    """LITEPARSE_MIN_IMAGE_DIMENSION filters out tiny images.

    Drop a hand-crafted 16x16 PNG next to the real eurotext.png and assert:
      - no per-source ``favicon.png.txt`` is written (it was filtered)
      - ``eurotext.png.txt`` still exists with the OCR'd text
    """
    img_content = _download_png(IMAGE_URL_OCR)
    require_tessdata_dir()
    tiny_png = _make_png(16, 16)

    with tempfile.TemporaryDirectory() as tmpdir:
        snap_dir = Path(tmpdir) / "snap"
        responses_dir = snap_dir / "responses" / "image" / "example.com"
        responses_dir.mkdir(parents=True, exist_ok=True)
        (responses_dir / "favicon.png").write_bytes(tiny_png)
        (responses_dir / "eurotext.png").write_bytes(img_content)

        result = _run_hook(
            snap_dir,
            IMAGE_URL_OCR,
            extra_env={
                "LITEPARSE_MIN_IMAGE_DIMENSION": "128",
            },
        )
        assert result.returncode == 0, f"Extraction failed: {result.stderr}"

        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "succeeded", record

        lit_dir = snap_dir / "liteparse"
        assert not (lit_dir / "favicon.png.txt").exists(), (
            f"Tiny favicon.png should be filtered by min-dim=128. Files: {list(lit_dir.iterdir())}"
        )
        eurotext_text = (
            (lit_dir / "eurotext.png.txt").read_text(errors="ignore").lower()
        )
        assert "quick" in eurotext_text and "brown" in eurotext_text, (
            f"Expected OCR text from large image, got: {eurotext_text[:300]!r}"
        )


def test_min_image_dimension_zero_disables_filter():
    """LITEPARSE_MIN_IMAGE_DIMENSION=0 keeps tiny images in the source set.

    With filtering disabled the tiny PNG is fed to lit. lit may produce an
    empty extraction (which means no per-source file is written), but the
    stderr log must show it was *processed* — that's how we know the
    dimension filter was bypassed, not the file silently skipped.
    """
    require_tessdata_dir()
    tiny_png = _make_png(16, 16)

    with tempfile.TemporaryDirectory() as tmpdir:
        snap_dir = Path(tmpdir) / "snap"
        responses_dir = snap_dir / "responses" / "image" / "example.com"
        responses_dir.mkdir(parents=True, exist_ok=True)
        (responses_dir / "favicon.png").write_bytes(tiny_png)

        result = _run_hook(
            snap_dir,
            "https://example.com/favicon.png",
            extra_env={
                "LITEPARSE_MIN_IMAGE_DIMENSION": "0",
            },
        )
        assert result.returncode == 0, f"Extraction failed: {result.stderr}"

        record = parse_jsonl_output(result.stdout)
        assert record, result.stdout
        # Stderr says "Processing 1 document(s)" — proves favicon made it
        # past the dim filter (with min-dim=128 it would say "0 documents").
        assert "Processing 1 document" in result.stderr, result.stderr


def test_extract_pdf_from_wget_output():
    """Documents under wget/<host>/... are auto-discovered.

    Place a real PDF in the wget plugin's output layout and verify liteparse
    picks it up and writes ``sample.pdf.txt`` with the deterministic text.
    """
    pdf_content = _download_pdf(PDF_URL_B)

    with tempfile.TemporaryDirectory() as tmpdir:
        snap_dir = Path(tmpdir) / "snap"
        wget_dir = snap_dir / "wget" / "pdfobject.com" / "pdf"
        wget_dir.mkdir(parents=True, exist_ok=True)
        (wget_dir / "sample.pdf").write_bytes(pdf_content)

        result = _run_hook(snap_dir, PDF_URL_B)
        assert result.returncode == 0, f"Extraction failed: {result.stderr}"

        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "succeeded", record

        text_content = (
            (snap_dir / "liteparse" / "sample.pdf.txt")
            .read_text(errors="ignore")
            .lower()
        )
        assert "this is a simple pdf file" in text_content, text_content[:500]
        assert "consectetuer adipiscing elit" in text_content, text_content[:500]


def test_tesseract_auto_installs_via_abxpkg():
    """abxpkg installs the tesseract system package end-to-end.

    Drives the same Binary().install() chain that the crawl preflight uses
    when the plugin's ``required_binaries`` runs. Asserts:
      - we got an absolute path to a real ``tesseract`` binary
      - it reports >=5.0.0
      - it ships eng.traineddata in a discoverable system path
      - that path matches what the hook's resolve_tessdata_dir() returns

    Hard-fails if any step doesn't work — the plugin must self-bootstrap
    on Linux (apt) and macOS (brew) without manual setup.
    """
    binary_path = install_tesseract_binary()
    assert Path(binary_path).is_file(), (
        f"tesseract binary path must exist after install(): {binary_path}"
    )

    version_proc = subprocess.run(
        [binary_path, "--version"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert version_proc.returncode == 0, version_proc.stderr
    version_line = (version_proc.stdout + version_proc.stderr).splitlines()[0]
    major = int(version_line.split()[1].split(".")[0])
    assert major >= 5, f"Expected tesseract >=5.0.0, got: {version_line!r}"

    tessdata = discover_tessdata_dir(binary_path)
    assert (Path(tessdata) / "eng.traineddata").is_file(), tessdata
    assert Path(tessdata, "eng.traineddata").stat().st_size > 1_000_000, (
        "eng.traineddata is suspiciously small — install probably incomplete"
    )

    # Hook's resolver, invoked via the same code path the script uses at
    # runtime, should land on the same directory.
    import importlib.util as _import_util

    _spec = _import_util.spec_from_file_location("_lh", LITEPARSE_HOOK)
    assert _spec and _spec.loader
    _module = _import_util.module_from_spec(_spec)
    _spec.loader.exec_module(_module)
    hook_tessdata = _module.resolve_tessdata_dir("", binary_path, "eng")
    assert hook_tessdata == tessdata, (
        f"Hook resolved a different tessdata path than the test fixture. "
        f"hook={hook_tessdata!r} fixture={tessdata!r}"
    )


def test_extract_image_embedded_in_responses_directory():
    """Real images saved by the responses/ plugin tree are auto-OCR'd.

    Mimics the production layout where the responses extractor mirrors
    downloaded media under ``responses/<mime-bucket>/<host>/...``. Drops
    eurotext.png at that depth and asserts the hook discovers + OCRs it.
    """
    img_content = _download_png(IMAGE_URL_OCR)
    require_tessdata_dir()

    with tempfile.TemporaryDirectory() as tmpdir:
        snap_dir = Path(tmpdir) / "snap"
        nested = (
            snap_dir
            / "responses"
            / "image"
            / "tesseract-ocr.github.io"
            / "tessdoc"
            / "images"
        )
        nested.mkdir(parents=True, exist_ok=True)
        (nested / "eurotext.png").write_bytes(img_content)

        result = _run_hook(snap_dir, IMAGE_URL_OCR)
        assert result.returncode == 0, f"Extraction failed: {result.stderr}"

        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "succeeded", record

        text_content = (
            (snap_dir / "liteparse" / "eurotext.png.txt")
            .read_text(errors="ignore")
            .lower()
        )
        assert (
            "quick" in text_content
            and "brown" in text_content
            and "fox" in text_content
        ), f"Expected OCR text from nested responses image: {text_content[:300]!r}"


def test_warns_but_succeeds_when_ocr_misconfigured_with_native_text_available():
    """Missing tessdata for the requested language warns but doesn't kill the snapshot.

    With ``LITEPARSE_OCR_LANGUAGE=xzz`` (no host has xzz.traineddata) and a
    native-text PDF in the sources set, the hook must:
      - emit a stderr WARN mentioning tessdata + the requested language
      - still extract the PDF's native text via PDFium
      - return status=succeeded — degraded extraction is more useful than
        a failed snapshot for users on minimal envs.

    Tests stay strict; the hook degrades gracefully.
    """
    pdf_content = _download_pdf(PDF_URL_B)
    require_tessdata_dir()

    with tempfile.TemporaryDirectory() as tmpdir:
        snap_dir = Path(tmpdir) / "snap"
        pdf_dir = snap_dir / "responses" / "application" / "pdfobject.com"
        pdf_dir.mkdir(parents=True, exist_ok=True)
        (pdf_dir / "output.pdf").write_bytes(pdf_content)

        result = _run_hook(
            snap_dir,
            PDF_URL_B,
            extra_env={"LITEPARSE_OCR_LANGUAGE": "xzz"},
        )

        assert result.returncode == 0, (
            f"Hook should still succeed when native-text PDFs are available "
            f"even if OCR is misconfigured. stderr={result.stderr!r}"
        )
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "succeeded", record

        # Stderr must surface the misconfiguration so users notice.
        assert "tessdata" in result.stderr.lower(), result.stderr
        assert "xzz" in result.stderr, result.stderr
        assert "warn" in result.stderr.lower(), result.stderr

        # Native-text extraction must still have produced real PDF body text.
        text_content = (
            (snap_dir / "liteparse" / "output.pdf.txt")
            .read_text(errors="ignore")
            .lower()
        )
        assert "consectetuer adipiscing elit" in text_content, text_content[:500]


@pytest.mark.parametrize("formats", [["text"], ["text", "json"], ["json"]])
def test_blank_image_has_no_indexable_text(tmp_path, formats):
    source_dir = tmp_path / "responses"
    source_dir.mkdir()
    original = _make_png(400, 400)
    source = source_dir / "blank.png"
    source.write_bytes(original)
    result = _run_hook(
        tmp_path,
        TEST_URL,
        {"LITEPARSE_FORMATS": json.dumps(formats)},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == (
        "succeeded" if "json" in formats else "noresults"
    ), result.stdout
    assert not list((tmp_path / "liteparse").glob("*.txt"))
    if "json" in formats:
        data = json.loads((tmp_path / "liteparse" / "blank.png.json").read_text())
        assert len(data["pages"]) == 1
        assert data["pages"][0]["text"].strip() == ""
    else:
        assert not list((tmp_path / "liteparse").iterdir())
    assert source.read_bytes() == original


@pytest.mark.parametrize("formats", [["text"], ["text", "json"]])
@pytest.mark.parametrize(
    "page_texts",
    [("", ""), ("--- Page 1 ---",), ("Real document text", "")],
)
def test_empty_pdf_pages_preserve_literal_markers(tmp_path, formats, page_texts):
    # A complete native PDF (including xref) lets PDFium distinguish document
    # text resembling a CLI header from headers added by the text serializer.
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    pages = []
    for text in page_texts:
        page_id = len(objects) + 1
        pages.append(page_id)
        stream = f"BT /F1 12 Tf 50 100 Td ({text}) Tj ET".encode()
        objects.extend(
            [
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Resources << /Font << /F1 3 0 R >> >> /Contents {page_id + 1} 0 R >>".encode(),
                f"<< /Length {len(stream)} >>\nstream\n".encode()
                + stream
                + b"\nendstream",
            ],
        )
    objects[1] = (
        f"<< /Type /Pages /Count {len(pages)} /Kids [{' '.join(f'{n} 0 R' for n in pages)}] >>".encode()
    )
    original = b"%PDF-1.4\n"
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(original))
        original += f"{number} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(original)
    original += f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode()
    original += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets[1:])
    original += f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    source_dir = tmp_path / "responses"
    source_dir.mkdir()
    source = source_dir / "document.pdf"
    source.write_bytes(original)
    result = _run_hook(
        tmp_path,
        TEST_URL,
        {
            "LITEPARSE_FORMATS": json.dumps(formats),
            "LITEPARSE_OCR_ENABLED": "False",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    record = parse_jsonl_output(result.stdout)
    meaningful = any(page_texts)
    assert record and record["status"] == (
        "succeeded" if meaningful or "json" in formats else "noresults"
    )
    output = tmp_path / "liteparse" / "document.pdf.txt"
    if meaningful:
        text = output.read_text()
        assert all(content in text for content in page_texts)
        assert all(
            f"--- Page {number} ---" in text for number in range(1, len(page_texts) + 1)
        )
        if page_texts == ("--- Page 1 ---",):
            assert text.count("--- Page 1 ---") == 2
    else:
        assert not output.exists()
    if "json" in formats:
        data = json.loads((tmp_path / "liteparse" / "document.pdf.json").read_text())
        assert [page["text"].strip() for page in data["pages"]] == list(page_texts)
        if len(page_texts) > 1 and meaningful:
            result = _run_hook(
                tmp_path,
                TEST_URL,
                {
                    "LITEPARSE_FORMATS": '["json"]',
                    "LITEPARSE_TARGET_PAGES": "1",
                    "LITEPARSE_OCR_ENABLED": "False",
                },
            )
            assert result.returncode == 0, result.stderr
            record = parse_jsonl_output(result.stdout)
            assert record and record["output_str"] == "liteparse/document.pdf.json"
            selected = json.loads((tmp_path / record["output_str"]).read_text())
            assert [page["text"].strip() for page in selected["pages"]] == [
                page_texts[0],
            ]
    assert source.read_bytes() == original


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


@pytest.mark.parametrize("source", ["googledrive", "dropbox", "googledocs", "embedded"])
def test_export_images_are_ocr_inputs(tmp_path, source):
    """Run actual LiteParse/Tesseract on raw exports and a zipped HTML image."""
    import zipfile

    require_tessdata_dir()
    image = _download_png(IMAGE_URL_OCR)
    snap = tmp_path / "snap"
    root = (
        snap / ("googledocs" if source == "embedded" else source) / "files" / "nested"
    )
    root.mkdir(parents=True)
    if source == "embedded":
        with zipfile.ZipFile(root / "document-html.zip", "w") as archive:
            archive.writestr("images/eurotext.png", image)
            archive.writestr("images/duplicate.png", image)
    else:
        (root / "eurotext.png").write_bytes(image)
    result = _run_hook(snap, IMAGE_URL_OCR)
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stderr
    text = _read_all_liteparse_text(snap).lower()
    assert all(word in text for word in ("quick", "brown", "fox")), text
    assert len(list((snap / "liteparse").glob("*.txt"))) == 1


def test_embedded_images_survive_duplicate_names_and_corrupt_members(tmp_path):
    """Real ZIP members with CRC damage do not overwrite or suppress valid inputs."""
    import hashlib
    import sys
    import zipfile

    snap = tmp_path / "snap"
    root = snap / "googledocs"
    root.mkdir(parents=True)
    first, second = _make_png(301, 301), _make_png(302, 302)
    archive_path = root / "document.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("broken.png", b"broken crc payload")
        archive.writestr("image.png", first)
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("image.png", second)
    archive_path.write_bytes(
        archive_path.read_bytes().replace(b"broken crc payload", b"damagedcrc payload"),
    )
    outside = tmp_path / "private.zip"
    with zipfile.ZipFile(outside, "w") as archive:
        archive.writestr("secret.png", _make_png(303, 303))
    (root / "escape.zip").symlink_to(outside)
    script = """
import importlib.util, json, os, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('liteparse_hook', sys.argv[1])
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)
scratch = hook.OUTPUT_DIR / '.images_test'
scratch.mkdir()
resolutions = []
file_stats = []
def profile(frame, event, arg):
    path = frame.f_locals.get('self')
    if isinstance(path, Path):
        if event == 'call' and frame.f_code.co_name == 'resolve':
            resolutions.append(str(path))
        if event == 'c_call' and (arg is os.lstat or (arg is os.stat and not frame.f_locals.get('follow_symlinks', True))):
            file_stats.append(str(path))
sys.setprofile(profile)
found = hook.find_document_sources(archive_dir=scratch)
sys.setprofile(None)
print(json.dumps({'digests': [hook._content_digest(path) for path, digest in found], 'resolutions': resolutions, 'file_stats': file_stats}))
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(LITEPARSE_HOOK)],
        cwd=snap,
        env={**os.environ, "SNAP_DIR": str(snap)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert set(observed["digests"]) == {
        hashlib.md5(first).hexdigest(),
        hashlib.md5(second).hexdigest(),
    }
    assert str(archive_path) not in observed["resolutions"]
    assert observed["file_stats"].count(str(archive_path)) == 1
    assert "Cannot read embedded image" in result.stderr


@pytest.mark.parametrize("include_valid_pdf", [False, True])
def test_parser_failure_is_failed_and_preserves_completed_files(
    tmp_path,
    include_valid_pdf,
):
    """The actual parser's nonzero exit must not become noresults or success."""
    sources = tmp_path / "responses"
    sources.mkdir()
    (sources / "broken.pdf").write_bytes(b"%PDF-1.7\ntruncated PDF document\n")
    if include_valid_pdf:
        (sources / "valid.pdf").write_bytes(_download_pdf(PDF_URL_A))
    result = _run_hook(tmp_path, PDF_URL_A, {"LITEPARSE_OCR_ENABLED": "false"})
    assert result.returncode == 1, (result.stdout, result.stderr)
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "failed", (record, result.stderr)
    assert "exited with code 1" in record["output_str"], record
    assert "error parsing" in result.stderr, result.stderr
    if include_valid_pdf:
        assert "Dummy PDF file" in (tmp_path / "liteparse/valid.pdf.txt").read_text()
    assert not (tmp_path / "liteparse/broken.pdf.txt").exists()
    assert not list((tmp_path / "liteparse").glob(".batch_*"))


@pytest.mark.parametrize("configured_tmp", [False, True])
def test_parser_timeout_preserves_completed_files(tmp_path, configured_tmp):
    """A stopped real PDF parser must not prevent unrelated documents completing."""
    import signal
    import time

    import psutil

    sources = tmp_path / "responses"
    sources.mkdir()
    pdf = _download_pdf(PDF_URL_A)
    large_pdf = _download_pdf("https://arxiv.org/pdf/1212.5225")
    (sources / "large.pdf").write_bytes(large_pdf)
    for index in range(16):
        # Valid trailing PDF comments make each real input distinct for dedup.
        (sources / f"document-{index:03}.pdf").write_bytes(
            pdf + f"\n% document {index:03}\n".encode(),
        )
    env = {
        **os.environ,
        "SNAP_DIR": str(tmp_path),
        "LITEPARSE_BINARY": require_liteparse_binary(),
        "LITEPARSE_OCR_ENABLED": "true",
        "LITEPARSE_TIMEOUT": "10",
        "LITEPARSE_BATCH_SIZE": "8",
        "LITEPARSE_PARALLEL_WORKERS": "2",
    }
    runtime_tmp = tmp_path.parent / f"runtime-{tmp_path.name}"
    runtime_tmp.mkdir()
    env["TMP_DIR"] = str(runtime_tmp) if configured_tmp else ""
    with (
        (tmp_path / "stdout.log").open("w") as stdout,
        (tmp_path / "stderr.log").open("w") as stderr,
    ):
        hook = subprocess.Popen(
            [str(LITEPARSE_HOOK), "--url", PDF_URL_A],
            cwd=tmp_path.parent,
            env=env,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )
        parser = None
        batch_scratch = None
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and hook.poll() is None:
                if parser is None:
                    for child in psutil.Process(hook.pid).children(recursive=True):
                        try:
                            args = child.cmdline()
                            if "batch-parse" in args:
                                batch_input = Path(args[args.index("batch-parse") + 1])
                                if batch_input.is_dir() and any(
                                    path.read_bytes() == large_pdf
                                    for path in batch_input.iterdir()
                                ):
                                    parser = child
                                    batch_scratch = batch_input.parent
                                    break
                        except (psutil.NoSuchProcess, psutil.AccessDenied):
                            # macOS can deny KERN_PROCARGS2 while a child is
                            # starting/exiting. Require an observable real
                            # parser and completed output within the same
                            # deadline below; an unreadable PID is not proof.
                            continue
                if parser is not None:
                    parser.send_signal(signal.SIGSTOP)
                    assert batch_scratch is not None
                    assert not batch_scratch.resolve().is_relative_to(
                        tmp_path.resolve(),
                    )
                    if configured_tmp:
                        assert batch_scratch.resolve().is_relative_to(
                            runtime_tmp.resolve(),
                        )
                    else:
                        assert batch_scratch.resolve().is_relative_to(
                            Path(tempfile.gettempdir()).resolve(),
                        )
                    break
                time.sleep(0.001)
            else:
                pytest.fail("Did not observe the real parser processing the large PDF")
            assert hook.wait(timeout=20) == 1
        finally:
            # Only this test's process group; also cleans a stopped child on failure.
            try:
                os.killpg(hook.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            hook.wait(timeout=10)
    output = (tmp_path / "stdout.log").read_text()
    record = parse_jsonl_output(output)
    assert record and record["status"] == "failed", output
    assert "timed out" in record["output_str"], record
    retained = list((tmp_path / "liteparse").glob("document-*.pdf.txt"))
    assert len(retained) == 16, (output, (tmp_path / "stderr.log").read_text())
    assert all("Dummy PDF file" in path.read_text() for path in retained)
    assert batch_scratch is not None
    assert not batch_scratch.exists()
    assert not list(runtime_tmp.iterdir())
    assert not list((tmp_path / "liteparse").glob(".batch_*"))


def test_queued_documents_share_one_hook_deadline(tmp_path):
    """Queued real parses cannot each restart the full hook timeout."""
    import time

    sources = tmp_path / "responses"
    sources.mkdir()
    pdf = _download_pdf(PDF_URL_A)
    for index in range(500):
        (sources / f"document-{index:03}.pdf").write_bytes(
            pdf + f"\n% document {index:03}\n".encode(),
        )
    started = time.monotonic()
    result = _run_hook(
        tmp_path,
        "https://archivebox.io/tests/",
        {
            "LITEPARSE_OCR_ENABLED": "false",
            "LITEPARSE_TIMEOUT": "10",
            "LITEPARSE_BATCH_SIZE": "500",
            "LITEPARSE_MAX_SOURCES": "0",
            "LITEPARSE_PARALLEL_WORKERS": "1",
        },
        install_tesseract=False,
    )
    assert time.monotonic() - started < 20
    assert result.returncode == 1, result.stdout + result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "failed", record
    assert "Hook deadline reached before parsing queued document" in result.stderr
    retained = list((tmp_path / "liteparse").glob("document-*.pdf.txt"))
    assert 0 < len(retained) < 500
    assert all("Dummy PDF file" in path.read_text() for path in retained)


@pytest.mark.parametrize("formats", [["text", "json"], ["text"], ["json"]])
@pytest.mark.parametrize("ocr_enabled", [True, False])
def test_requested_formats_parse_each_document_once(tmp_path, formats, ocr_enabled):
    """Both formats retain native CLI bytes without performing OCR twice."""
    import sys

    source_dir = tmp_path / "responses"
    source_dir.mkdir()
    sources = {
        "native.pdf": _download_pdf(PDF_URL_A),
        "scanned.pdf": _download_pdf(PDF_URL_OCR),
        "eurotext.png": _download_png(IMAGE_URL_OCR),
        "blank.png": _make_png(400, 400),
    }
    for name, content in sources.items():
        (source_dir / name).write_bytes(content)
    binary = require_liteparse_binary()
    env = {
        **os.environ,
        "SNAP_DIR": str(tmp_path),
        "LITEPARSE_BINARY": binary,
        "LITEPARSE_TESSERACT_BINARY": install_tesseract_binary(),
        "TESSDATA_PREFIX": require_tessdata_dir(),
        "LITEPARSE_FORMATS": json.dumps(formats),
        "LITEPARSE_OCR_ENABLED": str(ocr_enabled),
        "LITEPARSE_PARALLEL_WORKERS": "1",
    }
    for fmt in formats:
        expected_dir = tmp_path / f"expected-{fmt}"
        native = subprocess.run(
            [
                binary,
                "batch-parse",
                str(source_dir),
                str(expected_dir),
                "--format",
                fmt,
                "--num-workers",
                "1",
                "-q",
                *([] if ocr_enabled else ["--no-ocr"]),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert native.returncode == 0, native.stderr

    # Python's audit event observes real child commands without replacing them.
    script = """
import hashlib, json, runpy, sys
from pathlib import Path
commands = []
inputs = []
publications = []
def audit(event, args):
    if event == 'subprocess.Popen' and 'batch-parse' in args[1]:
        commands.append(args[1])
        batch = Path(args[1][args[1].index('batch-parse') + 1])
        inputs.extend({'symlink': p.is_symlink(), 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()} for p in batch.iterdir())
    if event == 'os.rename' and str(args[1]).endswith(('.txt', '.json')):
        publications.append(str(args[1]))
sys.addaudithook(audit)
hook, report = sys.argv[1:]
sys.argv = [hook, '--url', 'https://example.com/documents']
try:
    runpy.run_path(hook, run_name='__main__')
finally:
    Path(report).write_text(json.dumps({'commands': commands, 'inputs': inputs, 'publications': publications}))
"""
    report = tmp_path / "commands.json"
    result = subprocess.run(
        [sys.executable, "-c", script, str(LITEPARSE_HOOK), str(report)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout
    expected_sources = (
        sources
        if ocr_enabled
        else {
            name: content for name, content in sources.items() if name.endswith(".pdf")
        }
    )
    for name in expected_sources:
        for fmt in formats:
            extension = "txt" if fmt == "text" else "json"
            expected = (
                tmp_path / f"expected-{fmt}" / f"{Path(name).stem}.{extension}"
            ).read_bytes()
            if name == "blank.png" and fmt == "text":
                assert expected == b"\n--- Page 1 ---\n"
                assert not (tmp_path / "liteparse" / f"{name}.{extension}").exists()
                continue
            actual = (tmp_path / "liteparse" / f"{name}.{extension}").read_bytes()
            if fmt == "text":
                expected = f"<!-- source: {name} -->\n".encode() + expected
            assert actual == expected, (name, fmt)
    import hashlib

    observed = json.loads(report.read_text())
    commands = observed["commands"]
    # Native parsers must read original bytes from disposable local inputs,
    # not follow an absolute archive symlink and relist expired remote ancestors.
    assert all(not item["symlink"] for item in observed["inputs"]), observed
    assert sorted(item["sha256"] for item in observed["inputs"]) == sorted(
        hashlib.sha256(content).hexdigest() for content in expected_sources.values()
    )
    assert observed["publications"]
    assert all(not Path(path).is_absolute() for path in observed["publications"])
    assert all(
        (source_dir / name).read_bytes() == content for name, content in sources.items()
    )
    assert len(commands) == len(expected_sources), commands
    assert {path.suffix for path in (tmp_path / "liteparse").iterdir()} == {
        ".txt" if fmt == "text" else ".json" for fmt in formats
    }
