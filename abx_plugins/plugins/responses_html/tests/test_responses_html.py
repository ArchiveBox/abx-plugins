"""The primary saved XHTML document must match the preview inputs."""

import json
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path

from abx_plugins.plugins.base.testing import start_process_and_wait_for_ready
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    CHROME_NAVIGATE_HOOK,
    chrome_session,
)


def test_xhtml_document(tmp_path, httpserver, ensure_chrome_test_prereqs):
    plugin = Path(__file__).resolve().parents[1]
    hook = next((plugin.parent / "responses").glob("on_Snapshot__*"))
    body = b'<html xmlns="http://www.w3.org/1999/xhtml"><body>ArchiveBox</body></html>'
    httpserver.expect_request("/").respond_with_data(
        body,
        content_type="application/xhtml+xml",
    )
    url = httpserver.url_for("/")
    with chrome_session(tmp_path, test_url=url, navigate=False) as (_, _, chrome, env):
        output = chrome.parent / "responses"
        output.mkdir()
        recorder = start_process_and_wait_for_ready(
            [str(hook), f"--url={url}"],
            cwd=output,
            env=env,
        )
        try:
            subprocess.run(
                [str(CHROME_NAVIGATE_HOOK), f"--url={url}"],
                cwd=chrome,
                env=env,
                timeout=60,
                check=True,
            )
        finally:
            recorder.terminate()
            stdout, stderr = recorder.communicate(timeout=30)
        assert recorder.returncode == 0, stderr
        record = json.loads(stdout)
        assert record["status"] == "succeeded"
        saved = chrome.parent / record["output_str"]
        assert saved.suffix == ".xhtml"
        assert saved.read_bytes() == body
        inputs = json.loads((plugin / "config.json").read_text())["inputs"]
        assert any(fnmatchcase(record["output_str"], pattern) for pattern in inputs)
