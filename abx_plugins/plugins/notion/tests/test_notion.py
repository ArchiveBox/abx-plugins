"""Reject unrelated pages without creating provider output."""

import subprocess
from pathlib import Path


from abx_plugins.plugins.base.testing import parse_jsonl_output
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session

HOOK = Path(__file__).resolve().parents[1] / "hooks/on_Snapshot__53_notion.js"


def test_unrelated_url_with_browser(tmp_path, ensure_chrome_test_prereqs):
    with chrome_session(
        tmp_path,
        test_url="https://archivebox.io/tests/",
        timeout=60,
    ) as (
        _,
        _,
        chrome,
        env,
    ):
        result = subprocess.run(
            [str(HOOK), "--url=https://archivebox.io/tests/"],
            cwd=chrome.parent,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record is not None, result.stdout
        assert record["status"] == "noresults", result.stdout
        assert not (chrome.parent / "notion").exists()
