"""The managed browser must satisfy Chrome’s minimum and match the live session."""

import json
import subprocess

from abxpkg import SemVer

from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    CHROME_UTILS,
    chrome_session,
    get_test_env,
    install_chromium_with_abxpkg,
)


def test_managed_browser_is_stable_chrome(
    tmp_path,
    httpserver,
    ensure_chrome_test_prereqs,
):
    env = get_test_env()
    # A fresh install must exercise the stable channel even when the machine
    # already has another compatible version in a managed provider cache.
    env["ABXPKG_LIB_DIR"] = str(tmp_path / "lib")
    env["ABXPKG_PUPPETEER_ROOT"] = str(tmp_path / "puppeteer")
    config = json.loads((CHROME_UTILS.parent / "config.json").read_text())
    chrome = next(
        binary
        for binary in config["required_binaries"]
        if binary["name"] == "{CHROME_BINARY}"
    )
    assert chrome["overrides"]["puppeteer"]["install_args"][0] == "chrome@stable"
    # A system Chromium can satisfy the env provider without exercising
    # the managed installation. Select the declared provider for both probes.
    assert "puppeteer" in chrome["binproviders"].split(",")
    chrome["binproviders"] = "puppeteer"
    config_path = tmp_path / "chrome.json"
    config_path.write_text(json.dumps(config))
    env.pop("CHROME_BINARY", None)
    binary = install_chromium_with_abxpkg(env, config_path=config_path)
    version = subprocess.run(
        [binary, "--version"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    expected_version = version.stdout.strip().split()[-1]
    assert version.stdout.strip() == f"Google Chrome for Testing {expected_version}"
    assert SemVer(expected_version) >= SemVer(chrome["min_version"])
    httpserver.expect_request("/").respond_with_data(
        "<!doctype html><title>Stable Chrome capture</title><h1>ArchiveBox</h1>",
        content_type="text/html",
    )
    with chrome_session(
        tmp_path,
        test_url=httpserver.url_for("/"),
        timeout=30,
        env_overrides={"CHROME_BINARY": binary},
    ) as (
        _,
        _,
        chrome,
        runtime,
    ):
        result = subprocess.run(
            [
                runtime["NODE_BINARY"],
                "-e",
                """
const utils = require(process.argv[1]);
(async () => {
  const {browser, page} = await utils.connectToPage({chromeSessionDir: process.argv[2]});
  try {
    console.log(JSON.stringify({version: await browser.version(), title: await page.title()}));
  } finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
""",
                str(CHROME_UTILS),
                str(chrome),
            ],
            env=runtime,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {
            "version": f"Chrome/{expected_version}",
            "title": "Stable Chrome capture",
        }
