# ci-runner: hosted
# A cold profile must start within the Chrome launcher deadline even when
# other browser jobs saturate the shared disk.
"""The snapshot tab's baseline emulation must outlive every hook's override."""

import json
import subprocess

import pytest
from pytest_httpserver import HTTPServer

from abx_plugins.plugins.base.testing import parse_jsonl_output
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    CHROME_UTILS,
    chrome_session,
)

pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")
PLUGINS_DIR = CHROME_UTILS.parent.parent
SCREENSHOT_HOOK = PLUGINS_DIR / "screenshot" / "on_Snapshot__51_screenshot.js"
MOBILESIZE_HOOK = PLUGINS_DIR / "mobilesize" / "on_Snapshot__60_mobilesize.js"


def _tab_state(env: dict[str, str], chrome_dir) -> dict:
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            """
const {connectToPage} = require(process.argv[1]);
(async () => {
  const {browser, page} = await connectToPage({chromeSessionDir: process.argv[2]});
  try {
    const state = await page.evaluate(() => ({
      width: innerWidth, height: innerHeight,
      visibility: document.visibilityState, focused: document.hasFocus(),
    }));
    const [child] = page.mainFrame().childFrames();
    if (child) {
      state.isolated = child.client !== page.mainFrame().client;
      state.embedded = await child.evaluate(() => {
        measure();
        return window.sizes;
      });
      const png = require('path').resolve(process.argv[2], '../screenshot/screenshot.png');
      if (require('fs').existsSync(png)) {
        // Matching PNG dimensions alone can miss a crop of a larger layout.
        state.capture = await page.evaluate(async base64 => {
          const bytes = Uint8Array.from(atob(base64), c => c.charCodeAt(0));
          const bitmap = await createImageBitmap(new Blob([bytes], {type: 'image/png'}));
          const ctx = new OffscreenCanvas(1, 1).getContext('2d');
          ctx.drawImage(bitmap, 1 - bitmap.width, 1 - bitmap.height);
          return [bitmap.width, bitmap.height, ...ctx.getImageData(0, 0, 1, 1).data];
        }, require('fs').readFileSync(png, 'base64'));
      }
    }
    console.log(JSON.stringify(state));
  } finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exit(1); });
""",
            str(CHROME_UTILS),
            str(chrome_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def _run_hook(hook, env: dict[str, str], url: str, cwd) -> dict:
    result = subprocess.run(
        [str(hook), f"--url={url}"],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    record = parse_jsonl_output(result.stdout)
    assert record is not None and record["status"] == "succeeded", (
        result.stdout,
        result.stderr,
    )
    return record


@pytest.fixture
def frame_server():
    # Chrome can preconnect to a second site before issuing its request.
    # A single-threaded listener would block the real load on the idle socket.
    with HTTPServer(host="127.0.0.1", threaded=True) as server:
        yield server


@pytest.mark.parametrize("scale", [1, 2])
def test_cross_site_frame_keeps_its_layout_viewport(frame_server, tmp_path, scale):
    # Chromium can put a cross-site frame in its own renderer. Its layout
    # must still fit the embedding element when the tab is emulated.
    url = frame_server.url_for("/")
    src = frame_server.url_for("/embedded").replace("127.0.0.1", "localhost")
    frame_server.expect_request("/").respond_with_data(
        f'<!doctype html><iframe width="300" height="65" src="{src}"></iframe>'
        '<footer style="position:fixed;right:0;bottom:0;width:12px;height:12px;background:green"></footer>',
        content_type="text/html",
    )
    frame_server.expect_request("/favicon.ico").respond_with_data("", status=404)
    frame_server.expect_request("/embedded").respond_with_data(
        """<!doctype html><title>Embedded document</title>
        <script>
          // A transient resize during capture can leave the right edge outside
          // the iframe even if the original dimensions return on disconnect.
          window.sizes = [];
          function measure() {
            // A renderer can start before the parent lays out its iframe.
            if (innerWidth) sizes.push([innerWidth, innerHeight, document.documentElement.clientWidth,
              visualViewport.width, devicePixelRatio, matchMedia('(width: 300px)').matches]);
          }
          addEventListener('load', measure);
          addEventListener('resize', measure);
        </script>""",
        content_type="text/html",
    )
    with chrome_session(
        tmp_path,
        test_url=url,
        timeout=45,
        env_overrides={
            "CHROME_RESOLUTION": "1200,800",
            "CHROME_WAIT_FOR": "load",
            # A headed or external window can be larger than the tab.
            "CHROME_ARGS_EXTRA": '["--site-per-process", "--window-size=1600,1000"]',
            **({"BROWSER_DEVICE_SCALE_FACTOR": "2"} if scale == 2 else {}),
        },
    ) as (_, _, chrome_dir, env):
        state = _tab_state(env, chrome_dir)
        assert state["width"] == 1200
        assert state["isolated"]
        expected = [300, 65, 300, 300, scale, True]
        assert state["embedded"] and all(size == expected for size in state["embedded"])
        screenshot_dir = chrome_dir.parent / "screenshot"
        screenshot_dir.mkdir()
        # Inherit the live viewport by default. An explicit size may change
        # its CSS dimensions but must still deliver every source pixel.
        for settings, width, height in [
            ({}, 1200, 800),
            ({"SCREENSHOT_RESOLUTION": "1440,900"}, 1440, 900),
        ]:
            _run_hook(SCREENSHOT_HOOK, env | settings, url, screenshot_dir)
            after = _tab_state(env, chrome_dir)
            assert all(size == expected for size in after["embedded"]), after
            assert after["capture"] == [width * scale, height * scale, 0, 128, 0, 255]


def test_snapshot_tab_keeps_persona_viewport_and_focus_after_hook_overrides(
    httpserver,
    tmp_path,
):
    """Hook viewport overrides end with the hook; the persona baseline stays.

    WHY: Chrome keeps one emulated size per tab, not one per CDP session. When
    a hook's session that set a viewport ends, Chrome reverts the whole tab to
    its unemulated window size (1440x1913 here), discarding the persona's
    CHROME_RESOLUTION override held by another live session. Hidden tabs
    defer that resize, so it surfaced once snapshot tabs were kept visible and
    focused (needed so hidden-tab media deferral cannot skip video), and later
    hooks captured the window size. The persona session owns the baseline.
    """
    httpserver.expect_request("/").respond_with_data(
        "<!doctype html><title>Viewport baseline</title><main>baseline</main>",
        content_type="text/html",
    )
    httpserver.expect_request("/favicon.ico").respond_with_data("", status=404)
    url = httpserver.url_for("/")
    with chrome_session(
        tmp_path,
        test_url=url,
        timeout=45,
        env_overrides={"CHROME_RESOLUTION": "1440,2000"},
    ) as (_, _, chrome_dir, env):
        persona = {"width": 1440, "height": 2000}
        baseline = _tab_state(env, chrome_dir)
        assert baseline == {**persona, "visibility": "visible", "focused": True}

        _run_hook(
            PLUGINS_DIR / "infiniscroll" / "on_Snapshot__45_infiniscroll.js",
            env
            | {
                "INFINISCROLL_SCROLL_LIMIT": "1",
                "INFINISCROLL_SCROLL_DELAY": "100",
                "INFINISCROLL_EXPAND_DETAILS": "False",
            },
            url,
            tmp_path,
        )
        assert _tab_state(env, chrome_dir) == baseline

        screenshot_dir = tmp_path / "screenshot"
        screenshot_dir.mkdir()
        _run_hook(
            SCREENSHOT_HOOK,
            env | {"SCREENSHOT_RESOLUTION": "1280,800"},
            url,
            screenshot_dir,
        )
        assert _tab_state(env, chrome_dir) == baseline

        mobilesize_dir = tmp_path / "mobilesize"
        mobilesize_dir.mkdir()
        record = _run_hook(
            MOBILESIZE_HOOK,
            env
            | {
                "MOBILESIZE_WIDTH": "390",
                "MOBILESIZE_HEIGHT": "844",
                "MOBILESIZE_TIMEOUT": "16",
                "MOBILESIZE_WAIT": "1",
            },
            url,
            mobilesize_dir,
        )
        assert "390x844" in record["output_str"], record
        assert _tab_state(env, chrome_dir) == baseline
