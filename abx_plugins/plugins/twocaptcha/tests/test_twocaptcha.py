"""Credential-free 2Captcha behavior through the real hook."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import (
    install_required_binary_from_config,
    parse_jsonl_records,
)
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    create_target_via_cdp,
    fetch_devtools_targets,
    kill_chromium_session,
    launch_chromium_session,
    setup_test_env,
    wait_for_extensions_metadata,
)

PLUGIN_DIR = Path(__file__).parent.parent
CONFIG_SCRIPT = PLUGIN_DIR / "on_CrawlSetup__95_twocaptcha_config.js"
SNAPSHOT_HOOK = PLUGIN_DIR / "on_Snapshot__14_twocaptcha.daemon.bg.js"
NAVIGATE_HOOK = PLUGIN_DIR.parent / "chrome" / "on_Snapshot__30_chrome_navigate.js"
BASE_UTILS_JS = PLUGIN_DIR.parent / "base" / "utils.js"
CHROME_UTILS_JS = PLUGIN_DIR.parent / "chrome" / "chrome_utils.js"
EXTENSION_NAME = "twocaptcha"
EXTENSION_WEBSTORE_ID = "ifibfemgeogfhoebkmokieepdoobkbpo"

TEST_URL = "https://www.google.com/recaptcha/api2/demo"
CHROME_STARTUP_TIMEOUT_SECONDS = 120


def read_captcha_progress(process: subprocess.Popen[str]) -> str:
    """Read one production progress event from the 2Captcha snapshot hook."""
    assert process.stderr is not None
    line = next((line for line in process.stderr if line[:1].isdigit()), "")
    if not line:
        returncode = process.wait(timeout=5)
        assert process.stderr is not None
        stderr = process.stderr.read()
        raise AssertionError(
            "2Captcha hook exited without publishing a progress event "
            f"(exit {returncode}):\n{stderr}",
        )
    return line.strip()


# Alias for backward compatibility with existing test names
launch_chrome = launch_chromium_session
kill_chrome = kill_chromium_session


def install_twocaptcha_extension(
    env: dict[str, str],
):
    loaded = install_required_binary_from_config(PLUGIN_DIR, EXTENSION_NAME, env=env)
    assert loaded.loaded_abspath is not None, f"abxpkg did not resolve {EXTENSION_NAME}"
    assert loaded.loaded_abspath.exists(), loaded.loaded_abspath
    return loaded


def twocaptcha_install_state(loaded) -> dict:
    assert loaded.loaded_abspath is not None
    manifest_path = Path(loaded.loaded_abspath)
    assert manifest_path.exists(), manifest_path
    unpacked_dir = manifest_path.parent

    for cache_file in (
        unpacked_dir.parent / "twocaptcha.extension.json",
        unpacked_dir / "twocaptcha.extension.json",
    ):
        if cache_file.exists():
            return json.loads(cache_file.read_text(encoding="utf-8"))

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return {
        "name": EXTENSION_NAME,
        "webstore_id": EXTENSION_WEBSTORE_ID,
        "version": manifest.get("version"),
        "unpacked_path": str(unpacked_dir),
    }


def configure_twocaptcha(
    env: dict[str, str],
    chrome_dir: Path,
    *,
    url: str,
    snapshot_id: str,
) -> None:
    wait_for_extensions_metadata(chrome_dir, timeout_seconds=10)
    result = subprocess.run(
        [
            str(CONFIG_SCRIPT),
            f"--url={url}",
            f"--snapshot-id={snapshot_id}",
        ],
        env=env,
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"Config hook failed: {result.stderr}"
    assert (chrome_dir / ".twocaptcha_configured").exists()


def test_config_uses_one_vendor_attempt_by_default():
    config = json.loads((PLUGIN_DIR / "config.json").read_text())
    assert config["properties"]["TWOCAPTCHA_RETRY_COUNT"]["default"] == 0


# The executable resolves Chrome dependencies in its shebang before the JS
# can inspect TWOCAPTCHA_ENABLED. Keep installation outside the hook timeout.
def test_snapshot_hook_reports_skipped_when_disabled(ensure_chrome_test_prereqs):
    env = os.environ.copy()
    env["TWOCAPTCHA_ENABLED"] = "false"

    result = subprocess.run(
        [str(SNAPSHOT_HOOK), "--url=https://example.com"],
        env=env,
        timeout=30,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    records = parse_jsonl_records(result.stdout)
    archive_result = next(
        record for record in records if record.get("type") == "ArchiveResult"
    )
    assert archive_result["status"] == "skipped", archive_result
    assert archive_result["output_str"] == "TWOCAPTCHA_ENABLED=False", archive_result


def test_snapshot_hook_reports_skipped_when_api_key_missing(ensure_chrome_test_prereqs):
    env = os.environ.copy()
    env["TWOCAPTCHA_ENABLED"] = "true"
    env.pop("TWOCAPTCHA_API_KEY", None)
    env.pop("API_KEY_2CAPTCHA", None)

    result = subprocess.run(
        [str(SNAPSHOT_HOOK), "--url=https://example.com"],
        env=env,
        timeout=30,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    records = parse_jsonl_records(result.stdout)
    archive_result = next(
        record for record in records if record.get("type") == "ArchiveResult"
    )
    assert archive_result["status"] == "skipped", archive_result
    assert archive_result["output_str"] == "TWOCAPTCHA_API_KEY=None", archive_result


def test_missing_key_leaves_cached_extension_out_of_browser(
    tmp_path,
    ensure_chrome_test_prereqs,
):
    env = setup_test_env(tmp_path)
    for key in ("TWOCAPTCHA_API_KEY", "API_KEY_2CAPTCHA", "CAPTCHA2_API_KEY"):
        env.pop(key, None)
    env.update(
        PLUGINS="chrome,twocaptcha",
        TWOCAPTCHA_ENABLED="true",
        CHROME_CDP_URL="",
    )
    install_twocaptcha_extension(env)
    cache = Path(env["CHROMEWEBSTORE_EXTENSIONS_DIR"]) / "twocaptcha.extension.json"
    original = cache.read_bytes()
    crawl = Path(env["CRAWL_DIR"])
    result = subprocess.run(
        [str(PLUGIN_DIR / "on_CrawlSetup__80_twocaptcha_prepare.py")],
        cwd=crawl,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    # A skipped snapshot hook cannot undo document-start content scripts.
    # Check the actual browser launch, including the first-run options page.
    directory = crawl / "chrome"
    process, endpoint = launch_chrome(env, directory, "no-key")
    try:
        extensions = json.loads((directory / "browser.json").read_text())["extensions"]
        assert all(e["name"] != EXTENSION_NAME for e in extensions)
        assert not any(
            t["url"].endswith("/options/options.html")
            for t in fetch_devtools_targets(endpoint)
        )
        assert cache.read_bytes() == original
    finally:
        kill_chrome(process, directory)


def test_first_run_options_cleanup_on_reused_browser(
    tmp_path,
    ensure_chrome_test_prereqs,
):
    env = setup_test_env(tmp_path)
    env.pop("TWOCAPTCHA_API_KEY", None)
    env.pop("API_KEY_2CAPTCHA", None)
    env.update(TWOCAPTCHA_ENABLED="true", CHROME_CDP_URL="", TMP_DIR=str(tmp_path))
    owner_dir = tmp_path / "owner" / "chrome"
    owner, cdp = launch_chrome(env, owner_dir, "owner")
    try:
        install_twocaptcha_extension(env)
        # The same settings URL can belong to a user or to onInstalled.
        # Open it between crawls so the next setup must preserve its target.
        user_tab = None
        for name in ("first", "second"):
            directory = tmp_path / name / "chrome"
            attached = env | {
                "CHROME_CDP_URL": cdp,
                "CHROME_KEEPALIVE": "true",
                "CHROME_IS_LOCAL": "false",
                "PERSONAS_DIR": str(tmp_path / name / "personas"),
            }
            process, endpoint = launch_chrome(attached, directory, name)
            try:
                assert endpoint == cdp
                extensions = wait_for_extensions_metadata(directory, timeout_seconds=10)
                extension = next(e for e in extensions if e["name"] == EXTENSION_NAME)
                url = f"chrome-extension://{extension['id']}/options/options.html"
                result = subprocess.run(
                    [str(CONFIG_SCRIPT), "--url=https://archivebox.io/"],
                    cwd=directory,
                    env=attached,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                assert result.returncode == 10, result.stderr
                pages = [
                    t["id"] for t in fetch_devtools_targets(cdp) if t["url"] == url
                ]
                if user_tab is None:
                    assert "Closed first-run options tab" in result.stderr
                    assert pages == []
                    user_tab = create_target_via_cdp(cdp, url)["id"]
                else:
                    assert pages == [user_tab]
            finally:
                kill_chrome(process, directory)
    finally:
        kill_chrome(owner, owner_dir)


class _TwoCaptchaRuntime:
    """Integration tests for twocaptcha plugin."""

    pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")

    @pytest.fixture(autouse=True)
    def setup(self):
        self.api_key = os.environ.get("TWOCAPTCHA_API_KEY") or os.environ.get(
            "API_KEY_2CAPTCHA",
        )
        assert self.api_key, (
            "TWOCAPTCHA_API_KEY or API_KEY_2CAPTCHA must be set in shell env"
        )
