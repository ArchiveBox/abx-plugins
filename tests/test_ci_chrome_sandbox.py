# ci-runner: hosted-linux
# Chrome's setuid sandbox is a Linux executable, used by the hosted CI jobs.
"""Resolve the sandbox from both aliases of the configured stable browser."""

import json
import os
import runpy
import subprocess
from pathlib import Path

import pytest
from abxpkg import SemVer

from abx_plugins.plugins.base.utils import load_required_binary


@pytest.mark.parametrize("binary", ["chrome", "chromium"])
def test_sandbox_matches_installed_browser(tmp_path, binary):
    root = Path(__file__).resolve().parents[1]
    config = json.loads((root / "abx_plugins/plugins/chrome/config.json").read_text())
    record = next(
        item
        for item in config["required_binaries"]
        if item["name"] == "{CHROME_BINARY}"
    )
    lib = str(tmp_path / "lib")
    installed = load_required_binary(
        {**record, "name": binary},
        config={"ABXPKG_LIB_DIR": lib},
        environ={**os.environ, "ABXPKG_LIB_DIR": lib},
        install=True,
    )
    provider = installed.loaded_binprovider.name
    assert provider in record["binproviders"].split(",")
    assert installed.loaded_version >= SemVer(record["min_version"])
    browser = Path(installed.loaded_abspath)
    resolve = runpy.run_path(str(root / ".github/ci_chrome_sandbox.py"))[
        "sandbox_for_browser"
    ]
    helper = resolve(browser)
    assert helper.read_bytes().startswith(b"\x7fELF")
    bundled_browser = helper.with_name("chrome")
    assert bundled_browser.is_file()
    version = subprocess.check_output([browser, "--version"], text=True, timeout=10)
    assert (
        subprocess.check_output([bundled_browser, "--version"], text=True, timeout=10)
        == version
    )
    if provider == "puppeteer":
        assert record["overrides"]["puppeteer"]["install_args"][0] == "chrome@stable"
        assert SemVer(version.split()[-1]) >= SemVer(record["min_version"])
    result = subprocess.run(
        [str(helper), "--get-api"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert int(result.stdout.strip()) > 0
