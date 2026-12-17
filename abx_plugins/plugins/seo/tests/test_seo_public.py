# ci-environment: provider-public
"""Check SEO files for a public capture without structured data."""

import json
import subprocess
from pathlib import Path

from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session

SEO_HOOK = get_hook_script(Path(__file__).parents[1], "on_Snapshot__*_seo.js")


def test_no_structured_data(tmp_path, ensure_chrome_test_prereqs):
    # A normal HTML capture without optional metadata still needs a
    # primary result. Use a live page with only ordinary link metadata.
    url = "https://news.ycombinator.com/"
    assert SEO_HOOK is not None
    with chrome_session(tmp_path, test_url=url, timeout=45) as (_, _, chrome, env):
        output = chrome.parent / "seo"
        output.mkdir(exist_ok=True)
        result = subprocess.run(
            [str(SEO_HOOK), "--url=" + url],
            cwd=output,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "succeeded", result.stdout
        assert (
            json.loads((chrome.parent / record["output_str"]).read_text())["url"] == url
        )
        assert not (output / "jsonld.json").exists()
        assert not (output / "embeds.json").exists()
