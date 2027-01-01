# ci-runner: hosted
# The local download must finish in ten seconds, including Chrome's file
# writes. Concurrent captures on shared storage can exhaust that budget.
"""
Tests for the staticfile plugin.

Tests the real staticfile hook using deterministic local fixtures.
"""

import posixpath
import json
import subprocess
import shutil
import tempfile
import time
from contextlib import chdir
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from pathlib import Path
from urllib.parse import urlparse

import pytest

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    get_plugin_dir,
    parse_jsonl_output,
    start_process_and_wait_for_ready,
)
from abx_plugins.plugins.base.utils import is_non_html_document
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    CHROME_NAVIGATE_HOOK,
    chrome_session,
)
from abx_plugins.plugins.parse_txt_urls.tests.test_saved_documents import run_parser

pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")


# Get the path to the staticfile hook
PLUGIN_DIR = get_plugin_dir(__file__)
STATICFILE_HOOK = get_hook_script(PLUGIN_DIR, "on_Snapshot__*_staticfile.*")
RESPONSES_HOOK = get_hook_script(
    PLUGIN_DIR.parent / "responses",
    "on_Snapshot__*_responses.*",
)
CHROME_STARTUP_TIMEOUT_SECONDS = 45
JSON_FIXTURE_BYTES = b'{"fixture":"staticfile","ok":true}\n'


@pytest.fixture
def staticfile_test_urls(httpserver):
    """Serve deterministic non-static and static responses."""
    httpserver.expect_request("/html").respond_with_data(
        """
        <!doctype html>
        <html>
          <head><title>Staticfile Fixture</title></head>
          <body><h1>Staticfile HTML Fixture</h1></body>
        </html>
        """.strip(),
        content_type="text/html; charset=utf-8",
    )
    httpserver.expect_request("/test.json").respond_with_data(
        JSON_FIXTURE_BYTES,
        content_type="application/json",
    )
    httpserver.expect_request("/document/").respond_with_data(
        JSON_FIXTURE_BYTES,
        content_type="application/json",
    )
    httpserver.expect_request("/extensionless").respond_with_data(
        JSON_FIXTURE_BYTES,
        content_type="application/json",
    )
    httpserver.expect_request("/redirect-json").respond_with_data(
        "",
        status=302,
        headers={"Location": "/test.json"},
    )
    httpserver.expect_request("/redirect-html").respond_with_data(
        "",
        status=302,
        headers={"Location": "/html"},
    )
    return {
        "html_url": httpserver.url_for("/html"),
        "json_url": httpserver.url_for("/test.json"),
        "directory_url": httpserver.url_for("/document/"),
        "extensionless_url": httpserver.url_for("/extensionless"),
        "redirect_json_url": httpserver.url_for("/redirect-json"),
        "redirect_html_url": httpserver.url_for("/redirect-html"),
    }


def expected_responses_output(url: str) -> str:
    parsed_url = urlparse(url)
    pathname = parsed_url.path or "/"
    filename = posixpath.basename(pathname) or "index.json"
    dir_path_raw = posixpath.dirname(pathname)
    dir_path = "" if dir_path_raw == "." else dir_path_raw.lstrip("/")
    return posixpath.join("responses", parsed_url.hostname or "", dir_path, filename)


def terminate_process(proc: subprocess.Popen[str]) -> tuple[str, str]:
    proc.terminate()
    return proc.communicate(timeout=30)


def run_staticfile_capture(
    staticfile_dir,
    snapshot_chrome_dir,
    env,
    url,
    snapshot_id,
    *,
    start_responses=True,
    hook_timeout=5,
    before_navigation=None,
):
    """Launch staticfile hook, optionally run responses, navigate, and collect final JSONL."""
    responses_dir = snapshot_chrome_dir.parent / "responses"
    responses_proc = None
    responses_stdout = ""
    responses_stderr = ""

    if start_responses:
        responses_dir.mkdir(exist_ok=True)
        responses_proc = start_process_and_wait_for_ready(
            [
                str(RESPONSES_HOOK),
                f"--url={url}",
                f"--snapshot-id={snapshot_id}",
            ],
            cwd=responses_dir,
            env=env,
        )

    hook_proc = start_process_and_wait_for_ready(
        [
            str(STATICFILE_HOOK),
            f"--url={url}",
            f"--snapshot-id={snapshot_id}",
        ],
        cwd=staticfile_dir,
        env=env,
    )

    if before_navigation is not None:
        before_navigation(snapshot_chrome_dir, env)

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

    stdout, stderr = hook_proc.communicate(timeout=hook_timeout)
    if responses_proc is not None:
        responses_stdout, responses_stderr = terminate_process(responses_proc)

    archive_result = parse_jsonl_output(stdout)
    return (
        hook_proc.returncode,
        stdout,
        stderr,
        nav_result,
        archive_result,
        responses_dir,
        responses_stdout,
        responses_stderr,
    )


class TestStaticfilePlugin:
    """Test the staticfile plugin."""

    def test_imported_text_uses_declared_stdin_path(self, tmp_path, httpserver):
        manifest = json.loads((PLUGIN_DIR / "config.json").read_text())
        (stdin,) = (
            node for node in manifest["canonical_outputs"] if node["name"] == "stdin"
        )
        urls = ["https://archivebox.io/", "https://news.ycombinator.com/"]
        text = "\n".join(urls) + "\n"
        # Exercise the file handoff through both executables. The plugin
        # suite can save the import without depending on a particular runner.
        httpserver.expect_request("/stdin.txt").respond_with_data(
            text,
            content_type="application/octet-stream",
            headers={"Content-Disposition": "attachment; filename=stdin.txt"},
        )
        url = httpserver.url_for("/stdin.txt")
        snapshot_id = "test-staticfile-stdin"
        with chrome_session(
            tmp_path,
            crawl_id="test-staticfile-stdin-crawl",
            snapshot_id=snapshot_id,
            test_url=url,
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_, _, chrome_dir, env):
            root = chrome_dir.parent
            output = root / manifest["name"]
            output.mkdir(exist_ok=True)
            code, stdout, stderr, navigation, result, *_ = run_staticfile_capture(
                output,
                chrome_dir,
                env,
                url,
                snapshot_id,
                start_responses=False,
            )
        assert navigation.returncode == 1 and "ERR_ABORTED" in navigation.stderr
        assert code == 0, stderr
        assert result and result["status"] == "succeeded", stdout
        source = output / stdin["contentUrl"]
        assert root / result["output_str"] == source
        assert source.read_text() == text
        _, records = run_parser(root, source.as_uri())
        assert [row["url"] for row in records] == urls
        saved = root / "parse_txt_urls" / "urls.jsonl"
        assert [
            json.loads(line)["url"] for line in saved.read_text().splitlines()
        ] == urls

    def test_staticfile_hook_exists(self):
        """Staticfile hook script should exist."""
        assert STATICFILE_HOOK is not None, (
            "Staticfile hook not found in plugin directory"
        )
        assert STATICFILE_HOOK.exists(), f"Hook not found: {STATICFILE_HOOK}"


class TestStaticfileWithChrome:
    """Integration tests for staticfile plugin with Chrome."""

    def setup_method(self, _method=None):
        """Set up test environment."""
        self.temp_dir = Path(tempfile.mkdtemp())

    def teardown_method(self, _method=None):
        """Clean up."""
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @pytest.mark.parametrize("responses_enabled", [True, False])
    def test_browser_download_without_attachment_header(self, responses_enabled):
        # Chrome downloads non-renderable documents even without attachment headers.
        # Use the real author's pinned Office document, served by a normal HTTP server.
        source = subprocess.run(
            [
                "curl",
                "--fail",
                "--silent",
                "--show-error",
                "--location",
                "--max-time",
                "20",
                "https://raw.githubusercontent.com/Horsmann/sharepoint-to-text/"
                "6f2e77ca4b5fcf4e42550b9d1bb3cd51a4078dec/sharepoint2text/tests/resources/"
                "modern_ms/word_structure.docx",
            ],
            capture_output=True,
            timeout=25,
        )
        assert source.returncode == 0, source.stderr
        expected_bytes = source.stdout
        assert expected_bytes.startswith(b"PK")
        web = self.temp_dir / "www"
        web.mkdir()
        (web / "word_structure.docx").write_bytes(expected_bytes)
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            partial(SimpleHTTPRequestHandler, directory=str(web)),
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        test_url = f"http://127.0.0.1:{server.server_port}/word_structure.docx"
        try:
            with chrome_session(
                self.temp_dir,
                test_url=test_url,
                navigate=False,
                timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
            ) as (_, _, chrome_dir, env):
                env["RESPONSES_ENABLED"] = "true" if responses_enabled else "false"
                staticfile_dir = chrome_dir.parent / "staticfile"
                staticfile_dir.mkdir()
                started = time.monotonic()
                result = run_staticfile_capture(
                    staticfile_dir,
                    chrome_dir,
                    env,
                    test_url,
                    "browser-download",
                    start_responses=responses_enabled,
                    hook_timeout=45,
                )
                elapsed = time.monotonic() - started
                hook_code, stdout, stderr, nav, archive_result, *_ = result
                assert hook_code == 0, stderr
                assert archive_result is not None, stdout
                assert archive_result["status"] == "succeeded", archive_result
                saved = chrome_dir.parent / archive_result["output_str"]
                assert saved.read_bytes() == expected_bytes
                assert nav.returncode == 1
                assert "ERR_ABORTED" in nav.stderr
                # A completed local download must not consume the 30-second
                # response-artifact wait: downloaded documents have no such body.
                assert elapsed < 10, elapsed
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_attachment_png_is_saved_from_browser_download(self):
        """A main-frame attachment is preserved despite another tab's download."""
        test_url = "https://docs.monadical.com/uploads/038c6f29-0106-4064-88e2-51affe90bb83.png"
        source = subprocess.run(
            [
                "curl",
                "--fail",
                "--silent",
                "--show-error",
                "--location",
                "--max-time",
                "20",
                test_url,
            ],
            capture_output=True,
            timeout=25,
        )
        assert source.returncode == 0, source.stderr
        expected_bytes = source.stdout
        assert expected_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        other_url = "https://docs.monadical.com/uploads/3fafb489-d24f-44a1-956d-66e1449a0676.png"
        other_name = "3fafb489-d24f-44a1-956d-66e1449a0676.png"
        snapshot_id = "test-staticfile-attachment-png"

        def download_in_other_tab(chrome_dir, chrome_env):
            script = """
const fs = require('fs');
const path = require('path');
const chrome = require(process.argv[1]);
(async () => {
  const {browser} = await chrome.connectToPage({chromeSessionDir: process.argv[2], timeoutMs: 30000});
  const page = await browser.newPage();
  const session = await page.createCDPSession();
  await session.send('Page.enable');
  const completed = chrome.waitForBrowserDownload(session, process.argv[4], 10000, undefined, 'Page');
  try { await page.goto(process.argv[3], {timeout: 15000}); } catch (error) {
    if (!error.message.includes('ERR_ABORTED')) throw error;
  }
  const download = await completed;
  const output = path.join(chrome.resolveChromeLaunchOptions().CHROME_DOWNLOADS_DIR, download.guid);
  const deadline = Date.now() + 10000;
  while (Date.now() < deadline && (!fs.existsSync(output) || fs.statSync(output).size === 0)) {
    await new Promise(resolve => setTimeout(resolve, 50));
  }
  if (!fs.existsSync(output) || fs.statSync(output).size === 0) throw new Error('Other-tab download missing');
  process.stdout.write(String(fs.statSync(output).size));
  await browser.disconnect();
})().catch(error => { console.error(error.stack); process.exit(1); });
"""
            other_download = subprocess.run(
                [
                    "node",
                    "-e",
                    script,
                    str(PLUGIN_DIR.parent / "chrome" / "chrome_utils.js"),
                    str(chrome_dir),
                    other_url,
                    other_name,
                ],
                cwd=chrome_dir,
                env=chrome_env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert other_download.returncode == 0, other_download.stderr
            assert int(other_download.stdout) > 0

        with chrome_session(
            self.temp_dir,
            crawl_id="test-staticfile-attachment-png-crawl",
            snapshot_id=snapshot_id,
            test_url=test_url,
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_, _, snapshot_chrome_dir, env):
            staticfile_dir = snapshot_chrome_dir.parent / "staticfile"
            staticfile_dir.mkdir(exist_ok=True)
            (
                hook_code,
                stdout,
                stderr,
                nav_result,
                archive_result,
                responses_dir,
                responses_stdout,
                responses_stderr,
            ) = run_staticfile_capture(
                staticfile_dir,
                snapshot_chrome_dir,
                env,
                test_url,
                snapshot_id,
                hook_timeout=45,
                before_navigation=download_in_other_tab,
            )

        assert nav_result.returncode == 1
        assert "ERR_ABORTED" in nav_result.stderr
        navigation_path = snapshot_chrome_dir / "navigation.json"
        navigation_state = json.loads(navigation_path.read_text())
        assert navigation_state["status"] == 200
        assert navigation_state["content_type"] == "image/png"
        assert is_non_html_document(str(navigation_path))
        js_command = [
            "node",
            "-e",
            "process.stdout.write(String(require(process.argv[1]).isNonHtmlDocument(process.argv[2])))",
            str(PLUGIN_DIR.parent / "base" / "utils.js"),
        ]
        js_guard = subprocess.run(
            [*js_command, str(navigation_path)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert js_guard.returncode == 0, js_guard.stderr
        assert js_guard.stdout == "true"
        assert hook_code == 0, stderr
        assert archive_result is not None, stdout
        assert archive_result["status"] == "succeeded"
        saved_path = snapshot_chrome_dir.parent / archive_result["output_str"]
        assert saved_path.read_bytes() == expected_bytes
        responses_result = parse_jsonl_output(responses_stdout)
        assert responses_result is not None, responses_stdout
        assert responses_result["status"] == "noresults", responses_stderr
        assert (responses_dir / "index.jsonl").read_text() == ""

        # Older snapshots prefix the producer directory with its hook order.
        # Both guards must find the same saved response without a caller path.
        snapshot_chrome_dir.rename(snapshot_chrome_dir.with_name("30_chrome"))
        with chdir(staticfile_dir):
            assert is_non_html_document()
            detected = subprocess.check_output(js_command, text=True, timeout=10)
            assert detected == "true"

    def test_staticfile_skips_html_pages(self, staticfile_test_urls):
        """Staticfile hook should skip HTML pages (not static files)."""
        test_url = staticfile_test_urls["html_url"]
        snapshot_id = "test-staticfile-html"

        with chrome_session(
            self.temp_dir,
            crawl_id="test-staticfile-crawl-html",
            snapshot_id=snapshot_id,
            test_url=test_url,
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_chrome_process, _chrome_pid, snapshot_chrome_dir, env):
            staticfile_dir = snapshot_chrome_dir.parent / "staticfile"
            staticfile_dir.mkdir(exist_ok=True)

            (
                hook_code,
                stdout,
                stderr,
                nav_result,
                archive_result,
                _responses_dir,
                _responses_stdout,
                responses_stderr,
            ) = run_staticfile_capture(
                staticfile_dir,
                snapshot_chrome_dir,
                env,
                test_url,
                snapshot_id,
            )

        assert nav_result.returncode in (0, 1), (
            f"Unexpected navigation return code: {nav_result.returncode}\n"
            f"stderr={nav_result.stderr}\nstdout={nav_result.stdout}"
        )
        if nav_result.returncode == 1:
            assert "ERR_ABORTED" in nav_result.stderr, (
                "Direct static-file navigations may abort in Chromium while still "
                "emitting the response; expected ERR_ABORTED when returncode=1"
            )
        assert hook_code == 0, f"Staticfile hook failed: {stderr}"
        assert "Traceback" not in stderr
        assert "Traceback" not in responses_stderr
        assert archive_result is not None, f"Missing ArchiveResult in stdout:\n{stdout}"
        assert archive_result.get("status") == "noresults", archive_result
        assert archive_result.get("output_str") == "Page is HTML (not staticfile)", (
            archive_result
        )
        assert archive_result.get("content_type", "").startswith("text/html"), (
            archive_result
        )
        assert not any(path.is_file() for path in staticfile_dir.iterdir()), (
            "Should not save files under staticfile/ for HTML pages"
        )

    @pytest.mark.parametrize("main_response", ["http-403", "none"])
    def test_staticfile_sigterm_without_2xx_main_response_is_noresults(
        self,
        httpserver,
        main_response,
    ):
        """Snapshot-end SIGTERM without a 2xx main document is not a failure.

        WHY: on the demo host a bot wall answered the main document with
        HTTP 403 HTML (and another page never responded before its navigation
        timed out). Staticfile ignored the non-2xx response, waited for the
        snapshot to end, and reported "failed: No main response captured"
        although there was never a static file to save.
        """
        httpserver.expect_request("/blocked").respond_with_data(
            "<!doctype html><html><body><h1>Access denied</h1></body></html>",
            status=403,
            content_type="text/html; charset=utf-8",
        )
        test_url = httpserver.url_for("/blocked")
        snapshot_id = f"test-staticfile-{main_response}"

        with chrome_session(
            self.temp_dir,
            crawl_id="test-staticfile-crawl-sigterm",
            snapshot_id=snapshot_id,
            test_url=test_url,
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_chrome_process, _chrome_pid, snapshot_chrome_dir, env):
            staticfile_dir = snapshot_chrome_dir.parent / "staticfile"
            staticfile_dir.mkdir(exist_ok=True)
            hook_proc = start_process_and_wait_for_ready(
                [
                    str(STATICFILE_HOOK),
                    f"--url={test_url}",
                    f"--snapshot-id={snapshot_id}",
                ],
                cwd=staticfile_dir,
                env=env,
            )
            if main_response == "http-403":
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
                assert "HTTP 403" in nav_result.stdout, nav_result
                # A 403 can be a bot challenge that later navigates to the
                # real resource, so the daemon must still be listening.
                assert hook_proc.poll() is None, hook_proc.communicate()
            stdout, stderr = terminate_process(hook_proc)

        assert hook_proc.returncode == 0, (stdout, stderr)
        assert "Received SIGTERM" in stderr, stderr
        archive_result = parse_jsonl_output(stdout)
        assert archive_result is not None, stdout
        assert archive_result["status"] == "noresults", archive_result
        if main_response == "http-403":
            assert archive_result["output_str"] == (
                "Main response was HTTP 403 text/html (not staticfile)"
            ), archive_result
            assert archive_result["content_type"] == "text/html", archive_result
        else:
            assert archive_result["output_str"] == "No main response captured", (
                archive_result
            )
        assert not any(path.is_file() for path in staticfile_dir.iterdir()), list(
            staticfile_dir.iterdir(),
        )

    @pytest.mark.parametrize(
        "url_key",
        ["json_url", "extensionless_url", "directory_url"],
    )
    def test_staticfile_downloads_static_file_pages(
        self,
        staticfile_test_urls,
        url_key,
    ):
        """Staticfile hook should download deterministic static-file fixtures."""
        test_url = staticfile_test_urls[url_key]
        snapshot_id = "test-staticfile-json"

        with chrome_session(
            self.temp_dir,
            crawl_id="test-staticfile-crawl-json",
            snapshot_id=snapshot_id,
            test_url=test_url,
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_chrome_process, _chrome_pid, snapshot_chrome_dir, env):
            staticfile_dir = snapshot_chrome_dir.parent / "staticfile"
            staticfile_dir.mkdir(exist_ok=True)

            (
                hook_code,
                stdout,
                stderr,
                nav_result,
                archive_result,
                responses_dir,
                _responses_stdout,
                responses_stderr,
            ) = run_staticfile_capture(
                staticfile_dir,
                snapshot_chrome_dir,
                env,
                test_url,
                snapshot_id,
            )

        assert nav_result.returncode == 0, f"Navigation failed: {nav_result.stderr}"
        assert hook_code == 0, f"Staticfile hook failed: {stderr}"
        assert "Traceback" not in stderr
        assert "Traceback" not in responses_stderr
        assert archive_result is not None, f"Missing ArchiveResult in stdout:\n{stdout}"
        assert archive_result.get("status") == "succeeded", archive_result
        assert archive_result.get("content_type") == "application/json", archive_result
        expected_output = expected_responses_output(test_url)
        assert (
            archive_result.get("output_str")
            == (snapshot_chrome_dir.parent / expected_output)
            .resolve()
            .relative_to(snapshot_chrome_dir.parent)
            .as_posix()
        ), archive_result
        assert (snapshot_chrome_dir.parent / expected_output).exists(), (
            f"Expected responses artifact at {expected_output}"
        )
        assert list(staticfile_dir.iterdir()) == [staticfile_dir / "result.json"], (
            "Staticfile should not duplicate files when responses saved the main response"
        )
        assert (
            json.loads((staticfile_dir / "result.json").read_text()) == archive_result
        )
        assert archive_result["output_str"].startswith("responses/all/")
        assert archive_result["output_str"].endswith(".json")
        responses_output = snapshot_chrome_dir.parent / expected_output
        output_bytes = responses_output.read_bytes()
        assert output_bytes == JSON_FIXTURE_BYTES, "Responses JSON bytes mismatch"

    def test_staticfile_handles_redirected_main_document(self, staticfile_test_urls):
        """Staticfile hook should classify the final main-document response after redirects."""
        test_url = staticfile_test_urls["redirect_json_url"]
        snapshot_id = "test-staticfile-redirect-json"

        with chrome_session(
            self.temp_dir,
            crawl_id="test-staticfile-crawl-redirect-json",
            snapshot_id=snapshot_id,
            test_url=test_url,
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_chrome_process, _chrome_pid, snapshot_chrome_dir, env):
            staticfile_dir = snapshot_chrome_dir.parent / "staticfile"
            staticfile_dir.mkdir(exist_ok=True)

            (
                hook_code,
                stdout,
                stderr,
                nav_result,
                archive_result,
                _responses_dir,
                _responses_stdout,
                responses_stderr,
            ) = run_staticfile_capture(
                staticfile_dir,
                snapshot_chrome_dir,
                env,
                test_url,
                snapshot_id,
            )

        assert nav_result.returncode == 0, f"Navigation failed: {nav_result.stderr}"
        assert hook_code == 0, f"Staticfile hook failed: {stderr}"
        assert "Traceback" not in responses_stderr
        assert archive_result is not None, f"Missing ArchiveResult in stdout:\n{stdout}"
        assert archive_result.get("status") == "succeeded", archive_result
        assert archive_result.get("content_type") == "application/json", archive_result
        expected_output = expected_responses_output(staticfile_test_urls["json_url"])
        assert (
            archive_result.get("output_str")
            == (snapshot_chrome_dir.parent / expected_output)
            .resolve()
            .relative_to(snapshot_chrome_dir.parent)
            .as_posix()
        ), archive_result
        assert (snapshot_chrome_dir.parent / expected_output).exists(), (
            f"Expected responses artifact at {expected_output}"
        )
        assert list(staticfile_dir.iterdir()) == [staticfile_dir / "result.json"], (
            "Staticfile should not duplicate redirected main-response files"
        )
        assert (
            json.loads((staticfile_dir / "result.json").read_text()) == archive_result
        )

    def test_staticfile_handles_redirected_html_pages_as_noresults(
        self,
        staticfile_test_urls,
    ):
        """Staticfile hook should emit noresults for redirected HTML main documents."""
        test_url = staticfile_test_urls["redirect_html_url"]
        snapshot_id = "test-staticfile-redirect-html"

        with chrome_session(
            self.temp_dir,
            crawl_id="test-staticfile-crawl-redirect-html",
            snapshot_id=snapshot_id,
            test_url=test_url,
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_chrome_process, _chrome_pid, snapshot_chrome_dir, env):
            staticfile_dir = snapshot_chrome_dir.parent / "staticfile"
            staticfile_dir.mkdir(exist_ok=True)

            (
                hook_code,
                stdout,
                stderr,
                nav_result,
                archive_result,
                _responses_dir,
                _responses_stdout,
                responses_stderr,
            ) = run_staticfile_capture(
                staticfile_dir,
                snapshot_chrome_dir,
                env,
                test_url,
                snapshot_id,
            )

        assert nav_result.returncode == 0, f"Navigation failed: {nav_result.stderr}"
        assert hook_code == 0, f"Staticfile hook failed: {stderr}"
        assert "Traceback" not in responses_stderr
        assert archive_result is not None, f"Missing ArchiveResult in stdout:\n{stdout}"
        assert archive_result.get("status") == "noresults", archive_result
        assert archive_result.get("output_str") == "Page is HTML (not staticfile)", (
            archive_result
        )
        assert archive_result.get("content_type", "").startswith("text/html"), (
            archive_result
        )

    def test_staticfile_falls_back_to_own_file_when_responses_disabled(
        self,
        staticfile_test_urls,
    ):
        """Staticfile should save its own file when responses is disabled."""
        test_url = staticfile_test_urls["json_url"]
        snapshot_id = "test-staticfile-json-no-responses"

        with chrome_session(
            self.temp_dir,
            crawl_id="test-staticfile-crawl-json-no-responses",
            snapshot_id=snapshot_id,
            test_url=test_url,
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_chrome_process, _chrome_pid, snapshot_chrome_dir, env):
            staticfile_dir = snapshot_chrome_dir.parent / "staticfile"
            staticfile_dir.mkdir(exist_ok=True)
            env["RESPONSES_ENABLED"] = "false"

            (
                hook_code,
                stdout,
                stderr,
                nav_result,
                archive_result,
                _responses_dir,
                _responses_stdout,
                _responses_stderr,
            ) = run_staticfile_capture(
                staticfile_dir,
                snapshot_chrome_dir,
                env,
                test_url,
                snapshot_id,
                start_responses=False,
            )

        assert nav_result.returncode == 0, f"Navigation failed: {nav_result.stderr}"
        assert hook_code == 0, f"Staticfile hook failed: {stderr}"
        assert archive_result is not None, f"Missing ArchiveResult in stdout:\n{stdout}"
        assert archive_result.get("status") == "succeeded", archive_result
        assert archive_result.get("content_type") == "application/json", archive_result
        assert archive_result.get("output_str") == "staticfile/test.json", (
            archive_result
        )
        output_file = staticfile_dir / "test.json"
        assert output_file.exists(), (
            f"Expected downloaded fallback file at {output_file}"
        )
        assert output_file.read_bytes() == JSON_FIXTURE_BYTES


def test_feed_and_icon_checks_reuse_chrome_responses(tmp_path, httpserver):
    """A second client can stall even when Chrome already got both bodies."""
    url = httpserver.url_for("/news")
    httpserver.expect_request("/news").respond_with_data(
        '<html><head><link rel="icon" href="/icon.svg"></head>'
        '<body><img src="/icon.svg"></body></html>',
        content_type="text/html",
    )
    icon = b'<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"><circle r="8"/></svg>'
    httpserver.expect_request("/icon.svg").respond_with_data(
        icon,
        content_type="image/svg+xml",
    )
    snapshot_id = "test-captured-document"
    with chrome_session(
        tmp_path,
        snapshot_id=snapshot_id,
        test_url=url,
        navigate=False,
    ) as (_, _, chrome_dir, env):
        snap_dir = chrome_dir.parent
        staticfile_dir = snap_dir / "staticfile"
        staticfile_dir.mkdir(exist_ok=True)
        code, stdout, stderr, nav, *_ = run_staticfile_capture(
            staticfile_dir,
            chrome_dir,
            env,
            url,
            snapshot_id,
        )
        assert nav.returncode == 0, nav.stderr
        assert code == 0, (stdout, stderr)

    requests = [request.path for request, _ in httpserver.log]
    assert {"/news", "/icon.svg"} <= set(requests)
    for plugin, status, output in (
        ("podcast_archiver", "noresults", "Not a podcast feed"),
        ("favicon", "succeeded", "favicon/favicon.ico"),
    ):
        hook = get_hook_script(PLUGIN_DIR.parent / plugin, f"on_Snapshot__*_{plugin}.*")
        assert hook is not None
        process = subprocess.run(
            [str(hook), f"--url={url}"],
            cwd=snap_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert process.returncode == 0, process.stderr
        result = parse_jsonl_output(process.stdout)
        assert result and result["status"] == status, process.stdout
        assert result["output_str"] == output
    assert (snap_dir / "favicon/favicon.ico").read_bytes() == icon
    assert [request.path for request, _ in httpserver.log] == requests


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
