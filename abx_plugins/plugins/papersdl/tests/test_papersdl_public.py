# ci-environment: provider-public
"""Download real paper PDFs and verify live publisher/provider responses."""

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path
from urllib.request import urlopen

import pytest

from abx_plugins.plugins.base.testing import parse_jsonl_output
from abx_plugins.plugins.papersdl.tests.test_papersdl import (
    PAPERSDL_HOOK,
    PLUGIN_DIR,
    check_papersdl_proxy_environment,
    check_provider_connection_failure,
    require_papersdl_binary,
)


def _read_pdf_first_page(binary_path: str, path: Path) -> tuple[int, str]:
    result = subprocess.run(
        [
            "uv",
            "run",
            "--no-project",
            "--no-sync",
            "--python",
            str(Path(binary_path).resolve().with_name("python")),
            "python",
            "-c",
            "import json, pymupdf, sys; doc = pymupdf.open(sys.argv[1]); "
            "print(json.dumps([len(doc), doc[0].get_text()]))",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    pages, first_page = json.loads(result.stdout)
    return pages, first_page


def test_open_paper_download_does_not_probe_mirrors(tmp_path):
    """An advertised open PDF must finish before unrelated mirror discovery."""
    result = subprocess.run(
        [
            require_papersdl_binary(),
            "-v",
            "fetch",
            "10.21105/joss.01112",
            "-o",
            str(tmp_path),
        ],
        env={
            **os.environ,
            "PYTHONPATH": str(PLUGIN_DIR / "papers-dl-patches"),
            "UNPAYWALL_EMAIL": "unpaywall-papersdl@archivebox.io",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    pdfs = list(tmp_path.glob("*.pdf"))
    assert len(pdfs) == 1, result.stdout + result.stderr
    assert pdfs[0].read_bytes().startswith(b"%PDF-")
    assert pdfs[0].stat().st_size > 10000
    assert "Successfully downloaded paper" in result.stdout
    assert "Sci-Hub" not in result.stderr, result.stderr
    assert "SciDB" not in result.stderr, result.stderr


def test_handles_non_paper_url():
    """Test that papers-dl extractor handles non-paper URLs gracefully via hook."""
    binary_path = require_papersdl_binary()

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        env = os.environ.copy()
        env["PAPERSDL_BINARY"] = binary_path

        # Run papers-dl extraction hook on non-paper URL
        result = subprocess.run(
            [
                str(PAPERSDL_HOOK),
                "--url",
                "https://archivebox.io/tests/",
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )

        # Should exit 0 even for non-paper URL
        assert result.returncode == 0, (
            f"Should handle non-paper URL gracefully: {result.stderr}"
        )

        # Parse clean JSONL output
        result_json = parse_jsonl_output(result.stdout)

        assert result_json, "Should have ArchiveResult JSONL output"
        assert result_json["status"] == "noresults", (
            f"Non-paper URL should report noresults: {result_json}"
        )
        assert result_json["output_str"] == "No papers found", result_json


def test_config_timeout():
    """Test that PAPERSDL_TIMEOUT config is respected."""
    binary_path = require_papersdl_binary()

    with tempfile.TemporaryDirectory() as tmpdir:
        env = os.environ.copy()
        env["PAPERSDL_BINARY"] = binary_path
        env["PAPERSDL_TIMEOUT"] = "30"

        result = subprocess.run(
            [
                str(PAPERSDL_HOOK),
                "--url",
                "https://archivebox.io/tests/",
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

        assert result.returncode == 0, "Should complete without hanging"
        result_json = parse_jsonl_output(result.stdout)
        assert result_json == {
            "type": "ArchiveResult",
            "status": "noresults",
            "output_str": "No papers found",
        }, result_json


def test_acl_anthology_downloads_official_paper_without_doi(tmp_path):
    url = "https://aclanthology.org/2022.parlaclarin-1.1/"
    binary = require_papersdl_binary()
    result = subprocess.run(
        [str(PAPERSDL_HOOK), "--url", url],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "DATA_DIR": str(tmp_path),
            "PLUGIN_CACHE_DIR": str(tmp_path / "cache/users/reader/plugins"),
            "PAPERSDL_BINARY": binary,
            "PAPERSDL_ARGS": '["--verbose", "fetch"]',
            "PAPERSDL_ARGS_EXTRA": "[]",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout + result.stderr
    pdf = tmp_path / record["output_str"]
    assert list((tmp_path / "papersdl").glob("*.pdf")) == [pdf]
    # The same proceedings have valid PDFs for the volume and the front matter.
    pages, first_page = _read_pdf_first_page(binary, pdf)
    assert pages == 6
    assert "parlamint ii: the show must go on" in " ".join(
        first_page.casefold().split(),
    )
    assert "https://aclanthology.org/2022.parlaclarin-1.1.pdf" in result.stderr
    assert "matching providers: ['publisher']" in result.stderr


@pytest.mark.parametrize(
    ("paper_id", "title"),
    [
        ("1706.03762", "Attention Is All You Need"),
        ("2001.08361", "Scaling Laws for Neural Language Models"),
        ("2310.13548", "TOWARDS UNDERSTANDING SYCOPHANCY IN LANGUAGE MODELS"),
    ],
)
def test_real_public_paper_download(paper_id, title):
    """Test that papers-dl downloads a real public paper PDF via DOI or arXiv URL."""
    binary_path = require_papersdl_binary()

    paper_url = f"https://arxiv.org/abs/{paper_id}"
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        env = os.environ.copy()
        env["PAPERSDL_BINARY"] = binary_path
        env["PAPERSDL_TIMEOUT"] = "120"
        env["PAPERSDL_ARGS"] = '["--verbose", "fetch"]'
        env["PAPERSDL_ARGS_EXTRA"] = '["--providers", "arxiv"]'
        env["SNAP_DIR"] = str(tmpdir)

        env["DATA_DIR"] = str(tmpdir.parent)
        env["PLUGIN_CACHE_DIR"] = str(tmpdir / "cache/users/reader/plugins")
        result = subprocess.run(
            [
                str(PAPERSDL_HOOK),
                "--url",
                paper_url,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
        )

        assert result.returncode == 0, (
            f"Paper download should succeed: stdout={result.stdout} stderr={result.stderr}"
        )

        assert "Finding paper title" in result.stderr, result.stderr
        result_json = parse_jsonl_output(result.stdout)
        assert result_json, f"Should emit ArchiveResult JSONL. stdout: {result.stdout}"
        assert result_json["type"] == "ArchiveResult", result_json
        assert result_json["status"] == "succeeded", result_json

        papersdl_dir = tmpdir / "papersdl"
        downloaded_files = sorted(
            path for path in papersdl_dir.iterdir() if path.is_file()
        )
        pdf_files = [path for path in downloaded_files if path.suffix.lower() == ".pdf"]
        assert len(pdf_files) == 1, (
            f"Expected exactly one downloaded PDF: {downloaded_files}"
        )

        output_path = pdf_files[0]
        # An arXiv-only query has no known DOI metadata. Keep the byte-derived
        # name rather than resolving a DOI from the paper's bibliography.
        pdf_bytes = output_path.read_bytes()
        assert output_path.name == f"{hashlib.md5(pdf_bytes).hexdigest()}.pdf", (
            result.stderr
        )
        _, first_page = _read_pdf_first_page(binary_path, output_path)
        assert title.lower() in " ".join(first_page.lower().split()), first_page
        assert paper_id in first_page, first_page
        assert result_json["output_str"] == f"papersdl/{output_path.name}", result_json
        assert output_path.stat().st_size > 0, (
            f"Downloaded paper file is empty: {output_path}"
        )

        # A scheduled revisit still discovers references and replays the unchanged PDF.
        following = tmpdir / "following"
        following.mkdir()
        hit = subprocess.run(
            [str(PAPERSDL_HOOK), "--url", paper_url],
            cwd=following,
            capture_output=True,
            text=True,
            env={
                **env,
                "SNAP_DIR": str(following),
                "CACHE_CANDIDATES": json.dumps(
                    [{"snapdir": tmpdir.name, "url": paper_url, "same_schedule": True}],
                ),
            },
            timeout=180,
        )
        assert hit.returncode == 0, hit.stderr
        saved = parse_jsonl_output(hit.stdout)
        assert saved and saved["status"] == "succeeded", hit.stdout
        assert "Downloading paper:" not in hit.stderr
        assert (
            following / saved["output_str"]
        ).read_bytes() == output_path.read_bytes()

        # A restarted capture overwrites its own files. The second successful
        # download must remain visible instead of being reported as noresults.
        original_bytes = output_path.read_bytes()
        repeated = subprocess.run(
            [str(PAPERSDL_HOOK), "--url", paper_url],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
        )
        assert repeated.returncode == 0, repeated.stdout + repeated.stderr
        assert parse_jsonl_output(repeated.stdout) == result_json
        assert list(papersdl_dir.glob("*.pdf")) == [output_path]
        assert output_path.read_bytes() == original_bytes


@pytest.mark.parametrize("saved_html", [False, True])
def test_download_paper_linked_from_article(tmp_path, saved_html):
    """Download the paper linked by a real page whose own URL has no identifier."""
    article_url = "https://huggingface.co/papers/1706.03762"
    if saved_html:
        with urlopen(article_url, timeout=30) as response:
            content = response.read()
        assert b"https://arxiv.org/abs/1706.03762" in content
        dom = tmp_path / "dom" / "output.html"
        dom.parent.mkdir()
        dom.write_bytes(content)

    result = subprocess.run(
        [str(PAPERSDL_HOOK), "--url", article_url],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PAPERSDL_BINARY": require_papersdl_binary(),
            "PAPERSDL_TIMEOUT": "120",
            "PAPERSDL_ARGS": '["--verbose", "fetch"]',
            "SNAP_DIR": str(tmp_path),
        },
        timeout=180,
    )
    assert result.returncode == 0, result.stderr
    assert "Finding paper title" in result.stderr, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded", result.stdout + result.stderr
    pdfs = list((tmp_path / "papersdl").glob("*.pdf"))
    assert len(pdfs) == 1, pdfs
    assert pdfs[0].read_bytes().startswith(b"%PDF-"), pdfs[0]
    assert record["output_str"] == f"papersdl/{pdfs[0].name}", record


def test_download_linked_and_inline_citations(tmp_path):
    """Real PDFs for linked DOI aliases and an unlinked inline arXiv citation."""
    dom = tmp_path / "dom" / "output.html"
    dom.parent.mkdir()
    dom.write_text(
        """<!doctype html><html><head>
        <meta name="citation_doi" content="10.48550/arXiv.1706.03762">
        </head><body><article>
        <p>The Transformer paper is
        <a href="https://doi.org/10.48550%2FarXiv.1706.03762?source=citation">Attention Is All You Need</a>
        (DOI: 10.48550/arXiv.<em>1706.03762</em>).
        Its <a href="https://arxiv.org/pdf/1706.03762.pdf">PDF</a> is also available.</p>
        <p>BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding
        (arXiv: 1810.04805).</p>
        </article></body></html>""",
    )
    result = subprocess.run(
        [str(PAPERSDL_HOOK), "--url", "https://example.com/research-notes"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PAPERSDL_BINARY": require_papersdl_binary(),
            "PAPERSDL_TIMEOUT": "120",
            "PAPERSDL_ARGS": '["--verbose", "fetch"]',
            "SNAP_DIR": str(tmp_path),
        },
        timeout=180,
    )
    assert result.returncode == 0, result.stderr
    assert "Finding paper title" in result.stderr, result.stderr
    assert parse_jsonl_output(result.stdout) == {
        "type": "ArchiveResult",
        "status": "succeeded",
        "output_str": "2 PDFs downloaded",
    }, result.stdout + result.stderr
    pdfs = list((tmp_path / "papersdl").glob("*.pdf"))
    assert len(pdfs) == 2, pdfs
    assert all(path.read_bytes().startswith(b"%PDF-") for path in pdfs)


@pytest.mark.parametrize(
    ("identifier", "provider"),
    [
        ("10.21105/joss.01112", "unpaywall"),
        ("10.1086/322460", "unpaywall"),
        ("10.1086/322460", "pmc,unpaywall"),
        ("10.1101/833400v1.full.pdf", "biorxiv"),
    ],
)
def test_vendored_doi_provider_downloads_pdf(tmp_path, identifier, provider):
    """Exercise the installed PyPI CLI through the real hook and vendored providers."""
    import json

    url = (
        f"https://www.biorxiv.org/content/{identifier}"
        if provider == "biorxiv"
        else f"https://doi.org/{identifier}"
    )
    result = subprocess.run(
        [str(PAPERSDL_HOOK), "--url", url],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "PAPERSDL_BINARY": require_papersdl_binary(),
            "PAPERSDL_ARGS": json.dumps(["-v", "fetch"]),
            "PAPERSDL_ARGS_EXTRA": json.dumps(["--providers", provider]),
            "PAPERSDL_UNPAYWALL_EMAIL": "unpaywall-papersdl@archivebox.io",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    record = parse_jsonl_output(result.stdout)
    assert record is not None, result.stdout
    pdfs = list((tmp_path / "papersdl").glob("*.pdf"))
    # These exact external refusals are expected only when every selected
    # provider finished without a PDF. A successful fallback stays succeeded.
    biorxiv_rate_limit = provider == "biorxiv" and (
        f"error: ClientResponseError: 429, message='Too Many Requests', url='{url}'"
        in result.stderr
    )
    if biorxiv_rate_limit:
        # A refused request is a failed capture, not a completed empty search.
        assert result.returncode == 1, result.stderr
        assert record["status"] == "failed", record
        assert (
            "No PDF downloaded; 1 provider request(s) failed (ClientResponseError)"
            in record["output_str"]
        )
        assert not pdfs, pdfs
        return
    assert result.returncode == 0, result.stderr
    assert record["status"] == "succeeded", (record, result.stderr)
    if provider == "pmc,unpaywall":
        assert "matching providers: ['pmc']" in result.stderr
        assert "matching providers: ['unpaywall']" in result.stderr
    assert len(pdfs) == 1, result.stdout
    assert record["output_str"] == f"papersdl/{pdfs[0].name}"
    assert pdfs[0].read_bytes().startswith(b"%PDF-")
    assert pdfs[0].stat().st_size > 10_000
    if identifier == "10.1086/322460":
        assert pdfs[0].name == (
            "Timescale Stretch Parameterization of Type Ia "
            "SupernovaB‐Band Light Curves.pdf"
        )


def test_pmc_public_dataset_downloads_supported_doi(tmp_path):
    """Download a real published DOI PDF from NLM's public Article Datasets."""
    doi = "10.1126/sciadv.1602552"
    pmcid = "PMC5375639.1"
    dataset = "https://pmc-oa-opendata.s3.amazonaws.com/"
    # Match the DOI against NLM metadata and require the exact published PMC
    # version, not a browser-only manuscript or a third-party DOI search.
    with urlopen(f"{dataset}metadata/{pmcid}.json", timeout=15) as response:
        metadata = json.load(response)
    assert metadata["doi"] == doi and not metadata["is_manuscript"]
    assert metadata["pdf_url"].startswith(f"s3://pmc-oa-opendata/{pmcid}/{pmcid}.pdf?")
    result = subprocess.run(
        [
            require_papersdl_binary(),
            "fetch",
            pmcid,
            "--providers",
            "pmc",
            "--output",
            str(tmp_path),
        ],
        env={**os.environ, "PYTHONPATH": str(PLUGIN_DIR / "papers-dl-patches")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        f"Successfully downloaded paper from {dataset}{pmcid}/{pmcid}.pdf"
        in result.stdout
    )
    files = list(tmp_path.glob("*.pdf"))
    assert len(files) == 1 and files[0].read_bytes().startswith(b"%PDF-")
    assert files[0].stat().st_size > 100_000


@pytest.mark.parametrize("no_proxy", ["*"])
def test_papersdl_respects_proxy_environment(tmp_path, no_proxy):
    check_papersdl_proxy_environment(tmp_path, no_proxy)


@pytest.mark.parametrize("providers", ["publisher,unpaywall", "scidb,unpaywall"])
def test_provider_connection_failure_is_not_an_empty_search(tmp_path, providers):
    check_provider_connection_failure(tmp_path, providers)


def test_cited_papers_have_independent_downloads_and_cache_entries(tmp_path):
    binary = require_papersdl_binary()
    ids = ["1706.03762", "2001.08361"]
    url = "https://en.wikipedia.org/wiki/Large_language_model"
    env = {
        **os.environ,
        "DATA_DIR": str(tmp_path),
        "PLUGIN_CACHE_DIR": str(tmp_path / "cache/users/reader/plugins"),
        "CACHE_CANDIDATES": json.dumps(
            [{"snapdir": "article", "url": url, "same_schedule": True}],
        ),
        "PAPERSDL_BINARY": binary,
        "PAPERSDL_ARGS": json.dumps(["--verbose", "fetch"]),
        "PAPERSDL_ARGS_EXTRA": json.dumps(["--providers", "arxiv"]),
    }

    def capture(name, citations):
        snapshot = tmp_path / name
        dom = snapshot / "dom"
        dom.mkdir(parents=True)
        (dom / "output.html").write_text(
            "".join(
                f'<p><a href="https://arxiv.org/abs/{paper}">arXiv:{paper}</a></p>'
                for paper in citations
            ),
        )
        result = subprocess.run(
            [str(PAPERSDL_HOOK), "--url", url],
            cwd=snapshot,
            env={**env, "SNAP_DIR": str(snapshot)},
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert result.returncode == 0, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "succeeded", result.stdout
        files = list((snapshot / "papersdl").glob("*.pdf"))
        assert len(files) == len(citations), result.stderr
        for path in files:
            assert path.name == f"{hashlib.md5(path.read_bytes()).hexdigest()}.pdf"
        return files, result.stderr

    files, log = capture("article", ids)
    # Each papers-dl process must see only its own writes. Concurrent scans of a
    # shared directory could attribute both papers to the same citation.
    destinations = [
        Path(line.split("Saving file to ", 1)[1]).parent
        for line in log.splitlines()
        if "Saving file to " in line
    ]
    assert len(set(destinations)) == len(ids), log
    for paper in ids:
        reused, log = capture(paper, [paper])
        assert "Downloading paper:" not in log, log
        assert reused[0].name in {path.name for path in files}
        assert paper in _read_pdf_first_page(binary, reused[0])[1]
