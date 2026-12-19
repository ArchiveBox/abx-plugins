"""Timed-out attachments must release connections that finish after recovery."""

import json
import os
import shutil
import signal
import subprocess
import threading

import psutil
import pytest

from abx_plugins.plugins.base.testing import parse_jsonl_output
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    chrome_runtime_dir,
    CHROME_UTILS,
    PLUGINS_ROOT,
    chrome_session,
    fetch_devtools_targets,
)


@pytest.mark.parametrize("operation", ["calendar", "probe", "inspect", "attach"])
def test_late_browser_connection_is_released(
    tmp_path,
    httpserver,
    ensure_chrome_test_prereqs,
    operation,
):
    httpserver.expect_request("/").respond_with_data(
        "<!doctype html><h1>ArchiveBox page without calendar links</h1>",
        content_type="text/html",
    )
    url = httpserver.url_for("/")
    with chrome_session(tmp_path, test_url=url, timeout=45) as (_, pid, chrome, env):
        endpoint = (chrome / "cdp_url.txt").read_text().strip()
        before = fetch_devtools_targets(endpoint)
        targets = {t["id"]: t["url"] for t in before if t["type"] == "page"}
        if operation == "calendar":
            command = [
                str(PLUGINS_ROOT / "calendar/on_Snapshot__53_calendar.js"),
                f"--url={url}",
            ]
        else:
            command = [
                env["NODE_BINARY"],
                "-e",
                """
const utils = require(process.argv[1]);
const operation = process.argv[2];
const target = process.argv[3];
(async () => {
  if (operation === 'attach') {
    const {browser, page} = await utils.connectToPage({chromeSessionDir: target, timeoutMs: 8000});
    try {
      console.log(JSON.stringify({url: page.url()}));
    } finally {
      browser.disconnect();
    }
    return;
  }
  const result = await utils.inspectChromeSessionArtifacts(target, {
    requireTargetId: operation === 'inspect', probeTimeoutMs: 2000,
    processIsLocal: false,
  });
  console.log(JSON.stringify(result));
})().catch(error => { console.error(error); process.exitCode = 1; });
""",
                str(CHROME_UTILS),
                operation,
                str(chrome),
            ]

        browser = psutil.Process(pid)
        # Pause only this test's real browser past the attachment deadline, then
        # let it recover. Late successful connections used to keep Node alive.
        browser.send_signal(signal.SIGSTOP)
        resume = threading.Timer(4, lambda: browser.send_signal(signal.SIGCONT))
        resume.start()
        process = None
        try:
            process = subprocess.Popen(
                command,
                cwd=chrome.parent,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            stdout, stderr = process.communicate(timeout=10)
            assert process.returncode == 0, stdout + stderr
            if operation == "calendar":
                result = parse_jsonl_output(stdout)
                assert result is not None, stdout
                assert result["status"] == "noresults", stdout
                assert result["output_str"] == "No calendar feed or ICS invitation"
                assert not (chrome.parent / "calendar").exists()
            elif operation == "attach":
                assert json.loads(stdout) == {"url": url}
            else:
                result = json.loads(stdout)
                assert result["stale"] is True, result
                expected = (
                    "cdp unreachable"
                    if operation == "probe"
                    else "Timed out connecting to browser"
                )
                assert expected in result["reason"]
            assert browser.is_running()
            assert {
                t["id"]: t["url"]
                for t in fetch_devtools_targets(endpoint)
                if t["type"] == "page"
            } == targets
        finally:
            browser.send_signal(signal.SIGCONT)
            resume.cancel()
            resume.join()
            if process is not None and process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate(timeout=5)


def test_attach_distinguishes_exited_owned_chrome_from_supplied_cdp(
    tmp_path,
    httpserver,
    ensure_chrome_test_prereqs,
):
    httpserver.expect_request("/").respond_with_data(
        "<!doctype html><title>Captured page</title>",
        content_type="text/html",
    )
    markers = tmp_path / "published-chrome"
    markers.mkdir()
    with chrome_session(tmp_path, test_url=httpserver.url_for("/"), timeout=45) as (
        _,
        pid,
        chrome,
        env,
    ):
        assert int((chrome_runtime_dir(chrome) / "chrome.pid").read_text()) == pid
        endpoint = (chrome / "cdp_url.txt").read_text().strip()
        # Keep the exact state that a browser killed without cleanup leaves
        # behind, without keeping the Chromium process or its capture alive.
        chrome_runtime_dir(markers).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(
            chrome_runtime_dir(chrome) / "chrome.pid",
            chrome_runtime_dir(markers) / "chrome.pid",
        )
        for name in ("browser.json", "cdp_url.txt", "target_id.txt"):
            shutil.copyfile(chrome / name, markers / name)

    for supplied_cdp in ("", endpoint):
        result = subprocess.run(
            [
                env["NODE_BINARY"],
                "-e",
                """
const {connectToPage} = require(process.argv[1]);
connectToPage({chromeSessionDir: process.argv[2], timeoutMs: 1000})
  .then(({browser}) => { browser.disconnect(); process.exitCode = 1; })
  .catch(error => console.log(JSON.stringify({
    error: error.message,
    cause: error.cause?.message,
  })));
""",
                str(CHROME_UTILS),
                str(markers),
            ],
            cwd=markers.parent,
            env={**env, "CHROME_CDP_URL": supplied_cdp, "CHROME_IS_LOCAL": "true"},
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        failure = json.loads(result.stdout)
        if supplied_cdp:
            assert "Chrome process exited" not in failure["error"], failure
        else:
            assert failure["error"].startswith(
                "Chrome process exited while connecting to CDP:",
            ), failure
            assert failure["cause"] and failure["cause"] != "[object Object]", failure
    assert int((chrome_runtime_dir(markers) / "chrome.pid").read_text()) == pid
    assert (markers / "cdp_url.txt").read_text().strip() == endpoint
