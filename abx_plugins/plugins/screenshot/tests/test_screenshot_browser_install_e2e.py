"""Live end-to-end tests for declarative browser installation."""

import json
import os
import platform
import shutil
import signal
import subprocess
from pathlib import Path


from abx_plugins.plugins.base.testing import (
    parse_jsonl_output,
)
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    get_extensions_dir,
    install_chromium_with_abxpkg,
    kill_chromium_session,
    launch_chromium_session,
    launch_snapshot_tab,
)


SCREENSHOT_PLUGIN_DIR = Path(__file__).resolve().parent.parent
CHROME_PLUGIN_DIR = SCREENSHOT_PLUGIN_DIR.parent / "chrome"
SCREENSHOT_HOOK = next(SCREENSHOT_PLUGIN_DIR.glob("on_Snapshot__*_screenshot.*"))
CHROME_NAVIGATE_HOOK = CHROME_PLUGIN_DIR / "on_Snapshot__30_chrome_navigate.js"


def _machine_type() -> str:
    machine = platform.machine().lower()
    system = platform.system().lower()
    if machine in ("arm64", "aarch64"):
        machine = "arm64"
    elif machine in ("x86_64", "amd64"):
        machine = "x86_64"
    return f"{machine}-{system}"


def _run_hook(
    hook: Path,
    env: dict[str, str],
    cwd: Path,
    *args: str,
    timeout: int = 300,
) -> tuple[int, str, str]:
    result = subprocess.run(
        [str(hook), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    return result.returncode, result.stdout, result.stderr


def test_live_install_and_screenshot_extraction_uses_declared_browser_providers(
    tmp_path: Path,
    chrome_test_url: str,
    ensure_chrome_test_prereqs,
):
    browser_name = "chromium"
    machine_type = _machine_type()
    crawl_id = f"browser-install-{browser_name}"
    snapshot_id = f"browser-install-{browser_name}"
    root_dir = tmp_path / browser_name
    crawl_dir = root_dir / "crawl" / crawl_id
    snapshot_dir = root_dir / "snap" / snapshot_id
    chrome_dir = crawl_dir / "chrome"
    snapshot_chrome_dir = snapshot_dir / "chrome"
    screenshot_dir = snapshot_dir / "screenshot"
    lib_dir = root_dir / "lib" / machine_type
    personas_dir = root_dir / "personas"

    chrome_dir.mkdir(parents=True, exist_ok=True)
    snapshot_chrome_dir.mkdir(parents=True, exist_ok=True)
    screenshot_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env.pop("CHROME_BINARY", None)
    env.pop("CHROME_BINPROVIDERS", None)
    # A real browser is already on PATH, outside this installation root.
    # Select the managed provider explicitly to test isolation from this browser.
    host_browser = Path(str(ensure_chrome_test_prereqs))
    env["PATH"] = f"{host_browser.parent}{os.pathsep}{env['PATH']}"
    host_on_path = shutil.which(browser_name, path=env["PATH"])
    assert host_on_path is not None
    assert Path(host_on_path).samefile(host_browser)
    env.update(
        {
            "CHROME_HEADLESS": "true",
            "CHROME_KEEPALIVE": "false",
            "CRAWL_DIR": str(crawl_dir),
            "SNAP_DIR": str(snapshot_dir),
            "PERSONAS_DIR": str(personas_dir),
            "ABXPKG_LIB_DIR": str(lib_dir),
            "MACHINE_TYPE": machine_type,
        },
    )
    if os.name == "posix" and os.geteuid() == 0:
        env["CHROME_SANDBOX"] = "false"

    config = json.loads((CHROME_PLUGIN_DIR / "config.json").read_text())
    browser = next(
        binary
        for binary in config["required_binaries"]
        if binary["name"] == "{CHROME_BINARY}"
    )
    assert "puppeteer" in browser["binproviders"].split(",")
    browser["binproviders"] = "puppeteer"
    config_path = tmp_path / "chrome.json"
    config_path.write_text(json.dumps(config))
    resolved_browser = install_chromium_with_abxpkg(
        env,
        timeout=600,
        config_path=config_path,
    )
    extensions_dir = Path(get_extensions_dir(env=env))
    extensions_dir.mkdir(parents=True, exist_ok=True)
    env["CHROMEWEBSTORE_EXTENSIONS_DIR"] = str(extensions_dir)
    env["CHROME_KEEPALIVE"] = "false"
    installed_browser = Path(env["CHROME_BINARY"]).resolve()
    assert installed_browser.exists(), env["CHROME_BINARY"]
    assert installed_browser.samefile(resolved_browser)
    assert installed_browser.is_relative_to(lib_dir), (
        "Managed browser selection must not reuse a host-image executable",
        installed_browser,
    )
    chrome_launch_process = None
    tab_process = None
    try:
        chrome_launch_process, _ = launch_chromium_session(
            env,
            chrome_dir,
            crawl_id,
            timeout=90,
        )

        tab_process = launch_snapshot_tab(
            snapshot_chrome_dir=snapshot_chrome_dir,
            tab_env=env,
            test_url=chrome_test_url,
            snapshot_id=snapshot_id,
            crawl_id=crawl_id,
            timeout=90,
        )

        navigate_result = subprocess.run(
            [
                str(CHROME_NAVIGATE_HOOK),
                f"--url={chrome_test_url}",
                f"--snapshot-id={snapshot_id}",
            ],
            cwd=str(snapshot_chrome_dir),
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
        )
        assert navigate_result.returncode == 0, (
            f"navigation failed\nstdout:\n{navigate_result.stdout}\nstderr:\n{navigate_result.stderr}"
        )
        assert (snapshot_chrome_dir / "navigation.json").exists()

        screenshot_result = subprocess.run(
            [
                str(SCREENSHOT_HOOK),
                f"--url={chrome_test_url}",
                f"--snapshot-id={snapshot_id}",
            ],
            cwd=str(screenshot_dir),
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
        )
        assert screenshot_result.returncode == 0, (
            f"screenshot failed\nstdout:\n{screenshot_result.stdout}\nstderr:\n{screenshot_result.stderr}"
        )

        screenshot_record = parse_jsonl_output(screenshot_result.stdout)
        assert screenshot_record and screenshot_record["status"] == "succeeded"
        screenshot_file = screenshot_dir / "screenshot.png"
        assert screenshot_file.exists()
        assert screenshot_file.stat().st_size > 1000
        assert screenshot_file.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    finally:
        if tab_process is not None:
            try:
                if tab_process.poll() is None:
                    tab_process.send_signal(signal.SIGTERM)
                    tab_process.wait(timeout=10)
            finally:
                for attr in ("_stdout_handle", "_stderr_handle"):
                    handle = getattr(tab_process, attr, None)
                    if handle:
                        handle.close()
        if chrome_launch_process is not None:
            kill_chromium_session(chrome_launch_process, chrome_dir)
