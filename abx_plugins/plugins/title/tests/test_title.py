"""
Integration tests for title plugin

Tests verify:
1. Plugin script exists
2. Node.js is available
3. Title extraction works from deterministic local pages
4. Output file contains actual page title
5. Handles various title sources (<title>, og:title, twitter:title)
6. Config options work (TITLE_TIMEOUT)
"""

import subprocess
import tempfile
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    get_plugin_dir,
    parse_jsonl_output,
)
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    CHROME_NAVIGATE_HOOK,
    chrome_session,
    get_test_env,
)

pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")


PLUGIN_DIR = get_plugin_dir(__file__)
_TITLE_HOOK = get_hook_script(PLUGIN_DIR, "on_Snapshot__*_title.*")
if _TITLE_HOOK is None:
    raise FileNotFoundError(f"Hook not found in {PLUGIN_DIR}")
TITLE_HOOK = _TITLE_HOOK
TEST_URL = "http://example.invalid/"
CHROME_STARTUP_TIMEOUT_SECONDS = 45


@pytest.fixture
def title_test_urls(httpserver):
    """Serve deterministic local pages for title extraction tests."""
    httpserver.expect_request("/").respond_with_data(
        """
        <!doctype html>
        <html>
        <head><title>Example Domain</title></head>
        <body><h1>Local Title Fixture</h1></body>
        </html>
        """.strip(),
        content_type="text/html",
    )
    httpserver.expect_request("/404").respond_with_data(
        """
        <!doctype html>
        <html>
        <head><title>Not Found Fixture</title></head>
        <body><h1>Not Found</h1></body>
        </html>
        """.strip(),
        content_type="text/html",
        status=404,
    )
    httpserver.expect_request("/redirect").respond_with_data(
        "",
        status=302,
        headers={"Location": "/"},
    )

    return {
        "base": httpserver.url_for("/"),
        "not_found": httpserver.url_for("/404"),
        "redirect": httpserver.url_for("/redirect"),
    }


def run_title_capture(title_dir, snapshot_chrome_dir, env, url, snapshot_id):
    nav_result = subprocess.run(
        [
            str(CHROME_NAVIGATE_HOOK),
            f"--url={url}",
            f"--snapshot-id={snapshot_id}",
        ],
        cwd=str(snapshot_chrome_dir),
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    result = subprocess.run(
        [str(TITLE_HOOK), f"--url={url}"],
        cwd=title_dir,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    return nav_result, result


def assert_title_succeeded(result, title_dir, expected_title):
    assert result.returncode == 0, f"Extraction failed: {result.stderr}"
    record = parse_jsonl_output(result.stdout)
    assert record == {
        "type": "ArchiveResult",
        "status": "succeeded",
        "output_str": expected_title,
        "output_json": {
            "@context": "https://schema.org",
            "@graph": [
                {
                    "@type": "MediaObject",
                    "name": "title_source",
                    "position": 0,
                    "contentUrl": "title.txt",
                    "encodingFormat": "text/plain",
                },
            ],
        },
    }
    title_file = title_dir / "title.txt"
    assert title_file.read_text().strip() == expected_title


def test_hook_script_exists():
    """Verify hook script exists."""
    assert TITLE_HOOK.exists(), f"Hook script not found: {TITLE_HOOK}"


def test_post_metadata_title_wins_over_generic_document_title(tmp_path, httpserver):
    # The actual Instagram reel in #1670 keeps a brand-only document title,
    # even after rendering, but exposes its caption in Open Graph metadata.
    expected_title = "Instagram: Nailed it 😆🛹👏"
    httpserver.expect_request("/favicon.ico").respond_with_data(b"", status=204)
    httpserver.expect_request("/post").respond_with_data(
        f'<title>Instagram</title><meta property="og:title" content="{expected_title}">',
        content_type="text/html; charset=utf-8",
    )
    url = httpserver.url_for("/post")
    with chrome_session(
        tmp_path,
        test_url=url,
        navigate=False,
        timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
    ) as (_process, _pid, snapshot_chrome_dir, env):
        title_dir = snapshot_chrome_dir.parent / "title"
        title_dir.mkdir(exist_ok=True)
        nav_result, result = run_title_capture(
            title_dir,
            snapshot_chrome_dir,
            env,
            url,
            "test-post",
        )
        assert nav_result.returncode == 0, nav_result.stderr
        assert_title_succeeded(result, title_dir, expected_title)
    httpserver.check_assertions()


@pytest.mark.parametrize("browser_agent", ["", "Explicit browser UA"])
def test_title_uses_configured_user_agent_and_rendered_dom(
    tmp_path,
    httpserver,
    browser_agent,
):
    # #1670 described static Instagram titles and a curl-only setting. The
    # current title hook reads the settled browser DOM: verify both the actual
    # request UA and a JavaScript title, not just the config dictionary.
    expected_agent = browser_agent or "ArchiveBox title regression UA"
    httpserver.expect_request("/favicon.ico").respond_with_data(b"", status=204)
    httpserver.expect_request(
        "/title",
        headers={"User-Agent": expected_agent},
    ).respond_with_data(
        "<title>Initial title</title><script>document.title = 'Rendered title with configured UA';</script>",
        content_type="text/html",
    )
    url = httpserver.url_for("/title")
    with chrome_session(
        tmp_path,
        test_url=url,
        navigate=False,
        timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        env_overrides={
            "USER_AGENT": "ArchiveBox title regression UA",
            "CHROME_USER_AGENT": browser_agent,
        },
    ) as (_process, _pid, snapshot_chrome_dir, env):
        title_dir = snapshot_chrome_dir.parent / "title"
        title_dir.mkdir(exist_ok=True)
        nav_result, result = run_title_capture(
            title_dir,
            snapshot_chrome_dir,
            env,
            url,
            "test-snapshot",
        )
        assert nav_result.returncode == 0, nav_result.stderr
        assert_title_succeeded(result, title_dir, "Rendered title with configured UA")
    httpserver.check_assertions()


def test_extracts_title_from_example_com(title_test_urls):
    """Test full workflow: extract title from deterministic local fixture."""

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        with chrome_session(
            tmpdir,
            test_url=title_test_urls["base"],
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (
            _process,
            _pid,
            snapshot_chrome_dir,
            env,
        ):
            title_dir = snapshot_chrome_dir.parent / "title"
            title_dir.mkdir(exist_ok=True)

            nav_result, result = run_title_capture(
                title_dir,
                snapshot_chrome_dir,
                env,
                title_test_urls["base"],
                "test789",
            )
            assert nav_result.returncode == 0, f"Navigation failed: {nav_result.stderr}"

        assert_title_succeeded(result, title_dir, "Example Domain")


def test_fails_without_chrome_session():
    """Test that title plugin fails when chrome session is missing."""

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        snap_dir = tmpdir / "snap"
        title_dir = snap_dir / "title"
        title_dir.mkdir(parents=True, exist_ok=True)
        env = get_test_env() | {"SNAP_DIR": str(snap_dir)}

        # Run title extraction
        result = subprocess.run(
            [str(TITLE_HOOK), f"--url={TEST_URL}"],
            cwd=title_dir,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

        assert result.returncode != 0, (
            f"Should fail without chrome session: {result.stderr}"
        )
        result_json = parse_jsonl_output(result.stdout)
        assert result_json, f"Should have ArchiveResult JSONL output: {result.stdout}"
        assert result_json["status"] == "failed"
        assert (
            "No Chrome session found (chrome plugin must run first)"
            in result_json["output_str"]
        )
        assert "No Chrome session found (chrome plugin must run first)" in result.stderr


def test_config_timeout_honored(title_test_urls):
    """Test that TITLE_TIMEOUT config is respected."""

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        # Set very short timeout (fixture page should still succeed)
        env_override = {"TITLE_TIMEOUT": "5"}

        with chrome_session(
            tmpdir,
            test_url=title_test_urls["base"],
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (
            _process,
            _pid,
            snapshot_chrome_dir,
            env,
        ):
            title_dir = snapshot_chrome_dir.parent / "title"
            title_dir.mkdir(exist_ok=True)
            env.update(env_override)

            nav_result, result = run_title_capture(
                title_dir,
                snapshot_chrome_dir,
                env,
                title_test_urls["base"],
                "testtimeout",
            )
            assert nav_result.returncode == 0, f"Navigation failed: {nav_result.stderr}"

        assert_title_succeeded(result, title_dir, "Example Domain")


def test_handles_https_urls():
    """Test HTTPS title extraction against our published stable test page."""
    test_url = "https://archivebox.io/tests/"

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        with chrome_session(
            tmpdir,
            test_url=test_url,
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (
            _process,
            _pid,
            snapshot_chrome_dir,
            env,
        ):
            title_dir = snapshot_chrome_dir.parent / "title"
            title_dir.mkdir(exist_ok=True)
            env["TITLE_TIMEOUT"] = "5"

            nav_result, result = run_title_capture(
                title_dir,
                snapshot_chrome_dir,
                env,
                test_url,
                "testhttps",
            )

        assert nav_result.returncode == 0, (
            f"HTTPS navigation failed: {nav_result.stderr}"
        )
        assert_title_succeeded(result, title_dir, "ArchiveBox Test Page")


def test_handles_404_gracefully(title_test_urls):
    """Test that title plugin handles 404 pages."""

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        with chrome_session(
            tmpdir,
            test_url=title_test_urls["not_found"],
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (
            _process,
            _pid,
            snapshot_chrome_dir,
            env,
        ):
            title_dir = snapshot_chrome_dir.parent / "title"
            title_dir.mkdir(exist_ok=True)

            nav_result, result = run_title_capture(
                title_dir,
                snapshot_chrome_dir,
                env,
                title_test_urls["not_found"],
                "test404",
            )
            assert nav_result.returncode == 1, nav_result.stdout
            assert parse_jsonl_output(nav_result.stdout) == {
                "type": "ArchiveResult",
                "status": "failed",
                "output_str": "HTTP 404: document request failed",
                "output_json": {
                    "status": 404,
                    "final_url": title_test_urls["not_found"],
                },
            }

        assert_title_succeeded(result, title_dir, "Not Found Fixture")


def test_handles_redirects(title_test_urls):
    """Test that title plugin handles redirects correctly."""

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        with chrome_session(
            tmpdir,
            test_url=title_test_urls["redirect"],
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (
            _process,
            _pid,
            snapshot_chrome_dir,
            env,
        ):
            title_dir = snapshot_chrome_dir.parent / "title"
            title_dir.mkdir(exist_ok=True)

            nav_result, result = run_title_capture(
                title_dir,
                snapshot_chrome_dir,
                env,
                title_test_urls["redirect"],
                "testredirect",
            )
            assert nav_result.returncode == 0, f"Navigation failed: {nav_result.stderr}"

        assert_title_succeeded(result, title_dir, "Example Domain")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
