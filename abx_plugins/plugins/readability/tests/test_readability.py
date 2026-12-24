"""
Integration tests for readability plugin

Tests verify:
1. Validate hook checks for readability-extractor binary
2. Verify deps with abxpkg
3. Extraction works against real example.com content
"""

import json
import os
import re
import signal
import subprocess
import tempfile
from pathlib import Path

import pytest
import psutil

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    get_plugin_dir,
    install_required_binary_from_config,
    parse_jsonl_output,
)


PLUGIN_DIR = get_plugin_dir(__file__)
PLUGINS_ROOT = PLUGIN_DIR.parent
_READABILITY_HOOK = get_hook_script(PLUGIN_DIR, "on_Snapshot__*_readability.*")
if _READABILITY_HOOK is None:
    raise FileNotFoundError(f"Hook not found in {PLUGIN_DIR}")
READABILITY_HOOK = _READABILITY_HOOK
TEST_URL = "https://example.com"

# Module-level cache for binary path
_readability_binary_path = None


@pytest.fixture(scope="module", autouse=True)
def readability_collection_cache(tmp_path_factory):
    """Keep dependency preflight and hook launches in one real collection cache."""
    previous_lib_dir = os.environ.get("ABXPKG_LIB_DIR")
    lib_dir = (
        Path(previous_lib_dir)
        if previous_lib_dir
        else tmp_path_factory.mktemp("readability_collection_lib")
    )
    os.environ["ABXPKG_LIB_DIR"] = str(lib_dir)
    try:
        yield lib_dir
    finally:
        if previous_lib_dir is None:
            os.environ.pop("ABXPKG_LIB_DIR", None)
        else:
            os.environ["ABXPKG_LIB_DIR"] = previous_lib_dir


def create_example_html(tmpdir: Path) -> Path:
    """Create sample HTML that looks like example.com with enough content for Readability."""
    singlefile_dir = tmpdir / "singlefile"
    singlefile_dir.mkdir()

    html_file = singlefile_dir / "singlefile.html"
    html_file.write_text(f"""
<!DOCTYPE html>
<html>
<head>
    <title>Example Article</title>
    <meta property="og:title" content="Example Article">
    <meta name="author" content="Example Author">
    <!-- DOM capture scripts can push the source charset beyond the sniffer window. -->
    <script>{"x" * 2048}</script>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
</head>
<body>
    <article>
        <h1>Example Article</h1>
        <div class="content">
            <p>This domain is for use in illustrative examples in documents. You may use this
            domain in literature without prior coordination or asking for permission.</p>

            <p>Example domains are maintained by the Internet Assigned Numbers Authority (IANA)
            to provide a well-known address for documentation purposes. This helps authors create
            examples that readers can understand without confusion about actual domain ownership.</p>

            <p>The practice of using example domains dates back to the early days of the internet.
            These reserved domains ensure that example code and documentation doesn't accidentally
            point to real, active websites that might change or disappear over time.</p>

            <p>For more information about example domains and their history, you can visit the
            IANA website. They maintain several example domains including example.com, example.net,
            and example.org, all specifically reserved for this purpose.</p>

            <p>Encoding check: café in Montréal…</p>

            <picture>
                <source srcset="/assets/example.webp 1x, /assets/example-2.webp 2x">
                <img src="/assets/example.svg" srcset="/assets/example-2.svg 2x" alt="Example illustration">
            </picture>
            <img src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==" alt="Inline image">

            <p><a href="https://www.iana.org/domains/example">More information about example domains...</a></p>
        </div>
    </article>
</body>
</html>
    """)
    assert html_file.read_bytes().index(b'<meta charset="utf-8">') > 1024

    return html_file


def require_readability_binary() -> str:
    """Return readability-extractor binary path or fail with actionable context."""
    binary_path = get_readability_binary_path()
    assert binary_path, (
        "readability-extractor dependency resolution failed. required_binaries should resolve "
        "the binary automatically in this test environment."
    )
    assert Path(binary_path).is_file(), (
        f"readability-extractor binary path invalid: {binary_path}"
    )
    assert Path(binary_path).is_relative_to(Path(os.environ["ABXPKG_LIB_DIR"])), (
        "readability-extractor must be projected into the active collection cache"
    )
    return binary_path


def get_readability_binary_path() -> str | None:
    """Get readability-extractor binary path, installing via abxpkg if needed."""
    global _readability_binary_path
    if _readability_binary_path and Path(_readability_binary_path).is_file():
        return _readability_binary_path

    binary = install_required_binary_from_config(
        PLUGIN_DIR,
        "readability-extractor",
    )
    if binary and binary.abspath:
        _readability_binary_path = str(binary.abspath)
        return _readability_binary_path

    return None


def test_hook_script_exists():
    """Verify hook script exists."""
    assert READABILITY_HOOK.exists(), f"Hook script not found: {READABILITY_HOOK}"


def test_verify_deps_with_abxpkg():
    """Verify readability-extractor resolves through the real dependency preflight."""
    binary_path = require_readability_binary()
    assert Path(binary_path).is_file(), (
        f"Binary path must be a valid file: {binary_path}"
    )


def test_direct_hook_resolves_dependencies_and_extracts_article():
    """Run the installed hook exactly as a user-facing executable.

    WHY: ``required_plugins`` selects DOM as the default HTML producer;
    Responses is only an optional archived-image source. The cleanup barrier
    settles enabled background producers before extraction. The hook shebang
    tells abxpkg which binaries this process needs. Launching
    the real hook with no READABILITY_BINARY override proves abxpkg resolves and
    exports readability-extractor from the hook's own config.
    """
    require_readability_binary()

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        snap_dir = tmpdir / "snap"
        snap_dir.mkdir(parents=True, exist_ok=True)

        # Create example.com HTML for readability to process
        source = create_example_html(snap_dir)
        source.write_text(
            source.read_text().replace(
                "</picture>",
                '</picture><img src="/assets/example.svg" alt="Repeated illustration">'
                '<img src="/assets/%65xample.svg?copy=1" alt="Same archived path">'
                f'<img src="/assets/{"x" * 512}" alt="Indexed image">'
                f'<img src="/assets/{"y" * 512}" alt="Uncaptured image">'
                '<img src="/assets/collision.svg" alt="Parent image path">'
                '<img src="/assets/collision.svg/nested.svg" alt="Conflicting image path">',
            ),
        )
        archived_image = (
            snap_dir / "responses" / "image" / "example.com" / "assets" / "example.svg"
        )
        archived_image.parent.mkdir(parents=True)
        archived_image.write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>')
        # Long URLs have a canonical response body but no URL-shaped alias.
        body = snap_dir / "responses" / "all" / "diagram.svg"
        body.parent.mkdir()
        body.write_bytes(archived_image.read_bytes())
        (snap_dir / "responses" / "index.jsonl").write_text(
            json.dumps(
                {
                    "method": "GET",
                    "status": 200,
                    "url": TEST_URL + "/assets/" + "x" * 512,
                    "path": "./all/diagram.svg",
                    "resourceType": "image",
                },
            ),
        )
        wget_image = snap_dir / "wget" / "example.com" / "assets" / "example.svg"
        wget_image.parent.mkdir(parents=True)
        wget_image.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg"><text>wget</text></svg>',
        )
        conflicting_image = (
            snap_dir
            / "wget"
            / "example.com"
            / "assets"
            / "collision.svg"
            / "nested.svg"
        )
        conflicting_image.parent.mkdir(parents=True)
        conflicting_image.write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>')
        archived_image.with_name("collision.svg").write_bytes(
            archived_image.read_bytes(),
        )
        stale_image = snap_dir / "readability" / "images" / "stale.example" / "old.png"
        stale_image.parent.mkdir(parents=True)
        stale_image.symlink_to("missing.png")

        # Run readability extraction (should find the binary)
        env = os.environ.copy()
        env["SNAP_DIR"] = str(snap_dir)
        env.pop("READABILITY_BINARY", None)
        with subprocess.Popen(
            [
                str(READABILITY_HOOK),
                "--url",
                TEST_URL,
            ],
            cwd=tmpdir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        ) as process:
            try:
                stdout, stderr = process.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                root = psutil.Process(process.pid)
                for child in [root, *root.children(recursive=True)]:
                    try:
                        print(
                            child.as_dict(
                                attrs=["pid", "ppid", "cmdline", "status", "cpu_times"],
                            ),
                        )
                    except psutil.NoSuchProcess:
                        pass
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
                raise
            result = subprocess.CompletedProcess(
                process.args,
                process.returncode,
                stdout,
                stderr,
            )

        assert result.returncode == 0, f"Extraction failed: {result.stderr}"

        # Parse clean JSONL output
        result_json = parse_jsonl_output(result.stdout)

        assert result_json, "Should have ArchiveResult JSONL output"
        assert result_json["status"] == "succeeded", f"Should succeed: {result_json}"

        # Verify output files exist (hook writes to current directory)
        html_file = snap_dir / "readability" / "content.html"
        txt_file = snap_dir / "readability" / "content.txt"
        json_file = snap_dir / "readability" / "article.json"

        assert html_file.exists(), "content.html not created"
        assert txt_file.exists(), "content.txt not created"
        assert json_file.exists(), "article.json not created"

        # Verify HTML content contains REAL example.com text
        html_content = html_file.read_text()
        assert len(html_content) > 100, (
            f"HTML content too short: {len(html_content)} bytes"
        )
        assert "example domain" in html_content.lower(), (
            "Missing 'Example Domain' in HTML"
        )
        assert "café in Montréal…" in html_content
        assert (
            "illustrative examples" in html_content.lower()
            or "use in" in html_content.lower()
            or "literature" in html_content.lower()
        ), "Missing example.com description in HTML"
        assert html_content.startswith("<!doctype html>")
        assert "reader view" not in html_content.lower()
        assert "reader mode" not in html_content.lower()
        assert "<header" not in html_content.lower()
        assert "<body><main><article>" in html_content
        assert "main { width: 100%; min-height: 100vh" in html_content
        assert "article { width: min(100%, 72rem); margin: 0 auto" in html_content
        assert (
            "article table { width: 100% !important; max-width: 100% !important"
            in html_content
        )
        assert (
            'article :is(div, section, article, main, figure, p, td, th)[style*="width"]'
            in html_content
        )
        assert 'src="./images/example.com/assets/example.svg"' in html_content
        assert html_content.count('src="./images/example.com/assets/example.svg"') == 3
        assert 'src="./images/example.com/diagram.svg"' in html_content
        assert (
            snap_dir / "readability/images/example.com/diagram.svg"
        ).resolve() == body.resolve()
        assert "Uncaptured image" not in html_content
        assert 'src="./images/example.com/assets/collision.svg"' in html_content
        assert "Conflicting image path" not in html_content
        assert "srcset=" not in html_content
        assert "data:image" not in html_content
        readability_image = (
            snap_dir
            / "readability"
            / "images"
            / "example.com"
            / "assets"
            / "example.svg"
        )
        assert readability_image.is_symlink()
        assert readability_image.resolve() == archived_image.resolve()
        assert (
            readability_image.with_name("collision.svg").read_bytes()
            == archived_image.read_bytes()
        )
        assert not stale_image.is_symlink()
        assert "../responses" not in html_content

        # Verify text content contains REAL example.com text
        txt_content = txt_file.read_text()
        assert len(txt_content) > 50, (
            f"Text content too short: {len(txt_content)} bytes"
        )
        assert "example" in txt_content.lower(), "Missing 'example' in text"
        assert "café in Montréal…" in txt_content
        assert "café in Montréal…" not in result.stderr
        assert '"textContent"' not in result.stderr
        phases = re.findall(
            r"\[readability\] phase=(\S+) elapsed_ms=(\d+)",
            result.stderr,
        )
        assert [phase for phase, _ in phases] == [
            "source-read",
            "extractor-finished",
            "outputs-saved",
        ]
        elapsed = [int(value) for _, value in phases]
        assert elapsed == sorted(elapsed)

        # Verify JSON metadata
        json_data = json.loads(json_file.read_text())
        assert isinstance(json_data, dict), "article.json should be a dict"


def test_falls_back_to_wget_images():
    """Readability should use wget requisites when response capture is unavailable."""
    binary_path = require_readability_binary()

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        snap_dir = tmpdir / "snap"
        snap_dir.mkdir(parents=True)
        page = create_example_html(snap_dir)
        archived_image = snap_dir / "wget" / "example.com" / "assets" / "example.svg"
        archived_image.parent.mkdir(parents=True)
        saved = snap_dir / "responses" / "all" / "image.svg"
        saved.parent.mkdir(parents=True)
        saved.write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>')
        archived_image.symlink_to(saved)
        # The preferred responses alias is poisoned; use the safe wget alias,
        # which itself points to a different plugin in this same snapshot.
        private = tmpdir / "private.svg"
        private.write_text("synthetic private image")
        poisoned = snap_dir / "responses/image/example.com/assets/example.svg"
        poisoned.parent.mkdir(parents=True)
        poisoned.symlink_to(private)
        # An ordinary response URL can also be a link to the retained body.
        # Only the latter is available when a peer replays shared storage.
        page.write_text(
            page.read_text().replace(
                "</picture>",
                '</picture><img src="/assets/inline.svg">',
            ),
        )
        poisoned.with_name("inline.svg").symlink_to(saved)
        env = os.environ.copy()
        env["SNAP_DIR"] = str(snap_dir)
        env["READABILITY_BINARY"] = binary_path

        result = subprocess.run(
            [str(READABILITY_HOOK), "--url", TEST_URL],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )

        assert result.returncode == 0, result.stderr
        html_content = (snap_dir / "readability" / "content.html").read_text()
        readability_image = (
            snap_dir
            / "readability"
            / "images"
            / "example.com"
            / "assets"
            / "example.svg"
        )
        assert 'src="./images/example.com/assets/example.svg"' in html_content
        assert "srcset=" not in html_content
        assert "data:image" not in html_content
        assert readability_image.is_symlink()
        assert readability_image.resolve() == archived_image.resolve()
        assert "../wget" not in html_content
        assert 'src="../responses/all/image.svg"' in html_content


def test_omits_unarchived_images():
    """Readability should stay self-contained when responses and wget are absent."""
    binary_path = require_readability_binary()

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        snap_dir = tmpdir / "snap"
        snap_dir.mkdir(parents=True)
        create_example_html(snap_dir)
        env = os.environ.copy()
        env["SNAP_DIR"] = str(snap_dir)
        env["READABILITY_BINARY"] = binary_path

        result = subprocess.run(
            [str(READABILITY_HOOK), "--url", TEST_URL],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )

        assert result.returncode == 0, result.stderr
        html_content = (snap_dir / "readability" / "content.html").read_text()
        assert "<img" not in html_content.lower()
        assert "<source" not in html_content.lower()
        assert "<picture" not in html_content.lower()
        assert "example.svg" not in html_content
        assert "data:image" not in html_content
        assert not (snap_dir / "readability" / "images").exists()


@pytest.mark.parametrize("source", ["empty", "missing", "blocked"])
def test_empty_article_and_extractor_errors_are_distinct(tmp_path, source):
    dom = tmp_path / "dom"
    dom.mkdir()
    (dom / "output.html").write_text("<html><body></body></html>")
    # The CLI takes its input path first. Have the installed extractor open
    # a missing file to exercise a real Node error with the same exit code
    # as its explicit empty-article diagnostic.
    path = tmp_path / "input.html"
    if source == "blocked":
        # No writer opens this FIFO, so Node cannot finish reading the file.
        os.mkfifo(path)
    args = [] if source == "empty" else [str(path)]
    result = subprocess.run(
        [str(READABILITY_HOOK), "--url", TEST_URL],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "READABILITY_BINARY": require_readability_binary(),
            "READABILITY_ARGS": json.dumps(args),
            "READABILITY_TIMEOUT": "6" if source == "blocked" else "30",
        },
    )
    record = parse_jsonl_output(result.stdout)
    assert record
    if source == "blocked":
        assert result.returncode == 1
        assert record["status"] == "failed"
        assert "timed out" in record["output_str"]
    elif source == "missing":
        assert "ENOENT" in result.stderr
        assert result.returncode == 1
        assert record["status"] == "failed"
    else:
        assert "Readability was unable to parse article text" in result.stderr
        assert result.returncode == 0
        assert record["status"] == "noresults"
    assert not (tmp_path / "readability" / "article.json").exists()


def test_node_heap_exhaustion_is_failed_not_noresults(tmp_path):
    binary_path = require_readability_binary()
    snap_dir = tmp_path / "snap"
    snap_dir.mkdir()
    create_example_html(snap_dir)
    env = {
        **os.environ,
        "SNAP_DIR": str(snap_dir),
        "READABILITY_BINARY": binary_path,
        "NODE_OPTIONS": "--max-old-space-size=16",
    }
    result = subprocess.run(
        [str(READABILITY_HOOK), "--url", "https://archivebox.io/tests/"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert "heap out of memory" in result.stderr
    assert result.returncode == 1
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "failed"
    assert "signal" in record["output_str"]
    assert not (snap_dir / "readability" / "article.json").exists()


def test_fails_gracefully_without_html_source():
    """Test that extraction returns noresults when no HTML source is available."""
    binary_path = require_readability_binary()

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        snap_dir = tmpdir / "snap"
        snap_dir.mkdir(parents=True, exist_ok=True)

        # Don't create any HTML source files

        env = os.environ.copy()
        env["SNAP_DIR"] = str(snap_dir)
        env["READABILITY_BINARY"] = binary_path
        result = subprocess.run(
            [
                str(READABILITY_HOOK),
                "--url",
                TEST_URL,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )

        assert result.returncode == 0, "Should exit 0 without HTML source"
        combined_output = result.stdout + result.stderr
        assert (
            "no html source" in combined_output.lower()
            or "not found" in combined_output.lower()
            or "ERROR=" in combined_output
        ), "Should report missing HTML source"
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "noresults"


def test_prefers_dom_output_over_singlefile_when_both_exist(
    tmp_path: Path,
    real_competing_html_snapshot,
):
    binary_path = require_readability_binary()
    snap_dir = real_competing_html_snapshot(tmp_path, "readability-precedence")
    env = os.environ.copy()
    env["SNAP_DIR"] = str(snap_dir)
    env["READABILITY_BINARY"] = binary_path
    result = subprocess.run(
        [str(READABILITY_HOOK), "--url", TEST_URL],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    output_dir = snap_dir / "readability"
    html_content = (output_dir / "content.html").read_text().lower()
    txt_content = (output_dir / "content.txt").read_text().lower()
    assert "example domain" in html_content
    assert "example domain" in txt_content
    assert "archivebox" not in html_content
    assert "archivebox" not in txt_content
    metadata = json.loads((output_dir / "article.json").read_text())
    assert isinstance(metadata, dict)


def test_invalid_extractor_output_keeps_diagnostics(tmp_path):
    """A real CLI option returning non-article output must remain diagnosable."""
    binary = require_readability_binary()
    create_example_html(tmp_path)
    version = subprocess.check_output([binary, "--version"], text=True).strip()
    result = subprocess.run(
        [str(READABILITY_HOOK), "--url", TEST_URL],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "READABILITY_BINARY": binary,
            "READABILITY_ARGS": '["--version"]',
        },
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record is not None
    assert record["status"] == "noresults"
    assert version in result.stderr.splitlines()
    assert not (tmp_path / "readability" / "content.html").exists()


def test_large_inline_fallback_does_not_duplicate_payload_across_hook_processes(
    tmp_path: Path,
):
    import hashlib
    import time

    binary = require_readability_binary()
    source = create_example_html(tmp_path)
    before, after = source.read_text().split("</article>", 1)
    before = before.replace(
        "This domain is for use",
        "Preserved Unicode article 🧪. This domain is for use",
    )
    # A valid SVG data URL plus non-BMP prose reproduces Unicode widening in
    # the Python wrapper while its Node child independently loads the source.
    # Keep this larger than the spare process-tree budget: retaining the raw
    # byte buffer until Node starts must also fail, even without Unicode widening.
    with source.open("wb") as output:
        output.write(
            (
                before
                + "<img src=\"data:image/svg+xml,%3Csvg%20xmlns=%22http://www.w3.org/2000/svg%22%3E%3Cmetadata%3E(diagram's)"
            ).encode(),
        )
        for _ in range(224):
            output.write(b"x" * (1024 * 1024))
        output.write(b'%3C/metadata%3E%3C/svg%3E" alt="large"></article>')
        output.write(after.encode())
    with source.open("rb") as original:
        original_hash = hashlib.file_digest(original, "sha256").hexdigest()
    env = {**os.environ, "SNAP_DIR": str(tmp_path), "READABILITY_BINARY": binary}
    peak = 0
    started = time.monotonic()
    with (
        (tmp_path / "stdout.log").open("w+") as stdout,
        (tmp_path / "stderr.log").open("w+") as stderr,
    ):
        with subprocess.Popen(
            [str(READABILITY_HOOK), "--url", TEST_URL],
            env=env,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        ) as process:
            root = psutil.Process(process.pid)
            identity = root.create_time()
            try:
                while process.poll() is None:
                    assert root.create_time() == identity
                    rss = 0
                    try:
                        children = root.children(recursive=True)
                    except psutil.NoSuchProcess:
                        break
                    for child in [root, *children]:
                        try:
                            rss += child.memory_info().rss
                        except psutil.NoSuchProcess:
                            pass
                    peak = max(peak, rss)
                    assert peak < 384 * 1024**2, (
                        f"Inline resources inflated hook process tree to {peak} bytes"
                    )
                    assert time.monotonic() - started < 30
                    time.sleep(0.02)
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=5)
            stderr.seek(0)
            assert process.returncode == 0, stderr.read()
            stdout.seek(0)
            record = parse_jsonl_output(stdout.read())
    assert record is not None
    assert record["status"] == "succeeded"
    assert (
        "Preserved Unicode article 🧪"
        in (tmp_path / "readability/content.txt").read_text()
    )
    assert (tmp_path / "readability/content.html").stat().st_size < 100_000
    with source.open("rb") as original:
        assert hashlib.file_digest(original, "sha256").hexdigest() == original_hash


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def test_dom_input_succeeds_with_responses_disabled(tmp_path):
    """Readability needs HTML, not an enabled network response recorder."""
    config = json.loads((PLUGIN_DIR / "config.json").read_text())
    assert config["required_plugins"] == ["dom"]
    assert config["wait_for_background_cleanup"] is True
    binary = require_readability_binary()
    source = create_example_html(tmp_path)
    dom = tmp_path / "dom"
    dom.mkdir()
    source.rename(dom / "output.html")
    source.parent.rmdir()
    result = subprocess.run(
        [str(READABILITY_HOOK), "--url", TEST_URL],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "READABILITY_BINARY": binary,
            "RESPONSES_ENABLED": "false",
        },
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded"
    assert (
        "example domain"
        in (tmp_path / "readability" / "content.txt").read_text().lower()
    )
    assert not (tmp_path / "responses").exists()
