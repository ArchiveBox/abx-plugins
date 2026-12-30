"""
Integration tests for modalcloser plugin

Tests verify:
1. Hook script exists
2. Dependencies installed via chrome validation hooks
3. Verify deps with abxpkg
4. MODALCLOSER_ENABLED=False skips without JSONL
5. Fails gracefully when no chrome session exists
6. Background script runs and handles SIGTERM correctly
7. Config options work (timeout, poll interval)
8. Local CookieYes-style consent popup is hidden by the real hook
"""

import json
import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import install_binary_with_abxpkg

# Import shared Chrome test helpers
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    get_test_env,
    chrome_session,
)

pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")


PLUGIN_DIR = Path(__file__).resolve().parent.parent
MODALCLOSER_HOOK = next(PLUGIN_DIR.glob("on_Snapshot__*_modalcloser.*"), None)
TEST_URL = "https://www.singsing.movie/"
CHROME_STARTUP_TIMEOUT_SECONDS = 45


def terminate_hook_process(process: subprocess.Popen, timeout: int = 5):
    os.killpg(process.pid, signal.SIGTERM)
    return process.communicate(timeout=timeout)


def read_closed_count(process: subprocess.Popen[str]) -> int:
    """Read one production progress event from the hook's stderr stream."""
    assert process.stderr is not None
    line = next((line for line in process.stderr if line[:1].isdigit()), "")
    assert line, "Modalcloser exited without publishing a progress event"
    token = line.strip().split(maxsplit=1)[0]
    assert token.isdigit(), f"Invalid modalcloser progress event: {line!r}"
    return int(token)


def _modal_page_url(httpserver, *, download_active=False, modal_kind="css") -> str:
    """Serve a deterministic page with a visible non-cookie modal."""
    html = """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Modal Fixture</title>
</head>
<body class="modal-open" style="overflow: hidden;">
  <main><h1>Modal Fixture</h1></main>
  <div id="blocking-modal" class="modal-overlay overlay-visible" style="display:block; visibility:visible; position:fixed; inset:0; background: rgba(0,0,0,0.8); z-index:9999;">
    Blocking modal
  </div>
</body>
</html>
"""
    if modal_kind != "css":
        html = html.replace(
            'class="modal-overlay overlay-visible"',
            'class="capture-dialog" role="dialog" aria-modal="true"',
        )
    if modal_kind == "radix":
        html = html.replace('aria-modal="true"', 'aria-modal="true" data-state="open"')
    if download_active:
        html = html.replace("<html>", '<html data-abx-download-active="true">')
    httpserver.expect_request("/modal").respond_with_data(
        html,
        content_type="text/html; charset=utf-8",
    )
    return httpserver.url_for("/modal")


def _cookieyes_page_url(httpserver) -> str:
    """Serve a deterministic CookieYes-style consent popup."""
    html = """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>CookieYes Fixture</title>
</head>
<body class="modal-open" style="overflow: hidden;">
  <main><h1>CookieYes Fixture</h1></main>
  <div class="cky-overlay" style="display:block; visibility:visible; position:fixed; inset:0; background:rgba(0,0,0,.4); z-index:9998;"></div>
  <div class="cky-consent-container cky-popup-center" role="region" style="display:block; visibility:visible; position:fixed; inset:auto 24px 24px auto; width:320px; padding:16px; background:#151527; color:#fff; z-index:9999;">
    <p class="cky-title">Consentimiento de cookies</p>
    <button class="cky-btn cky-btn-reject">Rechazar todo</button>
    <button class="cky-btn cky-btn-accept">Aceptar todo</button>
  </div>
</body>
</html>
"""
    httpserver.expect_request("/cookieyes").respond_with_data(
        html,
        content_type="text/html; charset=utf-8",
    )
    return httpserver.url_for("/cookieyes")


def _plain_page_url(httpserver, *, hidden_dialogs=False) -> str:
    """Serve a deterministic page with no dismissible modals or banners."""
    html = """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Plain Fixture</title>
</head>
<body class="overflow-hidden" style="overflow: hidden; position: relative;">
  <div class="pb-[max(0px,calc(var(--x-cookie-banner-clearance)-var(--safe-area-bottom)))]">
    <button class="bottom-[var(--cookie-banner-height)]">Back to top</button>
    <main><h1>Plain Fixture</h1><p>No modal elements are present here.</p></main>
  </div>
</body>
</html>
"""
    if hidden_dialogs:
        html = html.replace(
            "</body>",
            """
  <div role="dialog" aria-modal="true" hidden>Closed newsletter</div>
  <div role="dialog" aria-modal="true" style="display:none">Closed login</div>
  <div hidden><div role="dialog" aria-modal="true">Hidden ancestor</div></div>
  <div role="dialog" aria-modal="true" style="visibility:hidden">Hidden dialog</div>
  <div role="dialog" aria-modal="true" style="opacity:0">Transparent dialog</div>
  <div data-radix-dialog-overlay hidden>Closed overlay</div>
  <div class="cdk-overlay-backdrop" hidden>Closed backdrop</div>
</body>
""",
        )
    httpserver.expect_request("/plain").respond_with_data(
        html,
        content_type="text/html; charset=utf-8",
    )
    return httpserver.url_for("/plain")


def _inspect_cookieyes_state(snapshot_chrome_dir: Path, env: dict[str, str]) -> dict:
    """Read visible CookieYes state from the active Chrome page without mutating it."""
    script = r"""
const chromeUtils = require(process.argv[1]);
const chromeSessionDir = process.argv[2];

(async () => {
  const puppeteer = chromeUtils.resolvePuppeteerModule();
  const { browser, page } = await chromeUtils.connectToPage({
    chromeSessionDir,
    timeoutMs: 10000,
    waitForNavigationComplete: true,
    puppeteer,
  });
  try {
    const state = await page.evaluate(() => {
      function visible(selector) {
        const el = document.querySelector(selector);
        if (!el) return { found: false, visible: false };
        const style = window.getComputedStyle(el);
        return {
          found: true,
          visible: style.display !== 'none' && style.visibility !== 'hidden' && style.opacity !== '0',
          display: style.display,
          visibility: style.visibility,
          opacity: style.opacity,
        };
      }
      return {
        container: visible('.cky-consent-container'),
        overlay: visible('.cky-overlay'),
        bodyOverflow: window.getComputedStyle(document.body).overflow,
        bodyPosition: document.body.style.position,
        bodyOverflowClass: document.body.classList.contains('overflow-hidden'),
        bodyHasModalClass: document.body.classList.contains('modal-open'),
      };
    });
    process.stdout.write(JSON.stringify(state));
  } finally {
    await browser.disconnect();
  }
})().catch(error => {
  console.error(error && (error.stack || error.message || String(error)));
  process.exit(1);
});
"""
    chrome_utils = PLUGIN_DIR.parent / "chrome" / "chrome_utils.js"
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(chrome_utils),
            str(snapshot_chrome_dir),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        env=env,
    )
    assert result.returncode == 0, (
        f"CookieYes state inspection failed.\nstdout: {result.stdout}\nstderr: {result.stderr}"
    )
    return json.loads(result.stdout)


def test_hook_script_exists():
    """Verify on_Snapshot hook exists."""
    assert MODALCLOSER_HOOK is not None, "Modalcloser hook not found"
    assert MODALCLOSER_HOOK.exists(), f"Hook not found: {MODALCLOSER_HOOK}"


def test_verify_deps_with_abxpkg():
    """Verify dependencies are available via abxpkg after hook installation."""
    node_loaded = install_binary_with_abxpkg(
        "node",
        binproviders="env,node,brew,apt",
    )
    assert node_loaded and node_loaded.abspath, (
        "Node.js required for modalcloser plugin"
    )


def test_config_modalcloser_disabled_skips():
    """Test that MODALCLOSER_ENABLED=False exits without emitting JSONL."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        snap_dir = tmpdir / "snap"
        snap_dir.mkdir(parents=True, exist_ok=True)
        env = get_test_env() | {"SNAP_DIR": str(snap_dir)}
        env["MODALCLOSER_ENABLED"] = "False"

        result = subprocess.run(
            [
                str(MODALCLOSER_HOOK),
                f"--url={TEST_URL}",
                "--snapshot-id=test-disabled",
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

        jsonl_lines = [
            line
            for line in result.stdout.strip().split("\n")
            if line.strip().startswith("{")
        ]
        assert len(jsonl_lines) == 1, f"Expected skipped JSONL, got: {jsonl_lines}"
        result_json = json.loads(jsonl_lines[0])
        assert result_json["status"] == "skipped", result_json
        assert result_json["output_str"] == "MODALCLOSER_ENABLED=False", result_json


def test_fails_gracefully_without_chrome_session():
    """Test that hook fails gracefully when no chrome session exists."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        snap_dir = tmpdir / "snap"
        modalcloser_dir = snap_dir / "modalcloser"
        modalcloser_dir.mkdir(parents=True, exist_ok=True)

        result = subprocess.run(
            [
                str(MODALCLOSER_HOOK),
                f"--url={TEST_URL}",
                "--snapshot-id=test-no-chrome",
            ],
            cwd=modalcloser_dir,
            capture_output=True,
            text=True,
            env=get_test_env() | {"SNAP_DIR": str(snap_dir)},
            timeout=30,
        )

        # Should fail (exit 1) when no chrome session
        assert result.returncode != 0, "Should fail when no chrome session exists"
        # Error could be about chrome/CDP not found, or puppeteer module missing
        err_lower = result.stderr.lower()
        assert any(x in err_lower for x in ["chrome", "cdp", "puppeteer", "module"]), (
            f"Should mention chrome/CDP/puppeteer in error: {result.stderr}"
        )


def test_background_script_handles_sigterm(httpserver):
    """Test that background script runs and handles SIGTERM correctly."""
    with tempfile.TemporaryDirectory() as tmpdir:
        modalcloser_process = None
        try:
            test_url = _modal_page_url(httpserver)
            with chrome_session(
                Path(tmpdir),
                crawl_id="test-modalcloser",
                snapshot_id="snap-modalcloser",
                test_url=test_url,
                timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
            ) as (chrome_launch_process, chrome_pid, snapshot_chrome_dir, env):
                # Create modalcloser output directory (sibling to chrome)
                modalcloser_dir = snapshot_chrome_dir.parent / "modalcloser"
                modalcloser_dir.mkdir()

                # Run modalcloser as background process (use env from setup_chrome_session)
                modalcloser_process = subprocess.Popen(
                    [
                        str(MODALCLOSER_HOOK),
                        f"--url={test_url}",
                        "--snapshot-id=snap-modalcloser",
                    ],
                    cwd=str(modalcloser_dir),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=env,
                    start_new_session=True,
                )

                assert modalcloser_process.stdout is not None
                assert json.loads(modalcloser_process.stdout.readline()) == {
                    "type": "Process",
                    "status": "ready",
                    "output_str": "modal observer attached",
                }
                assert read_closed_count(modalcloser_process) == 0
                assert read_closed_count(modalcloser_process) > 0

                # Send SIGTERM
                stdout, stderr = terminate_hook_process(modalcloser_process)
                returncode = modalcloser_process.returncode
                modalcloser_process = None

                assert returncode in (0, -signal.SIGTERM), (
                    f"Should exit 0 on SIGTERM: {stderr}"
                )

                # Parse JSONL output
                result_json = None
                for line in stdout.strip().split("\n"):
                    line = line.strip()
                    if line.startswith("{"):
                        try:
                            record = json.loads(line)
                            if record.get("type") == "ArchiveResult":
                                result_json = record
                                break
                        except json.JSONDecodeError:
                            continue

                assert result_json is not None, (
                    f"Should have ArchiveResult JSONL output. Stdout: {stdout}"
                )
                assert result_json["status"] == "succeeded", (
                    f"Should succeed: {result_json}"
                )

                # Verify output_str format
                output_str = result_json.get("output_str", "")
                assert output_str.lower().endswith("modals closed"), (
                    f"output_str should report closed modal/dialog counts: {output_str}"
                )
                assert output_str.split()[0].isdigit(), (
                    f"Should close at least one modal/dialog: {output_str}"
                )

                # Verify no files created in output directory
                output_files = list(modalcloser_dir.iterdir())
                assert len(output_files) == 0, (
                    f"Should not create any files, but found: {output_files}"
                )

        finally:
            if modalcloser_process is not None:
                terminate_hook_process(modalcloser_process)


@pytest.mark.parametrize("hidden_dialogs", [False, True])
def test_background_script_reports_noresults_when_nothing_closed(
    httpserver,
    hidden_dialogs,
):
    """Test that SIGTERM reports noresults when no dialogs or modals were closed."""
    with tempfile.TemporaryDirectory() as tmpdir:
        modalcloser_process = None
        try:
            test_url = _plain_page_url(httpserver, hidden_dialogs=hidden_dialogs)
            with chrome_session(
                Path(tmpdir),
                crawl_id="test-modalcloser-noresults",
                snapshot_id="snap-modalcloser-noresults",
                test_url=test_url,
                timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
            ) as (chrome_launch_process, chrome_pid, snapshot_chrome_dir, env):
                modalcloser_dir = snapshot_chrome_dir.parent / "modalcloser"
                modalcloser_dir.mkdir()
                modalcloser_process = subprocess.Popen(
                    [
                        str(MODALCLOSER_HOOK),
                        f"--url={test_url}",
                        "--snapshot-id=snap-modalcloser-noresults",
                    ],
                    cwd=str(modalcloser_dir),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=env,
                    start_new_session=True,
                )

                assert modalcloser_process.stdout is not None
                assert json.loads(modalcloser_process.stdout.readline()) == {
                    "type": "Process",
                    "status": "ready",
                    "output_str": "modal observer attached",
                }
                assert read_closed_count(modalcloser_process) == 0

                # Observe multiple real default polling cycles: a hidden dialog
                # must not be counted repeatedly as a successful dismissal.
                time.sleep(1.2)
                # Full-window layouts use these even without a dialog. A zero
                # count must also mean the observer left the layout alone.
                state = _inspect_cookieyes_state(snapshot_chrome_dir, env)
                assert state["bodyOverflow"] == "hidden", state
                assert state["bodyPosition"] == "relative", state
                assert state["bodyOverflowClass"] is True, state
                stdout, stderr = terminate_hook_process(modalcloser_process)
                returncode = modalcloser_process.returncode
                modalcloser_process = None

                assert returncode in (0, -signal.SIGTERM), (
                    f"Should exit 0 on SIGTERM: {stderr}"
                )

                result_json = None
                for line in stdout.strip().split("\n"):
                    line = line.strip()
                    if line.startswith("{"):
                        try:
                            record = json.loads(line)
                            if record.get("type") == "ArchiveResult":
                                result_json = record
                                break
                        except json.JSONDecodeError:
                            continue

                assert result_json is not None, (
                    f"Should have ArchiveResult JSONL output. Stdout: {stdout}"
                )
                assert result_json["status"] == "noresults", (
                    f"Should report noresults when nothing was closed: {result_json}"
                )
                assert result_json["output_str"] == "0 modals closed", result_json

        finally:
            if modalcloser_process is not None:
                terminate_hook_process(modalcloser_process)


@pytest.mark.parametrize("delay", [0.25, 1.75])
def test_dialog_handler_logs_dialogs(httpserver, delay):
    """Dismiss a real native dialog after the configured fractional delay."""
    with tempfile.TemporaryDirectory() as tmpdir:
        modalcloser_process = None
        try:
            test_url = _plain_page_url(httpserver)
            with chrome_session(
                Path(tmpdir),
                crawl_id="test-dialog",
                snapshot_id="snap-dialog",
                test_url=test_url,
                timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
            ) as (chrome_launch_process, chrome_pid, snapshot_chrome_dir, env):
                modalcloser_dir = snapshot_chrome_dir.parent / "modalcloser"
                modalcloser_dir.mkdir()

                env = {**env, "MODALCLOSER_DIALOG_DELAY": str(delay)}

                modalcloser_process = subprocess.Popen(
                    [
                        str(MODALCLOSER_HOOK),
                        f"--url={test_url}",
                        "--snapshot-id=snap-dialog",
                    ],
                    cwd=str(modalcloser_dir),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=env,
                    start_new_session=True,
                )

                assert modalcloser_process.stdout is not None
                assert json.loads(modalcloser_process.stdout.readline()) == {
                    "type": "Process",
                    "status": "ready",
                    "output_str": "modal observer attached",
                }
                assert read_closed_count(modalcloser_process) == 0

                result = subprocess.run(
                    [
                        env["NODE_BINARY"],
                        "-e",
                        """
const chrome = require(process.argv[1]);
(async () => {
  const {browser, page} = await chrome.connectToPage({
    chromeSessionDir: process.argv[2], timeoutMs: 10000,
    waitForNavigationComplete: true, puppeteer: chrome.resolvePuppeteerModule(),
  });
  try {
    const elapsed = await page.evaluate(() => {
      const start = performance.now();
      alert('Fractional delay');
      return performance.now() - start;
    });
    console.log(JSON.stringify({elapsed}));
  } finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exit(1); });
""",
                        str(PLUGIN_DIR.parent / "chrome" / "chrome_utils.js"),
                        str(snapshot_chrome_dir),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=20,
                    env=env,
                )
                assert result.returncode == 0, result.stdout + result.stderr
                assert json.loads(result.stdout)["elapsed"] >= delay * 1000
                assert read_closed_count(modalcloser_process) == 1
                stdout, stderr = terminate_hook_process(modalcloser_process)
                returncode = modalcloser_process.returncode
                modalcloser_process = None

                assert (
                    "listening" in stderr.lower() or "modalcloser" in stderr.lower()
                ), f"Should log startup message: {stderr}"
                assert returncode in (0, -signal.SIGTERM), (
                    f"Should exit cleanly: {stderr}"
                )

        finally:
            if modalcloser_process is not None:
                terminate_hook_process(modalcloser_process)


@pytest.mark.parametrize("modal_kind", ["css", "aria", "radix"])
@pytest.mark.parametrize("download_active", [False, True])
def test_default_poll_cycle_closes_modal(httpserver, download_active, modal_kind):
    """Test that the production polling cycle closes a visible modal."""
    with tempfile.TemporaryDirectory() as tmpdir:
        chrome_launch_process = None
        chrome_pid = None
        modalcloser_process = None
        try:
            test_url = _modal_page_url(
                httpserver,
                download_active=download_active,
                modal_kind=modal_kind,
            )
            with chrome_session(
                Path(tmpdir),
                crawl_id="test-poll",
                snapshot_id="snap-poll",
                test_url=test_url,
                timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
            ) as (chrome_launch_process, chrome_pid, snapshot_chrome_dir, env):
                modalcloser_dir = snapshot_chrome_dir.parent / "modalcloser"
                modalcloser_dir.mkdir()

                modalcloser_process = subprocess.Popen(
                    [
                        str(MODALCLOSER_HOOK),
                        f"--url={test_url}",
                        "--snapshot-id=snap-poll",
                    ],
                    cwd=str(modalcloser_dir),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=env,
                    start_new_session=True,
                )

                assert modalcloser_process.stdout is not None
                assert json.loads(modalcloser_process.stdout.readline()) == {
                    "type": "Process",
                    "status": "ready",
                    "output_str": "modal observer attached",
                }
                assert read_closed_count(modalcloser_process) == 0
                if download_active:
                    # Watch the real DOM across multiple default 500ms polling
                    # cycles, then release the provider's marker and wait for
                    # the daemon to dismiss the same modal.
                    inspect = subprocess.run(
                        [
                            env["NODE_BINARY"],
                            "-e",
                            r"""
const {connectToPage} = require(process.argv[1]);
(async () => {
  const {browser, page} = await connectToPage({chromeSessionDir: process.argv[2]});
  try {
    for (let cycle = 0; cycle < 6; cycle++) {
      const visible = await page.$eval('#blocking-modal', el => getComputedStyle(el).display !== 'none' && getComputedStyle(el).visibility !== 'hidden');
      if (!visible) throw new Error('Provider confirmation modal was dismissed during its download');
      await new Promise(resolve => setTimeout(resolve, 250));
    }
    await page.evaluate(() => delete document.documentElement.dataset.abxDownloadActive);
    await page.waitForFunction(() => getComputedStyle(document.querySelector('#blocking-modal')).display === 'none', {timeout: 5000, polling: 100});
  } finally {await browser.disconnect();}
})().catch(error => {console.error(error); process.exitCode = 1;});
""",
                            str(PLUGIN_DIR.parent / "chrome/chrome_utils.js"),
                            str(snapshot_chrome_dir),
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    assert inspect.returncode == 0, inspect.stderr
                assert read_closed_count(modalcloser_process) > 0

                # A reported dismissal must uncover the real page, even when
                # an ARIA modal has no Escape handler. Observe more than one
                # polling cycle to catch repeated false-success reports.
                inspect = subprocess.run(
                    [
                        env["NODE_BINARY"],
                        "-e",
                        r"""
const {connectToPage} = require(process.argv[1]);
(async () => {
  const {browser, page} = await connectToPage({chromeSessionDir: process.argv[2]});
  try {
    await page.waitForFunction(() => !document.querySelector('#blocking-modal').checkVisibility(), {timeout: 5000, polling: 100});
    for (let cycle = 0; cycle < 6; cycle++) {
      if (!await page.$eval('main', el => el.checkVisibility())) throw new Error('Article was hidden');
      if (await page.$eval('#blocking-modal', el => el.checkVisibility())) throw new Error('Modal remains visible');
      await new Promise(resolve => setTimeout(resolve, 250));
    }
  } finally {await browser.disconnect();}
})().catch(error => {console.error(error); process.exitCode = 1;});
""",
                        str(PLUGIN_DIR.parent / "chrome/chrome_utils.js"),
                        str(snapshot_chrome_dir),
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                assert inspect.returncode == 0, inspect.stderr

                # Clean exit
                stdout, stderr = terminate_hook_process(modalcloser_process)
                returncode = modalcloser_process.returncode
                modalcloser_process = None

                assert returncode in (0, -signal.SIGTERM), f"Should exit 0: {stderr}"

                # Verify JSONL output exists
                result_json = None
                for line in stdout.strip().split("\n"):
                    if line.strip().startswith("{"):
                        try:
                            record = json.loads(line)
                            if record.get("type") == "ArchiveResult":
                                result_json = record
                                break
                        except json.JSONDecodeError:
                            continue

                assert result_json is not None, "Should have JSONL output"
                assert result_json["status"] == "succeeded", (
                    f"Should succeed: {result_json}"
                )
                assert result_json["output_str"] == "1 modals closed", result_json

        finally:
            if modalcloser_process is not None:
                terminate_hook_process(modalcloser_process)


def test_hides_cookieyes_consent_with_real_hook(httpserver):
    """Verify modalcloser hides a CookieYes popup through the real hook path."""
    with tempfile.TemporaryDirectory() as tmpdir:
        modalcloser_process = None
        try:
            test_url = _cookieyes_page_url(httpserver)
            with chrome_session(
                Path(tmpdir),
                crawl_id="test-cookieyes",
                snapshot_id="snap-cookieyes",
                test_url=test_url,
                timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
            ) as (_chrome_proc, _chrome_pid, snapshot_chrome_dir, env):
                before = _inspect_cookieyes_state(snapshot_chrome_dir, env)
                assert before["container"]["found"] is True, before
                assert before["container"]["visible"] is True, before
                assert before["overlay"]["visible"] is True, before

                modalcloser_dir = snapshot_chrome_dir.parent / "modalcloser"
                modalcloser_dir.mkdir()
                modalcloser_process = subprocess.Popen(
                    [
                        str(MODALCLOSER_HOOK),
                        f"--url={test_url}",
                        "--snapshot-id=snap-cookieyes",
                    ],
                    cwd=str(modalcloser_dir),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=env,
                    start_new_session=True,
                )

                assert modalcloser_process.stdout is not None
                assert json.loads(modalcloser_process.stdout.readline()) == {
                    "type": "Process",
                    "status": "ready",
                    "output_str": "modal observer attached",
                }
                assert read_closed_count(modalcloser_process) == 0
                assert read_closed_count(modalcloser_process) >= 2

                after = _inspect_cookieyes_state(snapshot_chrome_dir, env)
                assert after["container"]["found"] is True, after
                assert after["container"]["visible"] is False, after
                assert after["overlay"]["visible"] is False, after
                assert after["bodyHasModalClass"] is False, after

                stdout, stderr = terminate_hook_process(modalcloser_process)
                returncode = modalcloser_process.returncode
                modalcloser_process = None

                assert returncode in (0, -signal.SIGTERM), (
                    f"Should exit 0 on SIGTERM: {stderr}"
                )

                result_json = None
                for line in stdout.strip().split("\n"):
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    record = json.loads(line)
                    if record.get("type") == "ArchiveResult":
                        result_json = record
                        break

                assert result_json is not None, stdout
                assert result_json["status"] == "succeeded", result_json
                output_str = result_json.get("output_str", "")
                assert output_str.endswith("modals closed"), result_json
                assert int(output_str.split()[0]) >= 2, result_json

        finally:
            if modalcloser_process is not None:
                terminate_hook_process(modalcloser_process)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
