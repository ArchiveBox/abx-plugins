"""
Integration tests for forumdl plugin

Tests verify:
1. Hook script exists
2. Dependencies installed via validation hooks
3. Verify deps with abxpkg
4. Forum extraction works on forum URLs
5. JSONL output is correct
6. Config options work
7. Handles non-forum URLs gracefully
"""

import os
import re
import socket
import subprocess
import tempfile
import time
from pathlib import Path
import pytest

from abx_plugins.plugins.base.testing import (
    install_required_binary_from_config,
    parse_jsonl_output,
)

PLUGIN_DIR = Path(__file__).parent.parent
PLUGINS_ROOT = PLUGIN_DIR.parent
_FORUMDL_HOOK = next(PLUGIN_DIR.glob("on_Snapshot__*_forumdl.*"), None)
if _FORUMDL_HOOK is None:
    raise FileNotFoundError(f"Hook not found in {PLUGIN_DIR}")
FORUMDL_HOOK = _FORUMDL_HOOK
TEST_URL = "https://archivebox.io/tests/"

# Module-level cache for binary path
_forumdl_binary_path = None


def require_forumdl_binary() -> str:
    """Return forum-dl binary path or fail with actionable context."""
    binary_path = get_forumdl_binary_path()
    assert binary_path, (
        "forum-dl dependency resolution failed. required_binaries should resolve forum-dl automatically "
        "with macOS-compatible dependencies."
    )
    assert Path(binary_path).is_file(), f"forum-dl binary path invalid: {binary_path}"
    return binary_path


def get_forumdl_binary_path() -> str | None:
    """Get forum-dl binary path, installing via abxpkg if needed."""
    global _forumdl_binary_path
    if _forumdl_binary_path:
        return _forumdl_binary_path

    binary = install_required_binary_from_config(PLUGIN_DIR, "forum-dl")
    if binary and binary.abspath:
        _forumdl_binary_path = str(binary.abspath)
        return _forumdl_binary_path

    return None


def test_hook_script_exists():
    """Verify on_Snapshot hook exists."""
    assert FORUMDL_HOOK.exists(), f"Hook not found: {FORUMDL_HOOK}"


def test_verify_deps_with_abxpkg():
    """Verify forum-dl is installed by calling the REAL installation hooks."""
    binary_path = require_forumdl_binary()
    assert Path(binary_path).is_file(), (
        f"Binary path must be a valid file: {binary_path}"
    )


def test_handles_non_forum_url(local_http_base_url):
    """Test that forum-dl extractor handles non-forum URLs gracefully via hook."""

    binary_path = require_forumdl_binary()

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        env = os.environ.copy()
        env["FORUMDL_BINARY"] = binary_path
        env["SNAP_DIR"] = str(tmpdir)
        env.pop("ABXPKG_LIB_DIR", None)

        # Run forum-dl extraction hook on non-forum URL
        result = subprocess.run(
            [
                str(FORUMDL_HOOK),
                "--url",
                local_http_base_url,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )

        # Should exit 0 even for non-forum URL (graceful handling)
        assert result.returncode == 0, (
            f"Should handle non-forum URL gracefully: {result.stderr}"
        )

        # Parse clean JSONL output
        result_json = parse_jsonl_output(result.stdout)

        assert result_json, "Should have ArchiveResult JSONL output"
        assert result_json["status"] == "noresults", (
            f"Should report noresults for non-forum URL: {result_json}"
        )
        assert result_json["output_str"] == "No forum found", result_json


def test_config_save_forumdl_false_skips(tmp_path):
    """A disabled hook must not install forum-dl before reporting skipped."""

    with tempfile.TemporaryDirectory() as tmpdir:
        env = os.environ.copy()
        env["FORUMDL_ENABLED"] = "False"
        env["SNAP_DIR"] = str(tmpdir)
        env["ABXPKG_LIB_DIR"] = str(tmp_path / "lib")
        env.pop("FORUMDL_BINARY", None)

        result = subprocess.run(
            [
                str(FORUMDL_HOOK),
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
        assert result_json["output_str"] == "FORUMDL_ENABLED=False", result_json
        assert not (tmp_path / "lib" / "uv" / "packages" / "forum-dl").exists()


def test_downloader_error_is_not_noresults(tmp_path):
    """A forum-dl invocation error must not masquerade as an empty forum."""
    result = subprocess.run(
        [str(FORUMDL_HOOK), "--url=https://news.ycombinator.com/item?id=1"],
        cwd=tmp_path,
        env={
            **os.environ,
            "FORUMDL_BINARY": require_forumdl_binary(),
            "FORUMDL_ARGS_EXTRA": '["--archivebox-invalid-option"]',
            "SNAP_DIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "unrecognized arguments" in result.stderr, result.stderr
    assert result.returncode != 0, (result.stdout, result.stderr)
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "failed", record
    assert "unrecognized arguments" in record["output_str"], record


def test_dead_hackernews_story_error_is_not_noresults(tmp_path):
    """The real HN tombstone triggers forum-dl's missing-title validation error."""
    result = subprocess.run(
        [str(FORUMDL_HOOK), "--url=https://news.ycombinator.com/item?id=50018417"],
        cwd=tmp_path,
        env={
            **os.environ,
            "FORUMDL_BINARY": require_forumdl_binary(),
            "SNAP_DIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "validation error for Thread" in result.stderr, result.stderr
    assert result.returncode != 0, (result.stdout, result.stderr)
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "failed", record
    assert "validation error for Thread" in record["output_str"], record


def test_config_timeout(local_http_base_url):
    """A non-forum response completes within the configured deadline."""

    binary_path = require_forumdl_binary()

    with tempfile.TemporaryDirectory() as tmpdir:
        env = os.environ.copy()
        env["FORUMDL_BINARY"] = binary_path
        env["FORUMDL_TIMEOUT"] = "30"
        env["SNAP_DIR"] = str(tmpdir)
        env.pop("ABXPKG_LIB_DIR", None)

        start_time = time.time()
        result = subprocess.run(
            [
                str(FORUMDL_HOOK),
                "--url",
                local_http_base_url,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=35,
        )
        elapsed_time = time.time() - start_time

        assert result.returncode == 0, (
            f"Should complete without hanging: {result.stderr}"
        )
        assert elapsed_time <= 35.0, (
            f"Should complete within 35 seconds, took {elapsed_time:.2f}s"
        )
        result_json = parse_jsonl_output(result.stdout)
        assert result_json == {
            "type": "ArchiveResult",
            "status": "noresults",
            "output_str": "No forum found",
        }, result_json


def test_config_timeout_ends_unresponsive_connection(tmp_path):
    """The hook deadline ends forum-dl waiting on a TCP peer."""
    binary_path = require_forumdl_binary()
    # A listening socket completes TCP connection establishment, but without
    # an accepting reader it cannot answer HTTP. This exercises actual blocked
    # network I/O without depending on an external website's availability.
    # Give forum-dl a longer socket deadline so only FORUMDL_TIMEOUT can end it.
    # Live forum download/content acceptance remains in test_real_forum_url.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        started = time.monotonic()
        result = subprocess.run(
            [str(FORUMDL_HOOK), f"--url=http://127.0.0.1:{listener.getsockname()[1]}/"],
            cwd=tmp_path,
            env={
                **os.environ,
                "FORUMDL_BINARY": binary_path,
                "FORUMDL_TIMEOUT": "10",
                "FORUMDL_ARGS": '["--timeout=60", "--retries=0"]',
                "SNAP_DIR": str(tmp_path),
            },
            capture_output=True,
            text=True,
            timeout=20,
        )
        elapsed = time.monotonic() - started
        listener.settimeout(1)
        with listener.accept()[0] as peer:
            peer.settimeout(1)
            assert peer.recv(4096).startswith(b"GET /"), "forum-dl never requested HTTP"
    assert result.returncode != 0, (result.stdout, result.stderr)
    assert 10 <= elapsed < 20, elapsed
    assert parse_jsonl_output(result.stdout) == {
        "type": "ArchiveResult",
        "status": "failed",
        "output_str": "Timed out after 10 seconds",
    }, (result.stdout, result.stderr)


def test_real_forum_url():
    """Test that forum-dl extracts content from a real HackerNews thread with jsonl output.

    Uses our Pydantic v2 compatible wrapper to fix forum-dl 0.3.0's incompatibility.
    """

    binary_path = require_forumdl_binary()

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        # Use HackerNews - one of the most reliable forum-dl extractors
        forum_url = "https://news.ycombinator.com/item?id=1"

        env = os.environ.copy()
        env["FORUMDL_BINARY"] = binary_path
        env["FORUMDL_TIMEOUT"] = "60"
        env["FORUMDL_OUTPUT_FORMAT"] = "jsonl"  # Use jsonl format
        env["SNAP_DIR"] = str(tmpdir)
        env.pop("ABXPKG_LIB_DIR", None)
        start_time = time.time()
        result = subprocess.run(
            [
                str(FORUMDL_HOOK),
                "--url",
                forum_url,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=90,
        )
        elapsed_time = time.time() - start_time

        # Should succeed with our Pydantic v2 wrapper
        assert result.returncode == 0, (
            f"Should extract forum successfully: {result.stderr}"
        )

        # Parse JSONL output
        result_json = parse_jsonl_output(result.stdout)

        assert result_json, (
            f"Should have ArchiveResult JSONL output. stdout: {result.stdout}"
        )
        assert result_json == {
            "type": "ArchiveResult",
            "status": "succeeded",
            "output_str": "forumdl/forum.jsonl",
        }, result_json

        # Check that forum files were downloaded
        output_files = sorted(tmpdir.glob("**/*"))
        forum_files = [f for f in output_files if f.is_file()]

        assert forum_files == [
            tmpdir / "forumdl" / "discussion-forum-posting.jsonld",
            tmpdir / "forumdl" / "forum.jsonl",
        ], f"Should have downloaded at least one forum file. Files: {output_files}"

        # Verify the JSONL file has content
        jsonl_file = tmpdir / "forumdl" / "forum.jsonl"
        assert jsonl_file.exists(), "Should have created forum.jsonl"
        assert jsonl_file.stat().st_size > 0, "forum.jsonl should not be empty"
        first_line = jsonl_file.read_text(encoding="utf-8").splitlines()[0]
        assert first_line.startswith("{"), first_line

        print(
            f"Successfully extracted {len(forum_files)} file(s) in {elapsed_time:.2f}s",
        )


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def test_google_drive_board_metadata_is_noresults(tmp_path):
    """forum-dl misidentifies Drive as phpBB and emits only a board record."""
    binary = require_forumdl_binary()
    url = "https://drive.google.com/drive/folders/1KpLl_1tcK0eeehzN980zbG-3M2nhbVks"
    for _ in range(2):
        result = subprocess.run(
            [str(FORUMDL_HOOK), f"--url={url}"],
            cwd=tmp_path,
            env={
                **os.environ,
                "FORUMDL_BINARY": binary,
                "FORUMDL_TIMEOUT": "60",
                "SNAP_DIR": str(tmp_path),
            },
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert result.returncode == 0, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "noresults", (record, result.stderr)
        assert not (tmp_path / "forumdl/forum.jsonl").exists()


def test_redirected_phpbb_probe_is_noresults(httpserver, tmp_path):
    """A site that redirects forum-dl's phpBB probe must not be taken for phpBB.

    forum-dl detects phpBB by fetching <url>/viewforum.php and accepting any
    page whose <html> has a dir attribute. Facebook redirects that unknown
    subpath to the post's canonical URL, whose <html dir="ltr"> passed the
    check, and forum-dl then crashed with a bare ValueError mapping the
    requested post URL to a node of that "board". Reproduce it locally.
    """
    post = '<!doctype html><html lang="en" dir="ltr"><body><p>A social post</p></body></html>'
    httpserver.expect_request(
        re.compile(r"^/posts/(123|canonical-456)/?$"),
    ).respond_with_data(
        post,
        content_type="text/html",
    )
    httpserver.expect_request(re.compile(r".*/viewforum\.php$")).respond_with_data(
        "",
        status=302,
        headers={"Location": "/posts/canonical-456/"},
    )
    httpserver.expect_request(re.compile(".*")).respond_with_data(
        "Not Found",
        status=404,
    )
    result = subprocess.run(
        [str(FORUMDL_HOOK), f"--url={httpserver.url_for('/posts/123')}"],
        cwd=tmp_path,
        env={
            **os.environ,
            "FORUMDL_BINARY": require_forumdl_binary(),
            "SNAP_DIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "ValueError" not in result.stderr, result.stderr
    assert "ExtractorNotFoundError" in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record == {
        "type": "ArchiveResult",
        "status": "noresults",
        "output_str": "No forum found",
    }, (record, result.stderr)
    assert not (tmp_path / "forumdl" / "forum.jsonl").exists()


@pytest.mark.parametrize("forum_link", ["", '<a href="ucp.php">Profile</a>'])
def test_binary_phpbb_probe_is_not_decoded(httpserver, tmp_path, forum_link):
    """A compressed binary at the probe URL is not a forum document."""
    import gzip

    payload = tmp_path / "binary.gz"
    with gzip.GzipFile(filename=payload, mode="wb") as compressed:
        for _ in range(512):
            compressed.write(bytes(1024 * 1024))
    httpserver.expect_request("/viewforum.php").respond_with_data(
        payload.read_bytes(),
        content_type="application/octet-stream",
        headers={"Content-Encoding": "gzip"},
    )
    httpserver.expect_request(re.compile(".*")).respond_with_data(
        f"<!doctype html><html><body>A page, not a forum.{forum_link}</body></html>",
        content_type="text/html",
    )
    result = subprocess.run(
        [str(FORUMDL_HOOK), f"--url={httpserver.url_for('/')}"],
        cwd=tmp_path,
        env={
            **os.environ,
            "FORUMDL_BINARY": require_forumdl_binary(),
            "FORUMDL_TIMEOUT": "10",
            "SNAP_DIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert sum(
        request.path == "/viewforum.php" for request, _ in httpserver.log
    ) == int(bool(forum_link))
    assert parse_jsonl_output(result.stdout) == {
        "type": "ArchiveResult",
        "status": "noresults",
        "output_str": "No forum found",
    }
    assert not (tmp_path / "forumdl" / "forum.jsonl").exists()


@pytest.mark.parametrize(
    "url",
    [
        "https://www.facebook.com/nikisweeting/posts/pfbid02fqyuKpQ8m8P9RDi4Nzpgmcg2nitD1iXaZDGdWXaqKZLEef8a7ANWLDpwYrZ66Hhml",
        "https://en.wikipedia.org/wiki/Control_theory",
        "https://news.ycombinator.com/threads?id=nikisweeting&next=39187646",
        "https://news.ycombinator.com/from?site=allanrbo.blogspot.com",
    ],
)
def test_unsupported_forum_url_is_noresults(tmp_path, url):
    """Unsupported URLs must not be mistaken for downloadable boards or threads."""
    result = subprocess.run(
        [str(FORUMDL_HOOK), f"--url={url}"],
        cwd=tmp_path,
        env={
            **os.environ,
            "FORUMDL_BINARY": require_forumdl_binary(),
            "SNAP_DIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert "ValueError" not in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record == {
        "type": "ArchiveResult",
        "status": "noresults",
        "output_str": "No forum found",
    }, (record, result.stderr)
    assert not (tmp_path / "forumdl" / "forum.jsonl").exists()
