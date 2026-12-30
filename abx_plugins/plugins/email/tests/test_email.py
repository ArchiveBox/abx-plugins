"""Exercise the executable with no previous output and with capture disabled."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output


@pytest.mark.parametrize(
    ("enabled", "status"),
    [("true", "noresults"), ("false", "skipped")],
)
def test_no_email_output(tmp_path, enabled, status):
    hook = get_hook_script(Path(__file__).parents[1], "on_Snapshot__66_email.js")
    assert hook is not None
    # The only local mail file is from an earlier input, unrelated to this URL.
    source = tmp_path / "staticfile/simple.eml"
    source.parent.mkdir()
    source.write_bytes(Path(__file__).with_name("simple.eml").read_bytes())
    result = subprocess.run(
        [str(hook), "--url=https://news.ycombinator.com/"],
        cwd=tmp_path,
        env={**os.environ, "SNAP_DIR": str(tmp_path), "EMAIL_ENABLED": enabled},
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record is not None, result.stdout
    assert record["status"] == status
    assert not (tmp_path / "email/email.json").exists()


# Public example from nodemailer/mailparser@886475f1, examples/simple.eml.
# Keep a small offline email so parsing and the size guard need no network.
@pytest.mark.parametrize("oversize", [False, True])
def test_email_document(tmp_path, oversize):
    plugin = Path(__file__).parents[1]
    hook = get_hook_script(plugin, "on_Snapshot__66_email.js")
    assert hook is not None
    source = tmp_path / "staticfile/simple.eml"
    source.parent.mkdir()
    source.write_bytes((plugin / "tests/simple.eml").read_bytes())
    if oversize:
        with source.open("r+b") as handle:
            handle.truncate(32 * 1024 * 1024 + 1)
    result = subprocess.run(
        [str(hook), "--url=" + source.as_uri() + "#message"],
        cwd=tmp_path,
        env={**os.environ, "SNAP_DIR": str(tmp_path), "EMAIL_ENABLED": "true"},
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record is not None, result.stdout
    if oversize:
        assert record["status"] == "noresults"
        assert not (tmp_path / "email/email.json").exists()
        return
    assert record["status"] == "succeeded", result.stdout
    assert record["output_str"] == "email/email.json"
    mail = json.loads((tmp_path / record["output_str"]).read_text())
    assert mail["subject"] == "test"
    assert mail["messages"][0]["text"] == "Hello world!"
