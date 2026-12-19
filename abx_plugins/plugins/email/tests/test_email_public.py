# ci-environment: provider-public
"""Run the hook on the public gallery source archived as a local file."""

import json
import os
import subprocess
from pathlib import Path
from urllib.request import urlopen

from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output


def test_saved_email(tmp_path):
    plugin = Path(__file__).parents[1]
    url = json.loads((plugin / "screenshot.json").read_text())["url"]
    source = tmp_path / "staticfile/nodemailer.eml"
    source.parent.mkdir()
    with urlopen(url, timeout=30) as response:
        source.write_bytes(response.read())
    hook = get_hook_script(plugin, "on_Snapshot__66_email.js")
    assert hook is not None
    result = subprocess.run(
        [str(hook), "--url=" + url + "#message"],
        cwd=tmp_path,
        env={**os.environ, "SNAP_DIR": str(tmp_path), "EMAIL_ENABLED": "true"},
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record is not None, result.stdout
    assert record["status"] == "succeeded", result.stdout
    assert record["output_str"] == "email/email.json"
    data = json.loads((tmp_path / "email/email.json").read_text())
    assert data["subject"].startswith("Nodemailer is unicode friendly ✔")
    (message,) = data["messages"]
    assert "Hello to myself!" in message["text"]
    assert message["attachments"] == ["image.png", "nyan cat ✔.gif", "notes.txt"]
    assert message["address"] == "andris@kreata.ee"
    assert "Received" not in message
