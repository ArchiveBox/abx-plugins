"""A timed-out real browser installer must not survive its owning bootstrap."""

import json
import signal
import subprocess
import tempfile
import threading
from pathlib import Path

import psutil
import pytest

from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    CHROME_PLUGIN_DIR,
    _run_chrome_required_binary_env,
    get_test_env,
)
from abx_plugins.plugins.base.utils import load_required_binary_from_config


def test_chrome_bootstrap_timeout_reaps_real_browser_installer(
    request,
    ensure_chrome_test_prereqs,
):
    env = get_test_env()
    shared_lib_dir = Path(env["ABXPKG_LIB_DIR"])
    # A provider-specific browser cache still publishes its executable shim
    # under the shared library root. Isolate that root too, or deleting this
    # test's cache leaves subsequent browser tests with a dangling executable.
    isolated_lib = tempfile.TemporaryDirectory(
        prefix="bootstrap-timeout-lib-",
        dir=shared_lib_dir.parent,
    )
    request.addfinalizer(isolated_lib.cleanup)
    env["ABXPKG_LIB_DIR"] = isolated_lib.name
    puppeteer_root = tempfile.TemporaryDirectory(
        prefix="bootstrap-timeout-test-",
        dir=isolated_lib.name,
    )
    request.addfinalizer(puppeteer_root.cleanup)
    shared_browser = Path(ensure_chrome_test_prereqs).resolve(strict=True)
    shared_shim = shared_lib_dir / "env" / "bin" / "chromium"
    assert shared_shim.resolve(strict=True) == shared_browser
    assert shared_shim.is_file() and shared_shim.stat().st_mode & 0o111
    shared_stat = shared_browser.stat()
    shared_version = subprocess.run(
        [str(shared_browser), "--version"],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout
    env.update(
        {
            "CHROME_BINARY": "chromium",
            "ABXPKG_PUPPETEER_ROOT": puppeteer_root.name,
        },
    )
    # The timed run must reach the browser installer. First provision a real
    # isolated browser cache so pnpm and APT setup happen before the 20s oracle.
    # Reuse the workflow's verified ZIP for setup. The live screenshot test
    # covers a cold download, and the timed reinstall still runs Puppeteer.
    if archive_path := env.get("CHROME_VENDOR_ARCHIVE"):
        archive = Path(archive_path)
        cache = Path(puppeteer_root.name) / "cache" / "chrome"
        cache.mkdir(parents=True)
        (cache / archive.name).hardlink_to(archive)
    setup = _run_chrome_required_binary_env(env)
    assert setup.returncode == 0, setup.stderr or setup.stdout
    browser = load_required_binary_from_config(
        "chromium",
        CHROME_PLUGIN_DIR / "config.json",
        global_config=env,
        environ=env,
        install=True,
    )
    installed_path = Path(browser.loaded_abspath).resolve(strict=True)
    assert installed_path.is_relative_to(Path(puppeteer_root.name).resolve())
    assert installed_path != shared_browser
    assert installed_path.exists()
    assert shared_shim.resolve(strict=True) == shared_browser
    assert shared_shim.is_file() and shared_shim.stat().st_mode & 0o111
    # Exercise the provider's uninstall path; leave its CLI and system
    # prerequisites ready for the timed real reinstall below.
    browser.uninstall(binproviders=["puppeteer"])
    assert not installed_path.exists()
    assert shared_browser.exists()
    assert (
        shared_browser.stat().st_dev,
        shared_browser.stat().st_ino,
        shared_browser.stat().st_size,
        shared_browser.stat().st_mtime_ns,
    ) == (
        shared_stat.st_dev,
        shared_stat.st_ino,
        shared_stat.st_size,
        shared_stat.st_mtime_ns,
    )
    assert (
        subprocess.run(
            [str(shared_browser), "--version"],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        ).stdout
        == shared_version
    )

    # The initial install already validated OS dependencies. APT may retain
    # old origin timestamps even after a refresh, so a second preflight can
    # consume the deadline before the Puppeteer process this test must stop.
    reinstall_config = Path(isolated_lib.name) / "reinstall-config.json"
    config = json.loads((CHROME_PLUGIN_DIR / "config.json").read_text())
    chromium = next(
        binary
        for binary in config["required_binaries"]
        if binary["name"] == "{CHROME_BINARY}"
    )
    chromium["overrides"]["puppeteer"]["install_args"].remove("--install-deps")
    reinstall_config.write_text(json.dumps(config))

    finished = threading.Event()
    stopped = threading.Event()
    installers = []
    monitor_errors = []

    def signal_process(process, signum):
        try:
            process.send_signal(signum)
        except psutil.AccessDenied:
            subprocess.run(
                ["sudo", "-n", "--", "kill", f"-{signum}", str(process.pid)],
                check=True,
                capture_output=True,
                timeout=5,
            )

    def stop_installer():
        try:
            parent = psutil.Process()
            while not finished.wait(0.02):
                for process in parent.children(recursive=True):
                    try:
                        command = process.cmdline()
                        # Node 24 names its main thread "MainThread" on Linux.
                        # Match the executable argument, not that mutable name.
                        if (
                            command
                            and Path(command[0]).name == "node"
                            and "install" in command
                            and any(arg.startswith("chrome@") for arg in command)
                            and any("puppeteer" in arg for arg in command)
                        ):
                            installers.extend(
                                [process, *process.children(recursive=True)],
                            )
                            signal_process(process, signal.SIGSTOP)
                            stopped.set()
                            return
                    except (
                        psutil.NoSuchProcess,
                        psutil.ZombieProcess,
                        psutil.AccessDenied,
                    ):
                        continue
        except BaseException as error:
            monitor_errors.append(error)

    monitor = threading.Thread(target=stop_installer)
    monitor.start()
    try:
        with pytest.raises(subprocess.TimeoutExpired) as timeout:
            result = _run_chrome_required_binary_env(
                env,
                timeout=20,
                config_path=reinstall_config,
            )
            pytest.fail(f"Installer returned {result.returncode}: {result.stderr}")
        assert not monitor_errors, monitor_errors
        assert stopped.is_set(), (
            "The real Puppeteer installer did not start\n"
            f"stdout={timeout.value.stdout}\nstderr={timeout.value.stderr}"
        )
        assert "Installing chromium via puppeteer" in str(timeout.value.stderr)
        assert installers
        _, alive = psutil.wait_procs(installers, timeout=5)
        assert not alive, (
            f"Browser installers survived bootstrap timeout: {[process.pid for process in alive]}"
        )
    finally:
        finished.set()
        monitor.join(timeout=5)
        for process in reversed(installers):
            try:
                signal_process(process, signal.SIGKILL)
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                pass
        psutil.wait_procs(installers, timeout=5)
    assert shared_shim.resolve(strict=True) == shared_browser
    assert shared_shim.is_file() and shared_shim.stat().st_mode & 0o111
    assert (
        shared_browser.stat().st_dev,
        shared_browser.stat().st_ino,
        shared_browser.stat().st_size,
        shared_browser.stat().st_mtime_ns,
    ) == (
        shared_stat.st_dev,
        shared_stat.st_ino,
        shared_stat.st_size,
        shared_stat.st_mtime_ns,
    )
