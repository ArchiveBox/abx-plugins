"""Real stagehand snapshot hooks without ArchiveBox."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from abx_plugins.plugins.base.testing import parse_jsonl_records, run_hook
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session
from abx_plugins.plugins.chrome.tests.browser_hook_helpers import (
    assert_unconfigured_hook,
    read_config_macro,
    assert_script_capture,
)

PLUGIN = Path(__file__).parents[1]
HOOK = PLUGIN / "on_Snapshot__31_stagehand.js"


def test_browser_environment_uses_official_package(ensure_chrome_test_prereqs):
    from abx_plugins.plugins.base.utils import load_required_binary_from_config
    from abx_plugins.plugins.stagehand.runtime import browser_environment

    binary = load_required_binary_from_config(
        "stagehand",
        PLUGIN / "config.json",
        install=True,
    )
    module = Path(browser_environment(binary)["ARCHIVEBOX_STAGEHAND_MODULE"])
    metadata = json.loads((module.parent.parent / "package.json").read_text())
    assert metadata["name"] == "@browserbasehq/stagehand"
    assert metadata["version"] == "4.5.0"
    assert module.name == "index.mjs"


def test_unconfigured_hook(tmp_path):
    assert_unconfigured_hook(HOOK, tmp_path)


def test_script_capture(tmp_path, httpserver, ensure_chrome_test_prereqs):
    assert_script_capture(
        HOOK,
        'if (await page.evaluate("window.driverToken") !== "page-owned") throw new Error("Wrong world");\nawait page.evaluate("document.querySelector(\'#prepare\').click()");',
        tmp_path,
        httpserver,
    )


def test_concurrent_stagehand_clients(tmp_path, httpserver, ensure_chrome_test_prereqs):
    """The extension admits a single client for the entire shared browser."""
    httpserver.expect_request("/").respond_with_data(
        "<title>Shared browser</title>",
        content_type="text/html",
    )
    url = httpserver.url_for("/")
    with chrome_session(tmp_path, test_url=url) as (_, _, chrome_dir, env):
        snapshot = chrome_dir.parent

        def capture(name):
            # Keep the first client attached while the other hook starts.
            script = f"""
const title = await page.evaluate("new Promise(resolve => setTimeout(() => resolve(document.title), 1000))");
await (await import("node:fs/promises")).writeFile(outputDir + "/{name}.txt", title);
"""
            return run_hook(
                HOOK,
                url,
                name,
                cwd=snapshot,
                env={**env, "SNAP_DIR": str(snapshot), "STAGEHAND_SCRIPT": script},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            for code, stdout, stderr in pool.map(capture, ("first", "second")):
                assert code == 0, stderr + stdout
                assert parse_jsonl_records(stdout)[-1]["status"] == "succeeded"
        for name in ("first", "second"):
            assert (
                snapshot / "stagehand" / f"{name}.txt"
            ).read_text() == "Shared browser"


def test_native_startup_and_latency(
    tmp_path,
    httpserver,
    ensure_chrome_test_prereqs,
):
    assert_script_capture(
        HOOK,
        """
if (!client.initialized) throw new Error('Stagehand did not finish startup');
const timings = [];
for (let i = 0; i < 3; i++) {
  const started = performance.now();
  if (await page.evaluate('document.title') !== 'Unprepared')
    throw new Error('Wrong native evaluation result');
  const elapsed = performance.now() - started;
  timings.push(elapsed);
  if (elapsed > 2000)
    throw new Error('Native evaluation waited for a missing keepalive listener');
}
await (await import('node:fs/promises')).writeFile(config.SNAP_DIR + '/native-timings.json', JSON.stringify(timings));
await page.evaluate("document.querySelector('#prepare').click()");
""",
        tmp_path,
        httpserver,
    )


def test_native_keyboard_input(tmp_path, httpserver, ensure_chrome_test_prereqs):
    assert_script_capture(
        HOOK,
        """
await page.evaluate("document.querySelector('#prepare').focus()");
await page.keyPress('Enter');
""",
        tmp_path,
        httpserver,
    )


def test_script_failure_preserves_tab(tmp_path, httpserver, ensure_chrome_test_prereqs):
    assert_script_capture(
        HOOK,
        'throw new Error("Requested failure");',
        tmp_path,
        httpserver,
        expected_status="failed",
        expected_title="Unprepared",
    )


def test_saved_files(tmp_path, httpserver, ensure_chrome_test_prereqs):
    assert_script_capture(
        HOOK,
        'await (await import("node:fs/promises")).writeFile(outputDir + "/page.html", "<!DOCTYPE html>" + await page.evaluate("document.documentElement.outerHTML"));',
        tmp_path,
        httpserver,
        expected_title="Unprepared",
        saved_file=True,
    )


@pytest.mark.parametrize(
    "domain, status, title",
    [
        ("example.com", "skipped", "Unprepared"),
        (None, "succeeded", "Prepared"),
    ],
)
def test_domain_filtered_script(
    tmp_path,
    httpserver,
    ensure_chrome_test_prereqs,
    domain,
    status,
    title,
):
    domain = domain or urlsplit(httpserver.url_for("/")).hostname
    script = read_config_macro(HOOK, "+ Domain guard").replace("example.com", domain)
    assert_script_capture(
        HOOK,
        script + "await page.evaluate(\"document.querySelector('#prepare').click()\");",
        tmp_path,
        httpserver,
        expected_status=status,
        expected_title=title,
        expected_output=f"Domain not selected: {urlsplit(httpserver.url_for('/')).hostname}"
        if status == "skipped"
        else None,
    )


def test_domain_prompt_uses_agent_validation(
    tmp_path,
    httpserver,
    ensure_chrome_test_prereqs,
):
    script = read_config_macro(HOOK, "+ Domain prompts")
    script = script.replace("example.com", urlsplit(httpserver.url_for("/")).hostname)
    script = script.replace("__VALUE__", '"Click the Prepare page button."')
    assert_script_capture(
        HOOK,
        script,
        tmp_path,
        httpserver,
        {"STAGEHAND_MODEL": ""},
        expected_status="failed",
        expected_title="Unprepared",
        expected_output="An agent model in provider/model format is required",
    )
