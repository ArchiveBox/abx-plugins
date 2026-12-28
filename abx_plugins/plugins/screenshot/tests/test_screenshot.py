"""
Integration tests for screenshot plugin

Tests verify:
1. Hook script exists
2. Dependencies installed via chrome validation hooks
3. Verify deps with abxpkg
4. Screenshot extraction works on https://example.com
5. JSONL output is correct
6. Filesystem output is valid PNG image
7. Config options work
"""

import json
import signal
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest
import psutil
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Response

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    get_plugin_dir,
    install_binary_with_abxpkg,
    parse_jsonl_output,
)
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    CHROME_PLUGIN_DIR,
    chrome_session,
    close_target_and_wait_destroyed,
    get_test_env,
    launch_snapshot_tab,
)

pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")

PLUGIN_DIR = get_plugin_dir(__file__)
_SCREENSHOT_HOOK = get_hook_script(PLUGIN_DIR, "on_Snapshot__*_screenshot.*")
if _SCREENSHOT_HOOK is None:
    raise FileNotFoundError(f"Hook not found in {PLUGIN_DIR}")
SCREENSHOT_HOOK = _SCREENSHOT_HOOK

# Get Chrome hooks for setting up sessions
_CHROME_LAUNCH_HOOK = get_hook_script(
    CHROME_PLUGIN_DIR,
    "on_CrawlSetup__*_chrome_launch.*",
)
if _CHROME_LAUNCH_HOOK is None:
    raise FileNotFoundError(f"Chrome launch hook not found in {CHROME_PLUGIN_DIR}")
CHROME_LAUNCH_HOOK = _CHROME_LAUNCH_HOOK
_CHROME_TAB_HOOK = get_hook_script(CHROME_PLUGIN_DIR, "on_Snapshot__*_chrome_tab.*")
if _CHROME_TAB_HOOK is None:
    raise FileNotFoundError(f"Chrome tab hook not found in {CHROME_PLUGIN_DIR}")
CHROME_TAB_HOOK = _CHROME_TAB_HOOK
_CHROME_NAVIGATE_HOOK = get_hook_script(
    CHROME_PLUGIN_DIR,
    "on_Snapshot__*_chrome_navigate.*",
)
if _CHROME_NAVIGATE_HOOK is None:
    raise FileNotFoundError(f"Chrome navigate hook not found in {CHROME_PLUGIN_DIR}")
CHROME_NAVIGATE_HOOK = _CHROME_NAVIGATE_HOOK
CHROME_STARTUP_TIMEOUT_SECONDS = 45


@pytest.fixture(scope="module", autouse=True)
def _ensure_chrome_prereqs(ensure_chromium_and_puppeteer_installed):
    return ensure_chromium_and_puppeteer_installed


def test_hook_script_exists():
    """Verify on_Snapshot hook exists."""
    assert SCREENSHOT_HOOK.exists(), f"Hook not found: {SCREENSHOT_HOOK}"


def test_verify_deps_with_abxpkg():
    """Verify dependencies are available via abxpkg after hook installation."""
    node_loaded = install_binary_with_abxpkg(
        "node",
        binproviders="env,node,brew,apt",
    )
    assert node_loaded and node_loaded.abspath, "Node.js required for screenshot plugin"


def test_screenshot_with_chrome_session(chrome_test_url):
    """Test multiple screenshot scenarios with one Chrome session to save time."""
    with tempfile.TemporaryDirectory() as tmpdir:
        test_url = chrome_test_url
        snapshot_id = "test-screenshot-snap"

        try:
            with chrome_session(
                Path(tmpdir),
                crawl_id="test-screenshot-crawl",
                snapshot_id=snapshot_id,
                test_url=test_url,
                navigate=True,
                timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
            ) as (chrome_process, chrome_pid, snapshot_chrome_dir, env):
                # Scenario 1: Basic screenshot extraction
                screenshot_dir = snapshot_chrome_dir.parent / "screenshot"
                screenshot_dir.mkdir()
                env = env | {"SCREENSHOT_RESOLUTION": "800,600"}

                try:
                    result = subprocess.run(
                        [
                            str(SCREENSHOT_HOOK),
                            f"--url={test_url}",
                            f"--snapshot-id={snapshot_id}",
                        ],
                        cwd=str(screenshot_dir),
                        capture_output=True,
                        text=True,
                        timeout=120,
                        env=env,
                    )
                except subprocess.TimeoutExpired:
                    raise AssertionError("Screenshot capture timed out")

                if (
                    result.returncode != 0
                    and "Screenshot capture timed out" in result.stderr
                ):
                    raise AssertionError(
                        f"Screenshot capture timed out: {result.stderr}",
                    )

                assert result.returncode == 0, (
                    f"Screenshot extraction failed:\nStderr: {result.stderr}"
                )

                # Parse JSONL output
                result_json = parse_jsonl_output(result.stdout)

                assert result_json and result_json["status"] == "succeeded"
                assert result_json["output_str"] == "screenshot/screenshot.png"
                metadata = result_json["output_json"]
                assert metadata["@context"] == "https://schema.org"
                assert [
                    (node["@type"], node["name"], node["position"], node["contentUrl"])
                    for node in metadata["@graph"]
                ] == [
                    ("ImageObject", "thumbnail", 0, "screenshot.png"),
                    ("ImageObject", "primary_preview", 0, "screenshot.png"),
                    ("ImageObject", "initial_preview", 2, "screenshot.png"),
                ]
                screenshot_file = screenshot_dir / "screenshot.png"
                assert (
                    screenshot_file.exists() and screenshot_file.stat().st_size > 1000
                )
                assert screenshot_file.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
                assert struct.unpack(">II", screenshot_file.read_bytes()[16:24]) == (
                    800,
                    600,
                )
                screenshot_metadata = json.loads(
                    (screenshot_dir / "screenshot.json").read_text(),
                )
                assert screenshot_metadata == {
                    "requestedUrl": test_url,
                    "finalUrl": test_url,
                    "status": 200,
                    "width": 800,
                    "height": 600,
                }

                # Scenario 2: the real snapshot target exited before extraction.
                screenshot_dir3 = snapshot_chrome_dir.parent / "screenshot3"
                screenshot_dir3.mkdir()
                target_id = (snapshot_chrome_dir / "target_id.txt").read_text().strip()
                cdp_url = (snapshot_chrome_dir / "cdp_url.txt").read_text().strip()
                close_target_and_wait_destroyed(
                    cdp_url,
                    target_id,
                    env,
                )

                result = subprocess.run(
                    [
                        str(SCREENSHOT_HOOK),
                        f"--url={test_url}",
                        f"--snapshot-id={snapshot_id}",
                    ],
                    cwd=str(screenshot_dir3),
                    capture_output=True,
                    text=True,
                    timeout=20,
                    env=env,
                )

                assert result.returncode != 0
                result_json = parse_jsonl_output(result.stdout)
                assert result_json is not None
                assert result_json["status"] == "failed"
                assert result_json["output_str"] == "No target_id.txt found"
                assert "Error: No target_id.txt found\n" in result.stderr
                assert "    at connectToPage (" in result.stderr
                assert "    at async takeScreenshot (" in result.stderr

        except RuntimeError:
            raise


def test_screenshot_pages(tmp_path, screenshot_httpserver):
    # The last scroll clamps at 1317px. Only its final 117 rows are new.
    screenshot_httpserver.expect_request("/tall").respond_with_data(
        '<!doctype html><body style="margin:0;height:1917px;background:linear-gradient(red,blue)">',
        content_type="text/html",
    )
    url = screenshot_httpserver.url_for("/tall")
    with chrome_session(
        tmp_path,
        crawl_id="screenshot-pages",
        snapshot_id="tall",
        test_url=url,
        navigate=True,
        timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
    ) as (_, _, chrome_dir, env):
        output = chrome_dir.parent / "screenshot"
        output.mkdir()
        # Re-capture into the same directory to check that a shorter result
        # cannot display old pages left over from the longer one.
        for limit, heights in [
            (None, [600, 600, 600]),
            (5, [600, 600, 600, 117]),
            (1, []),
        ]:
            settings = env | {
                "SCREENSHOT_RESOLUTION": "800,600",
                "NODE_DEBUG": "puppeteer:protocol:SEND*",
            }
            if limit is not None:
                settings["SCREENSHOT_MAX_PAGES"] = str(limit)
            result = subprocess.run(
                [str(SCREENSHOT_HOOK), f"--url={url}", "--snapshot-id=tall"],
                cwd=output,
                env=settings,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
            record = parse_jsonl_output(result.stdout)
            assert record is not None, result.stdout
            assert record["status"] == "succeeded"
            assert record["output_str"] == "screenshot/screenshot.png"
            # A clip silently enables capture beyond the viewport in Puppeteer.
            # Verify what Chrome actually received for every scrolled page.
            captures = [
                line
                for line in result.stderr.splitlines()
                if '"method":"Page.captureScreenshot"' in line
            ]
            assert len(captures) == max(1, len(heights)), result.stderr
            assert all('"captureBeyondViewport":false' in line for line in captures), (
                captures
            )
            expected = {"screenshot.png": (800, 600)}
            expected.update(
                {f"screenshot-{i}.png": (800, h) for i, h in enumerate(heights, 1)},
            )
            assert {
                file.name: struct.unpack(">II", file.read_bytes()[16:24])
                for file in output.glob("*.png")
            } == expected
            metadata = json.loads((output / "screenshot.json").read_text())
            assert metadata["height"] == (sum(heights) or 600)
            assert metadata.get("parts", []) == [
                {
                    "path": f"screenshot-{i + 1}.png",
                    "x": 0,
                    "y": i * 600,
                    "width": 800,
                    "height": h,
                }
                for i, h in enumerate(heights)
            ]
            if heights:
                # The shared tab must return to the top between captures.
                first = (output / "screenshot-1.png").read_bytes()
                assert (output / "screenshot.png").read_bytes() == first
                assert (output / "screenshot-2.png").read_bytes() != first


def test_waits_for_text_in_delayed_child_frame(chrome_test_urls):
    test_url = chrome_test_urls["delayed_frame_url"]
    with tempfile.TemporaryDirectory() as tmpdir:
        with chrome_session(
            Path(tmpdir),
            crawl_id="test-screenshot-delayed-frame-crawl",
            snapshot_id="test-screenshot-delayed-frame-snap",
            test_url=test_url,
            navigate=True,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_chrome_process, _chrome_pid, snapshot_chrome_dir, env):
            screenshot_dir = snapshot_chrome_dir.parent / "screenshot"
            screenshot_dir.mkdir()
            started_at = time.monotonic()
            result = subprocess.run(
                [
                    str(SCREENSHOT_HOOK),
                    f"--url={test_url}",
                    "--snapshot-id=test-screenshot-delayed-frame-snap",
                ],
                cwd=str(screenshot_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=env
                | {
                    "SCREENSHOT_WAIT_FOR_TEXT": "Nested replay content is ready",
                    "SCREENSHOT_WAIT_FOR_FRAME_URL": "/delayed-content",
                    "SCREENSHOT_TIMEOUT": "10",
                },
            )

            assert result.returncode == 0, result.stderr
            assert time.monotonic() - started_at >= 0.6
            assert (screenshot_dir / "screenshot.png").is_file()


@pytest.fixture
def screenshot_httpserver():
    # Cross-origin frames use separate connections. A single-threaded server
    # can block them behind Chrome's idle preconnected socket.
    server = HTTPServer(host="127.0.0.1", threaded=True)
    server.start()
    try:
        yield server
    finally:
        server.stop()


@pytest.mark.parametrize("status", [204, 205])
@pytest.mark.parametrize("cross_origin", [False, True])
@pytest.mark.parametrize("nested", [False, True])
def test_screenshot_accepts_completed_no_content_frame(
    tmp_path,
    screenshot_httpserver,
    status,
    cross_origin,
    nested,
):
    httpserver = screenshot_httpserver
    empty_url = httpserver.url_for("/empty")
    if cross_origin:
        empty_url = (
            empty_url.replace("localhost", "127.0.0.1")
            if "localhost" in empty_url
            else empty_url.replace("127.0.0.1", "localhost")
        )
        assert empty_url != httpserver.url_for("/empty")
    iframe_url = empty_url
    if nested:
        iframe_url = httpserver.url_for("/child").replace("127.0.0.1", "localhost")
        httpserver.expect_request("/child").respond_with_data(
            f'<iframe src="{empty_url}" width="200" height="100"></iframe>',
            content_type="text/html",
        )
    httpserver.expect_request("/").respond_with_data(
        '<!doctype html><body style="background:rgb(20,180,70)"><h1>Empty frame response</h1>'
        f'<iframe src="{iframe_url}" width="300" height="200"></iframe>',
        content_type="text/html",
    )
    httpserver.expect_request("/empty").respond_with_data("", status=status)
    with chrome_session(
        tmp_path,
        test_url=httpserver.url_for("/"),
        timeout=30,
        # Retain native startup errors if fixture cancellation beats Chrome's
        # debug-port deadline. Only this fresh, public local test persona opts in.
        env_overrides={"CHROME_LOG_SUBPROCESS_OUTPUT": "true"},
    ) as (
        _,
        _,
        chrome,
        env,
    ):
        result = subprocess.run(
            [str(SCREENSHOT_HOOK), f"--url={httpserver.url_for('/')}"],
            cwd=chrome.parent,
            env=env | {"SCREENSHOT_TIMEOUT": "5"},
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "succeeded"
        png = chrome.parent / "screenshot" / "screenshot.png"
        pixel_script = r"""
const fs = require("fs");
const utils = require(process.argv[1]);
(async () => {
  const {browser} = await utils.connectToPage({chromeSessionDir: process.argv[2]});
  try {
    const page = await browser.newPage();
    await page.setContent(`<img src="data:image/png;base64,${fs.readFileSync(process.argv[3]).toString("base64")}">`);
    const pixel = await page.evaluate(async () => {
      const image = document.querySelector("img");
      await image.decode();
      const canvas = document.createElement("canvas");
      canvas.width = image.naturalWidth;
      canvas.height = image.naturalHeight;
      const context = canvas.getContext("2d");
      context.drawImage(image, 0, 0);
      return [...context.getImageData(5, 5, 1, 1).data];
    });
    console.log(JSON.stringify(pixel));
    await page.close();
  } finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exit(1); });
"""
        pixels = subprocess.run(
            [
                env["NODE_BINARY"],
                "-e",
                pixel_script,
                str(CHROME_PLUGIN_DIR / "chrome_utils.js"),
                str(chrome),
                str(png),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert pixels.returncode == 0, pixels.stderr
        assert json.loads(pixels.stdout) == [20, 180, 70, 255]


@pytest.mark.parametrize("finish_navigation", [False, True])
def test_screenshot_rechecks_loading_after_blank_frame_navigation(
    tmp_path,
    screenshot_httpserver,
    finish_navigation,
):
    """A stopped blank frame must become pending again when its src changes."""
    server = screenshot_httpserver
    pending_url = server.url_for("/pending").replace("127.0.0.1", "localhost")
    requested = threading.Event()
    release = threading.Event()

    def pending(_request):
        requested.set()
        release.wait(timeout=30)
        return Response("", status=204)

    server.expect_request("/pending").respond_with_handler(pending)
    server.expect_request("/empty").respond_with_data("", status=204)
    server.expect_request("/").respond_with_data(
        '<iframe src="/empty" width="300" height="200"></iframe>',
        content_type="text/html",
    )
    with chrome_session(tmp_path, test_url=server.url_for("/"), timeout=30) as (
        _,
        _,
        chrome,
        env,
    ):
        # chrome_navigate returns at DOMContentLoaded; the tab monitor publishes
        # frame loading events independently. Establish the stopped child that
        # this regression navigates again instead of racing that initial load.
        baseline_deadline = time.monotonic() + 5
        while True:
            before = json.loads((chrome / "frame_loads.json").read_text())
            child_ids = set(before["frames"]) - {before["targetId"]}
            if len(child_ids) == 1 and all(
                state == "stopped" for state in before["frames"].values()
            ):
                break
            assert time.monotonic() < baseline_deadline, before
            time.sleep(0.02)
        child_id = child_ids.pop()
        script = """
const utils = require(process.argv[1]);
(async () => {
  const {browser, page} = await utils.connectToPage({chromeSessionDir: process.argv[2]});
  try { await page.$eval('iframe', (el, url) => { el.src = url; }, process.argv[3]); }
  finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exit(1); });
"""
        timer = None
        try:
            changed = subprocess.run(
                [
                    env["NODE_BINARY"],
                    "-e",
                    script,
                    str(CHROME_PLUGIN_DIR / "chrome_utils.js"),
                    str(chrome),
                    pending_url,
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert changed.returncode == 0, changed.stderr
            loading_deadline = time.monotonic() + 5
            assert requested.wait(timeout=5)
            while True:
                current = json.loads((chrome / "frame_loads.json").read_text())
                if current["frames"].get(child_id) == "loading":
                    break
                assert time.monotonic() < loading_deadline, current
                time.sleep(0.02)
            # Keep the exact observed states in the existing CI log artifact.
            # HTTP arrival and the Chrome monitor run in separate processes;
            # a failure needs both states, not just an empty set of frame IDs.
            (chrome / "frame-loading-observation.log").write_text(
                json.dumps(
                    {"before": before, "after_request": current},
                    indent=2,
                ),
            )
            pending_ids = {
                key for key, value in current["frames"].items() if value == "loading"
            }
            assert pending_ids == {child_id}, {
                "before": before,
                "after_request": current,
            }
            assert all(before["frames"][key] == "stopped" for key in pending_ids)
            if finish_navigation:
                timer = threading.Timer(2, release.set)
                timer.start()
            result = subprocess.run(
                [str(SCREENSHOT_HOOK), f"--url={server.url_for('/')}"],
                cwd=chrome.parent,
                env=env | {"SCREENSHOT_TIMEOUT": "5"},
                capture_output=True,
                text=True,
                timeout=20,
            )
            record = parse_jsonl_output(result.stdout)
            assert record, result.stdout + result.stderr
            if finish_navigation:
                assert result.returncode == 0, result.stderr
                assert record["status"] == "succeeded"
                assert (chrome.parent / "screenshot/screenshot.png").stat().st_size > 0
            else:
                assert result.returncode == 1, result.stdout
                assert record["status"] == "failed"
                assert (
                    "Timed out waiting for visible screenshot images" in result.stderr
                )
                assert not (chrome.parent / "screenshot/screenshot.png").exists()
        finally:
            release.set()
            if timer:
                timer.cancel()
                timer.join()


@pytest.mark.parametrize("cross_origin", [False, True])
def test_screenshot_waits_for_lazy_image_in_visible_child_frame(
    screenshot_httpserver,
    cross_origin,
):
    """The real screenshot must include a visible lazy image inside a card frame."""
    image_path = Path(__file__).parents[4] / "docs/assets/plugins/singlefile.png"
    image_bytes = image_path.read_bytes()
    httpserver_ipv4 = screenshot_httpserver
    origin = httpserver_ipv4.url_for("/").rstrip("/")
    child_url = f"{origin}/screenshot-lazy-child"
    if cross_origin:
        child_url = child_url.replace("127.0.0.1", "localhost")
        assert child_url != f"{origin}/screenshot-lazy-child"
    image_requested = threading.Event()
    release_image_response = threading.Event()

    def delayed_image_response(_request):
        image_requested.set()
        if not release_image_response.wait(timeout=20):
            return Response("Image fixture timed out", status=504)
        return Response(image_bytes, content_type="image/png")

    httpserver_ipv4.expect_request("/screenshot-lazy-image.png").respond_with_handler(
        delayed_image_response,
    )
    httpserver_ipv4.expect_request("/screenshot-lazy-frame").respond_with_data(
        f"""<!doctype html>
<html><body style="margin:0">
  <iframe title="saved page preview" src="{child_url}"
    style="position:absolute;left:40px;top:40px;width:128px;height:128px;border:0"></iframe>
</body></html>""",
        content_type="text/html; charset=utf-8",
    )
    httpserver_ipv4.expect_request("/screenshot-lazy-child").respond_with_data(
        """<!doctype html>
<html><body style="margin:0">
  <img src="/screenshot-lazy-image.png" loading="lazy">
</body></html>""",
        content_type="text/html; charset=utf-8",
    )
    test_url = f"{origin}/screenshot-lazy-frame"

    with tempfile.TemporaryDirectory() as tmpdir:
        snapshot_id = "test-screenshot-lazy-child"
        with chrome_session(
            Path(tmpdir),
            crawl_id="test-screenshot-lazy-child-crawl",
            snapshot_id=snapshot_id,
            test_url=test_url,
            navigate=True,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_chrome_process, _chrome_pid, snapshot_chrome_dir, env):
            screenshot_dir = snapshot_chrome_dir.parent / "screenshot"
            screenshot_dir.mkdir()
            process = subprocess.Popen(
                [
                    str(SCREENSHOT_HOOK),
                    f"--url={test_url}",
                    f"--snapshot-id={snapshot_id}",
                ],
                cwd=str(screenshot_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env | {"SCREENSHOT_RESOLUTION": "800,600"},
            )
            try:
                assert image_requested.wait(timeout=10), (
                    "Chrome did not request the image"
                )
                # Keep the actual image response in flight long enough for the old hook
                # to take its screenshot, while the fixed hook waits for image decoding.
                try:
                    stdout, stderr = process.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    release_image_response.set()
                    stdout, stderr = process.communicate(timeout=30)
                result = subprocess.CompletedProcess(
                    process.args,
                    process.returncode,
                    stdout,
                    stderr,
                )
            finally:
                release_image_response.set()
                if process.poll() is None:
                    process.kill()
                    process.communicate()
            assert result.returncode == 0, result.stderr
            screenshot = screenshot_dir / "screenshot.png"
            assert screenshot.is_file()
            pixel_script = r"""
const fs = require("fs");
const utils = require(process.argv[1]);
const cdpUrl = fs.readFileSync(process.argv[2], "utf8").trim();
const screenshot = fs.readFileSync(process.argv[3]).toString("base64");
const source = fs.readFileSync(process.argv[4]).toString("base64");
(async () => {
  const puppeteer = utils.resolvePuppeteerModule();
  const browser = await utils.connectToBrowserEndpoint(puppeteer, cdpUrl);
  try {
    const page = await browser.newPage();
    await page.setContent(`<img id="capture" src="data:image/png;base64,${screenshot}"><img id="source" src="data:image/png;base64,${source}">`);
    const pixels = await page.evaluate(async () => {
      const capture = document.querySelector("#capture");
      const source = document.querySelector("#source");
      await Promise.all([capture.decode(), source.decode()]);
      const sample = (image, x, y) => {
        const canvas = document.createElement("canvas");
        canvas.width = image.naturalWidth;
        canvas.height = image.naturalHeight;
        const context = canvas.getContext("2d");
        context.drawImage(image, 0, 0);
        return [...context.getImageData(x, y, 1, 1).data];
      };
      return { captured: sample(capture, 104, 104), expected: sample(source, 64, 64) };
    });
    process.stdout.write(JSON.stringify(pixels));
  } finally {
    await browser.disconnect();
  }
})().catch((error) => { console.error(error.stack || error); process.exit(1); });
"""
            pixel_result = subprocess.run(
                [
                    env["NODE_BINARY"],
                    "-e",
                    pixel_script,
                    str(CHROME_PLUGIN_DIR / "chrome_utils.js"),
                    str(snapshot_chrome_dir / "cdp_url.txt"),
                    str(screenshot),
                    str(image_path),
                ],
                cwd=str(screenshot_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            assert pixel_result.returncode == 0, pixel_result.stderr
            pixels = json.loads(pixel_result.stdout)
            assert pixels["captured"] == pixels["expected"], pixels


def test_concurrent_snapshot_stuck_loading_does_not_stall_screenshot():
    """A crawl-shared browser must not let one stuck page starve another tab.

    Snapshot B's page holds 8 requests to an asset host that never answer, so
    its navigation never finishes. Snapshot A, a different tab of the same
    crawl browser, then loads a page with a visible image from that host. Its
    screenshot must finish while B is still stuck, not after B's navigation
    timeout closes B's tab.
    """
    image_bytes = (
        Path(__file__).parents[4] / "docs/assets/plugins/singlefile.png"
    ).read_bytes()
    release_hung_requests = threading.Event()
    hung_requests = []
    hung_requests_lock = threading.Lock()

    def hung_response(request):
        with hung_requests_lock:
            hung_requests.append(request.path)
        release_hung_requests.wait(timeout=120)
        return Response("", status=204)

    server = HTTPServer(host="127.0.0.1", threaded=True)
    server.start()
    try:
        # Same server, different host name: pages and assets are separate
        # connection groups, as with a site and its CDN.
        page_origin = server.url_for("/").rstrip("/")
        asset_origin = page_origin.replace("127.0.0.1", "localhost", 1)
        server.expect_request("/hang").respond_with_handler(hung_response)
        server.expect_request("/hang.js").respond_with_handler(hung_response)
        server.expect_request("/pixel.png").respond_with_data(
            image_bytes,
            content_type="image/png",
        )
        server.expect_request("/stuck").respond_with_data(
            f"""<!doctype html>
<html><head><title>stuck</title></head><body>
<script>
  // Credentialed like the page's own images, so they share one socket group.
  for (let i = 0; i < 8; i++) fetch("{asset_origin}/hang?n=" + i, {{mode: "no-cors", credentials: "include"}});
</script>
<script src="{page_origin}/hang.js"></script>
</body></html>""",
            content_type="text/html; charset=utf-8",
        )
        server.expect_request("/normal").respond_with_data(
            f"""<!doctype html>
<html><head><title>normal</title></head><body>
<img src="{asset_origin}/pixel.png" width="128" height="128">
</body></html>""",
            content_type="text/html; charset=utf-8",
        )
        stuck_url = f"{page_origin}/stuck"
        normal_url = f"{page_origin}/normal"

        with tempfile.TemporaryDirectory() as tmpdir:
            with chrome_session(
                Path(tmpdir),
                crawl_id="test-screenshot-concurrent-crawl",
                snapshot_id="stuck-snapshot",
                test_url=stuck_url,
                navigate=False,
                timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
            ) as (_chrome_process, _chrome_pid, stuck_chrome_dir, env):
                stuck_navigation = subprocess.Popen(
                    [
                        str(CHROME_NAVIGATE_HOOK),
                        f"--url={stuck_url}",
                        "--snapshot-id=stuck-snapshot",
                    ],
                    cwd=str(stuck_chrome_dir),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=env | {"CHROME_PAGELOAD_TIMEOUT": "90"},
                )
                normal_tab = None
                try:
                    # Chrome's default allows 6 connections per host, so B
                    # alone can already occupy every socket to the asset host.
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline:
                        with hung_requests_lock:
                            if hung_requests.count("/hang") >= 6:
                                break
                        time.sleep(0.1)
                    with hung_requests_lock:
                        assert hung_requests.count("/hang") >= 6, hung_requests

                    normal_snap_dir = Path(tmpdir) / "snap" / "normal-snapshot"
                    normal_chrome_dir = normal_snap_dir / "chrome"
                    normal_chrome_dir.mkdir(parents=True)
                    normal_env = env | {"SNAP_DIR": str(normal_snap_dir)}
                    normal_tab = launch_snapshot_tab(
                        snapshot_chrome_dir=normal_chrome_dir,
                        tab_env=normal_env,
                        test_url=normal_url,
                        snapshot_id="normal-snapshot",
                        crawl_id="test-screenshot-concurrent-crawl",
                    )
                    navigation = subprocess.run(
                        [
                            str(CHROME_NAVIGATE_HOOK),
                            f"--url={normal_url}",
                            "--snapshot-id=normal-snapshot",
                        ],
                        cwd=str(normal_chrome_dir),
                        capture_output=True,
                        text=True,
                        timeout=60,
                        env=normal_env,
                    )
                    assert navigation.returncode == 0, navigation.stderr

                    screenshot_dir = normal_snap_dir / "screenshot"
                    screenshot_dir.mkdir()
                    result = subprocess.run(
                        [
                            str(SCREENSHOT_HOOK),
                            f"--url={normal_url}",
                            "--snapshot-id=normal-snapshot",
                        ],
                        cwd=str(screenshot_dir),
                        capture_output=True,
                        text=True,
                        timeout=60,
                        env=normal_env
                        | {
                            "SCREENSHOT_RESOLUTION": "800,600",
                            "SCREENSHOT_TIMEOUT": "20",
                        },
                    )
                    # The other snapshot must still be stuck: A finished on
                    # its own, not because B's navigation gave up.
                    assert stuck_navigation.poll() is None, stuck_navigation.stderr
                    assert not (stuck_chrome_dir / "navigation.json").exists()
                    assert result.returncode == 0, result.stderr
                    result_json = parse_jsonl_output(result.stdout)
                    assert result_json and result_json["status"] == "succeeded"
                    screenshot = screenshot_dir / "screenshot.png"
                    assert screenshot.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
                    assert any(
                        request.path == "/pixel.png" for request, _ in server.log
                    )
                finally:
                    release_hung_requests.set()
                    if normal_tab is not None:
                        normal_tab.send_signal(signal.SIGTERM)
                        normal_tab.wait(timeout=10)
                        for attr in ("_stdout_handle", "_stderr_handle"):
                            handle = getattr(normal_tab, attr, None)
                            if handle:
                                handle.close()
                    if stuck_navigation.poll() is None:
                        stuck_navigation.terminate()
                    stuck_navigation.communicate(timeout=30)
    finally:
        release_hung_requests.set()
        server.stop()


def test_skips_when_staticfile_exists(real_staticfile_output, local_staticfile_urls):
    """Test that screenshot skips when staticfile extractor already handled the URL."""
    with tempfile.TemporaryDirectory() as tmpdir:
        test_url = local_staticfile_urls["json"]
        snapshot_dir = real_staticfile_output(Path(tmpdir), test_url, "snap-skip")
        screenshot_dir = snapshot_dir / "screenshot"
        screenshot_dir.mkdir(parents=True)

        env = get_test_env() | {"SNAP_DIR": str(snapshot_dir)}
        result = subprocess.run(
            [
                str(SCREENSHOT_HOOK),
                f"--url={test_url}",
                "--snapshot-id=snap-skip",
            ],
            cwd=str(screenshot_dir),
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )

        assert result.returncode == 0, f"Should exit successfully: {result.stderr}"

        # Should emit skipped status
        result_json = parse_jsonl_output(result.stdout)

        assert result_json, "Should have ArchiveResult JSONL output"
        assert result_json["status"] == "noresults", f"Should noresult: {result_json}"
        assert result_json["output_str"] == "staticfile already handled"
        assert not (screenshot_dir / "screenshot.png").exists()


def test_config_save_screenshot_false_skips(chrome_test_url):
    """Test that SCREENSHOT_ENABLED=False exits with skipped JSONL."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        snap_dir = tmpdir / "snap"
        snap_dir.mkdir(parents=True, exist_ok=True)
        env = get_test_env()
        env["SCREENSHOT_ENABLED"] = "False"
        env["SNAP_DIR"] = str(snap_dir)

        result = subprocess.run(
            [
                str(SCREENSHOT_HOOK),
                f"--url={chrome_test_url}",
                "--snapshot-id=test999",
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

        result_json = parse_jsonl_output(result.stdout)
        assert result_json, "Should emit JSONL when disabled"
        assert result_json["type"] == "ArchiveResult"
        assert result_json["status"] == "skipped"
        assert result_json["output_str"] == "SCREENSHOT_ENABLED=False"
        assert not (snap_dir / "screenshot" / "screenshot.png").exists()


def test_reports_missing_chrome_session(chrome_test_url):
    """Test that script reports an ArchiveResult failure when no Chrome session exists."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        snap_dir = tmpdir / "snap"
        snap_dir.mkdir(parents=True, exist_ok=True)
        env = get_test_env() | {"SNAP_DIR": str(snap_dir)}
        env["SCREENSHOT_TIMEOUT"] = "2"

        result = subprocess.run(
            [
                env["NODE_BINARY"],
                str(SCREENSHOT_HOOK),
                f"--url={chrome_test_url}",
                "--snapshot-id=test123",
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

        assert result.returncode != 0, (
            f"Should fail when no chrome session exists.\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
        result_json = parse_jsonl_output(result.stdout)
        assert result_json is not None, "Should emit failed ArchiveResult"
        assert result_json["status"] == "failed", result_json
        combined = result.stdout + result.stderr
        assert "chrome" in combined.lower(), combined


def test_waits_for_navigation_timeout(chrome_test_url):
    """Test that screenshot waits for navigation.json and times out quickly if missing."""
    with tempfile.TemporaryDirectory() as tmpdir:
        with chrome_session(
            Path(tmpdir),
            snapshot_id="test-timeout",
            test_url=chrome_test_url,
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_process, _pid, snapshot_chrome_dir, env):
            screenshot_dir = snapshot_chrome_dir.parent / "screenshot"
            screenshot_dir.mkdir()
            env["SCREENSHOT_TIMEOUT"] = "2"
            start_time = time.monotonic()
            result = subprocess.run(
                [
                    str(SCREENSHOT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=test-timeout",
                ],
                cwd=str(screenshot_dir),
                capture_output=True,
                text=True,
                timeout=5,
                env=env,
            )
            elapsed = time.monotonic() - start_time

        # Should fail when navigation.json doesn't appear
        assert result.returncode != 0, "Should fail when navigation.json missing"
        assert (
            "not loaded" in result.stderr.lower() or "navigate" in result.stderr.lower()
        ), f"Should mention navigation timeout: {result.stderr}"
        # Should complete within 3s (2s wait + 1s overhead)
        assert elapsed < 3, f"Should timeout within 3s, took {elapsed:.1f}s"


def test_config_timeout_honored(chrome_test_url):
    """Test that SCREENSHOT_TIMEOUT config controls the navigation wait budget."""

    with tempfile.TemporaryDirectory() as tmpdir:
        with chrome_session(
            Path(tmpdir),
            snapshot_id="testtimeout",
            test_url=chrome_test_url,
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_process, _pid, snapshot_chrome_dir, env):
            screenshot_dir = snapshot_chrome_dir.parent / "screenshot"
            screenshot_dir.mkdir()
            env["SCREENSHOT_TIMEOUT"] = "1"
            start = time.monotonic()
            result = subprocess.run(
                [
                    str(SCREENSHOT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=testtimeout",
                ],
                cwd=screenshot_dir,
                capture_output=True,
                text=True,
                env=env,
                timeout=5,
            )
            elapsed = time.monotonic() - start

        assert result.returncode != 0, "Should fail when navigation never completes"
        assert elapsed < 2.5, f"Should honor 1s timeout, took {elapsed:.1f}s"
        result_json = parse_jsonl_output(result.stdout)
        assert result_json is not None
        assert result_json["status"] == "failed", result_json


def test_missing_url_argument():
    """Test that hook fails gracefully when URL argument is missing."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        snap_dir = tmpdir / "snap"
        snap_dir.mkdir(parents=True, exist_ok=True)
        env = get_test_env() | {"SNAP_DIR": str(snap_dir)}
        result = subprocess.run(
            [str(SCREENSHOT_HOOK), "--snapshot-id=test-missing-url"],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )

        # Should exit with error
        assert result.returncode != 0, "Should fail when URL is missing"
        assert "Usage:" in result.stderr or "url" in result.stderr.lower()


def test_url_only_without_snapshot_id_argument(chrome_test_url):
    """Test that hook accepts URL without snapshot-id."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        snap_dir = tmpdir / "snap"
        snap_dir.mkdir(parents=True, exist_ok=True)
        env = get_test_env() | {"SNAP_DIR": str(snap_dir)}
        env["SCREENSHOT_ENABLED"] = "False"
        result = subprocess.run(
            [str(SCREENSHOT_HOOK), f"--url={chrome_test_url}"],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )

        # Should skip successfully and not require --snapshot-id
        assert result.returncode == 0, "Should not require snapshot-id"
        result_json = parse_jsonl_output(result.stdout)
        assert result_json is not None
        assert result_json["status"] == "skipped", result_json
        assert result_json["output_str"] == "SCREENSHOT_ENABLED=False"


def test_no_cdp_url_fails(chrome_test_url):
    """Test error when chrome dir exists but no cdp_url.txt."""
    with tempfile.TemporaryDirectory() as tmpdir:
        with chrome_session(
            Path(tmpdir),
            snapshot_id="test-no-cdp",
            test_url=chrome_test_url,
            navigate=True,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_process, _pid, chrome_dir, env):
            (chrome_dir / "cdp_url.txt").unlink()
            screenshot_dir = chrome_dir.parent / "screenshot"
            screenshot_dir.mkdir()
            result = subprocess.run(
                [
                    str(SCREENSHOT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=test-no-cdp",
                ],
                cwd=screenshot_dir,
                capture_output=True,
                text=True,
                timeout=7,
                env=env,
            )

        assert result.returncode != 0
        assert "no chrome session" in result.stderr.lower()


def test_no_target_id_fails(chrome_test_url):
    """Test error when cdp_url exists but no target_id.txt."""
    with tempfile.TemporaryDirectory() as tmpdir:
        with chrome_session(
            Path(tmpdir),
            snapshot_id="test-no-target",
            test_url=chrome_test_url,
            navigate=True,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_process, _pid, chrome_dir, env):
            (chrome_dir / "target_id.txt").unlink()
            screenshot_dir = chrome_dir.parent / "screenshot"
            screenshot_dir.mkdir()
            result = subprocess.run(
                [
                    str(SCREENSHOT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=test-no-target",
                ],
                cwd=screenshot_dir,
                capture_output=True,
                text=True,
                timeout=7,
                env=env,
            )

        assert result.returncode != 0
        assert "target_id.txt" in result.stderr.lower()


def test_target_loss_preserves_capture_error(tmp_path, screenshot_httpserver):
    """A real target loss during image readiness must not become a detach error."""
    server = screenshot_httpserver
    release = threading.Event()

    def pending_image(_request):
        release.wait(timeout=30)
        return Response(b"", content_type="image/png")

    server.expect_request("/image.png").respond_with_handler(pending_image)
    server.expect_request("/").respond_with_data(
        '<img src="/image.png" width="100" height="100">',
        content_type="text/html",
    )
    try:
        with chrome_session(tmp_path, test_url=server.url_for("/"), timeout=30) as (
            _,
            chrome_pid,
            chrome_dir,
            env,
        ):
            script = r"""
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const utils = require(process.argv[1]);
(async () => {
  const {browser, page, targetId} = await utils.connectToPage({chromeSessionDir: process.argv[2]});
  const other = await browser.newPage();
  let hook;
  try {
    hook = spawn(process.argv[3], ['--url=' + process.argv[4]], {
      cwd: process.argv[5], env: process.env, stdio: ['ignore', 'pipe', 'pipe'],
    });
    let stdout = '', stderr = '';
    hook.stdout.on('data', data => { stdout += data; });
    const finished = new Promise((resolve, reject) => {
      hook.once('error', reject);
      hook.once('close', code => resolve(code));
    });
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('Hook never reached pending image readiness: ' + stderr)), 10000);
      hook.stderr.on('data', data => {
        stderr += data;
        if (stderr.includes('"incompleteImages":1')) { clearTimeout(timer); resolve(); }
      });
    });
    await utils.sendBrowserCommand(browser, 'Target.closeTarget', {targetId});
    const code = await finished;
    assert.equal(await other.evaluate(() => 6 * 7), 42, 'unrelated renderer remains responsive');
    assert.equal(browser.connected, true, 'shared browser remains connected');
    console.log(JSON.stringify({code, stdout, stderr}));
  } finally {
    if (hook && hook.exitCode === null) hook.kill('SIGTERM');
    await other.close();
    await browser.disconnect();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
            result = subprocess.run(
                [
                    env["NODE_BINARY"],
                    "-e",
                    script,
                    str(CHROME_PLUGIN_DIR / "chrome_utils.js"),
                    str(chrome_dir),
                    str(SCREENSHOT_HOOK),
                    server.url_for("/"),
                    str(chrome_dir.parent),
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            assert result.returncode == 0, result.stderr
            outcome = json.loads(result.stdout)
            assert outcome["code"] == 1, outcome
            record = parse_jsonl_output(outcome["stdout"])
            assert record and record["status"] == "failed", outcome
            assert "Session already detached" not in record["output_str"], outcome
            assert "Waiting failed" in record["output_str"], outcome
            assert psutil.Process(chrome_pid).is_running()
            assert not (chrome_dir.parent / "screenshot/screenshot.png").exists()
    finally:
        release.set()


def test_exited_chrome_endpoint_fails(chrome_test_url):
    """Test the real failure when Chrome exits before screenshot extraction."""
    with tempfile.TemporaryDirectory() as tmpdir:
        with chrome_session(
            Path(tmpdir),
            snapshot_id="test-invalid-cdp",
            test_url=chrome_test_url,
            navigate=True,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_process, pid, chrome_dir, env):
            chrome_process = psutil.Process(pid)
            chrome_process.terminate()
            chrome_process.wait()
            env["SCREENSHOT_TIMEOUT"] = "2"
            screenshot_dir = chrome_dir.parent / "screenshot"
            screenshot_dir.mkdir()
            result = subprocess.run(
                [
                    str(SCREENSHOT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=test-invalid-cdp",
                ],
                cwd=screenshot_dir,
                capture_output=True,
                text=True,
                timeout=7,
                env=env,
            )

        assert result.returncode != 0


def test_invalid_timeout_uses_default(chrome_test_url):
    """Test that invalid SCREENSHOT_TIMEOUT fails through the hook's ArchiveResult path."""
    with tempfile.TemporaryDirectory() as tmpdir:
        with chrome_session(
            Path(tmpdir),
            snapshot_id="test-invalid-timeout",
            test_url=chrome_test_url,
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (_process, _pid, chrome_dir, env):
            screenshot_dir = chrome_dir.parent / "screenshot"
            screenshot_dir.mkdir()
            env["SCREENSHOT_TIMEOUT"] = "invalid"
            result = subprocess.run(
                [
                    str(SCREENSHOT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=test-invalid-timeout",
                ],
                cwd=screenshot_dir,
                capture_output=True,
                text=True,
                timeout=5,
                env=env,
            )

        assert result.returncode != 0
        result_json = parse_jsonl_output(result.stdout)
        assert result_json is not None
        assert result_json["status"] == "failed", result_json
        assert "Invalid SCREENSHOT_TIMEOUT=invalid" in result_json["output_str"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
