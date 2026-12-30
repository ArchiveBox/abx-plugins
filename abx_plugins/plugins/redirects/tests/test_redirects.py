"""
Tests for the redirects plugin.

Tests the real redirects hook with actual URLs to verify
redirect chain capture.
"""

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    get_plugin_dir,
    start_process_and_wait_for_ready,
)
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    CHROME_NAVIGATE_HOOK,
    chrome_session,
)

pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")


# Get the path to the redirects hook
PLUGIN_DIR = get_plugin_dir(__file__)
REDIRECTS_HOOK = get_hook_script(PLUGIN_DIR, "on_Snapshot__*_redirects.*")


class TestRedirectsPlugin:
    """Test the redirects plugin."""

    def test_redirects_hook_exists(self):
        """Redirects hook script should exist."""
        assert REDIRECTS_HOOK is not None, (
            "Redirects hook not found in plugin directory"
        )
        assert REDIRECTS_HOOK.exists(), f"Hook not found: {REDIRECTS_HOOK}"


class TestRedirectsWithChrome:
    """Integration tests for redirects plugin with Chrome."""

    def setup_method(self, _method=None):
        """Set up test environment."""
        self.temp_dir = Path(tempfile.mkdtemp())

    def teardown_method(self, _method=None):
        """Clean up."""
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_redirects_captures_navigation(self, chrome_test_urls):
        """Redirects hook should capture redirect-chain records from navigation."""
        test_url = chrome_test_urls["redirect_url"]
        snapshot_id = "test-redirects-snapshot"

        try:
            with chrome_session(
                self.temp_dir,
                crawl_id="test-redirects-crawl",
                snapshot_id=snapshot_id,
                test_url=test_url,
                navigate=False,
                timeout=30,
            ) as (chrome_process, chrome_pid, snapshot_chrome_dir, env):
                # Use the environment from chrome_session (already has CHROME_HEADLESS=true)

                # Run redirects hook with the active Chrome session (background hook)
                result = start_process_and_wait_for_ready(
                    [
                        str(REDIRECTS_HOOK),
                        f"--url={test_url}",
                        f"--snapshot-id={snapshot_id}",
                    ],
                    cwd=snapshot_chrome_dir,
                    env=env,
                )

                nav_result = subprocess.run(
                    [
                        str(CHROME_NAVIGATE_HOOK),
                        f"--url={test_url}",
                        f"--snapshot-id={snapshot_id}",
                    ],
                    cwd=str(snapshot_chrome_dir),
                    capture_output=True,
                    text=True,
                    timeout=120,
                    env=env,
                )
                assert nav_result.returncode == 0, (
                    f"Navigation failed: {nav_result.stderr}\nStdout: {nav_result.stdout}"
                )

                # Check for output file
                snap_dir = Path(env["SNAP_DIR"])
                redirects_output = snap_dir / "redirects" / "redirects.jsonl"

                # Finite bg hook should exit on its own after the settle window.
                stdout, stderr = result.communicate(timeout=20)
                assert "Traceback" not in stderr
                assert "Error:" not in stderr

                assert redirects_output.exists(), (
                    f"redirects.jsonl not created in {redirects_output.parent}"
                )
                content = redirects_output.read_text().strip()
                assert content, "redirects.jsonl should not be empty"

                redirects_records = []
                for line in content.split("\n"):
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        redirects_records.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue

                assert redirects_records, "No redirect records captured"
                assert any(record.get("to_url") for record in redirects_records), (
                    f"Redirect records missing to_url: {redirects_records}"
                )
                assert any(
                    record.get("type") == "http"
                    and str(record.get("status")) in {"301", "302", "303", "307", "308"}
                    for record in redirects_records
                ), f"No HTTP redirect captured: {redirects_records}"

                archive_result = None
                for line in stdout.split("\n"):
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if record.get("type") == "ArchiveResult":
                        archive_result = record
                        break
                assert archive_result is not None, (
                    "Missing ArchiveResult from redirects hook"
                )
                assert archive_result.get("status") == "succeeded", (
                    f"Redirects hook did not report success: {archive_result}"
                )

        except RuntimeError:
            raise

    def test_redirects_hook_signals_ready_before_navigation(self, chrome_test_urls):
        """Navigation can start immediately after the Process readiness signal."""
        test_url = chrome_test_urls["redirect_url"]
        snapshot_id = "test-redirects-ready"

        with chrome_session(
            self.temp_dir,
            crawl_id="test-redirects-crawl",
            snapshot_id=snapshot_id,
            test_url=test_url,
            navigate=False,
            timeout=30,
        ) as (_chrome_process, _chrome_pid, snapshot_chrome_dir, env):
            result = start_process_and_wait_for_ready(
                [
                    str(REDIRECTS_HOOK),
                    f"--url={test_url}",
                    f"--snapshot-id={snapshot_id}",
                ],
                cwd=snapshot_chrome_dir,
                env=env,
            )

            assert result.poll() is None

            nav_result = subprocess.run(
                [
                    str(CHROME_NAVIGATE_HOOK),
                    f"--url={test_url}",
                    f"--snapshot-id={snapshot_id}",
                ],
                cwd=str(snapshot_chrome_dir),
                capture_output=True,
                text=True,
                timeout=120,
                env=env,
            )
            assert nav_result.returncode == 0, (
                f"Navigation failed: {nav_result.stderr}\nStdout: {nav_result.stdout}"
            )

            _stdout, stderr = result.communicate(timeout=20)
            assert result.returncode == 0, stderr

    @pytest.mark.parametrize(
        ("directive", "kind"),
        [
            (
                "<script>setTimeout(() => location.assign('/jump'), 1000)</script>",
                "javascript",
            ),
            ('<meta http-equiv="refresh" content="1;url=/jump">', "meta_refresh"),
        ],
    )
    def test_client_redirect_followed_by_http_redirect(
        self,
        httpserver,
        directive,
        kind,
    ):
        httpserver.expect_request("/start").respond_with_data(
            f"<html><head>{directive}</head><body>Redirecting</body></html>",
            content_type="text/html",
        )
        httpserver.expect_request("/jump").respond_with_data(
            "",
            status=302,
            headers={"Location": "/destination"},
        )
        httpserver.expect_request("/destination").respond_with_data(
            "<html><title>Destination</title></html>",
            content_type="text/html",
        )
        start, jump, destination = (
            httpserver.url_for(path) for path in ("/start", "/jump", "/destination")
        )
        with chrome_session(
            self.temp_dir,
            test_url=start,
            navigate=False,
            timeout=30,
        ) as (_, _, chrome, env):
            recorder = start_process_and_wait_for_ready(
                [str(REDIRECTS_HOOK), f"--url={start}"],
                cwd=chrome,
                env=env,
            )
            navigation = subprocess.run(
                [str(CHROME_NAVIGATE_HOOK), f"--url={start}"],
                cwd=chrome,
                capture_output=True,
                text=True,
                timeout=60,
                env=env,
            )
            assert navigation.returncode == 0, navigation.stderr
            stdout, stderr = recorder.communicate(timeout=20)
            assert recorder.returncode == 0, stderr
            saved = chrome.parent / "redirects/redirects.jsonl"
            records = [json.loads(line) for line in saved.read_text().splitlines()]
            assert [
                (r["type"], r["from_url"], r["to_url"], r["status"]) for r in records
            ] == [
                ("initial", None, start, None),
                (kind, start, jump, None),
                ("http", jump, destination, 302),
            ]
            result = json.loads(stdout)
            assert result["status"] == "succeeded"
            assert result["redirect_count"] == 2
            assert result["final_url"] == destination

    @pytest.mark.parametrize("path", ["/über?q=ü", "/plain"])
    def test_unredirected_url_is_not_reported_as_redirect(self, httpserver, path):
        """Chrome reports the URL it requested in normalized URI form
        (/%C3%BCber, or with a trailing "/" on a bare origin). Comparing that
        string with the snapshot URL as typed flagged every IRI as a redirect.
        """
        httpserver.expect_request(path.split("?")[0]).respond_with_data(
            "<html><body><script>if (false) window.location = '/unused';</script>no redirect here</body></html>",
            content_type="text/html; charset=utf-8",
        )
        # A bare origin with no path is the other URL Chrome rewrites.
        test_url = (
            httpserver.url_for(path)
            if path != "/plain"
            else f"http://{httpserver.host}:{httpserver.port}"
        )
        if path == "/plain":
            httpserver.clear()
            httpserver.expect_request("/").respond_with_data(
                "<html><body><script>if (false) window.location = '/unused';</script>no redirect here</body></html>",
                content_type="text/html; charset=utf-8",
            )
        snapshot_id = "test-redirects-unredirected"

        with chrome_session(
            self.temp_dir,
            crawl_id="test-redirects-crawl",
            snapshot_id=snapshot_id,
            test_url=test_url,
            navigate=False,
            timeout=30,
        ) as (_chrome_process, _chrome_pid, snapshot_chrome_dir, env):
            result = start_process_and_wait_for_ready(
                [
                    str(REDIRECTS_HOOK),
                    f"--url={test_url}",
                    f"--snapshot-id={snapshot_id}",
                ],
                cwd=snapshot_chrome_dir,
                env=env,
            )
            nav_result = subprocess.run(
                [
                    str(CHROME_NAVIGATE_HOOK),
                    f"--url={test_url}",
                    f"--snapshot-id={snapshot_id}",
                ],
                cwd=str(snapshot_chrome_dir),
                capture_output=True,
                text=True,
                timeout=120,
                env=env,
            )
            assert nav_result.returncode == 0, nav_result.stdout + nav_result.stderr

            stdout, stderr = result.communicate(timeout=20)
            assert result.returncode == 0, stderr
            records = [
                json.loads(line) for line in stdout.splitlines() if line.startswith("{")
            ]
            archive_result = next(r for r in records if r["type"] == "ArchiveResult")
            assert archive_result["status"] == "succeeded", archive_result
            assert archive_result["original_url"] == test_url, archive_result
            assert archive_result["redirect_count"] == 0, archive_result
            assert archive_result["is_redirect"] is False, archive_result


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
