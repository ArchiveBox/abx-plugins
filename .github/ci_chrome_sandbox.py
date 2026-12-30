"""Find the sandbox shipped with the Chrome installed for this CI job."""

import argparse
import json
import os
import shlex
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import abx_plugins


def sandbox_for_browser(browser: Path) -> Path:
    browser = browser.resolve(strict=True)
    # abxpkg's Puppeteer provider uses an exec launcher on Linux, whereas
    # Playwright uses a symlink. Path.resolve() only follows the latter.
    with browser.open("rb") as executable:
        launcher = executable.read(4096)
    if launcher.startswith(b"#!/bin/sh\nexec "):
        command = shlex.split(launcher.decode().splitlines()[1])
        assert len(command) == 3 and command[0] == "exec" and command[2] == "$@", (
            browser
        )
        browser = Path(command[1]).resolve(strict=True)
    helper = browser.with_name("chrome_sandbox")
    assert helper.is_file(), helper
    return helper


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true")
    parser.add_argument("--check-launch", action="store_true")
    args = parser.parse_args()
    config = Path(abx_plugins.__file__).parent / "plugins/chrome/config.json"
    env = json.loads(
        subprocess.check_output(
            [
                "abxpkg",
                "env",
                "--install",
                "--json",
                f"--deps-from={config}:required_binaries",
                "browsers",
            ],
            text=True,
        ),
    )
    browser = Path(env["CHROME_BINARY"])
    helper = sandbox_for_browser(browser)
    print(helper)
    if args.install or args.check_launch:
        # Chromium only honors CHROME_DEVEL_SANDBOX when the current user owns
        # the executable. The runner image's system Chromium looks beside the
        # executable for chrome-sandbox (with a hyphen) before checking the env.
        target = Path("/usr/local/sbin/archivebox-chrome-sandbox")
        if helper.with_name("chrome").stat().st_uid != os.getuid():
            target = helper.with_name("chrome-sandbox")
        subprocess.run(
            [
                "sudo",
                "install",
                "-o",
                "root",
                "-g",
                "root",
                "-m",
                "4755",
                helper,
                target,
            ],
            check=True,
        )
        # Each job still needs its own matching root-owned setuid helper.
        assert target.stat().st_uid == 0 and target.stat().st_mode & 0o4000, target
        api = subprocess.check_output([target, "--get-api"], timeout=10)
        assert int(api.strip()) > 0, api
        with Path(os.environ["GITHUB_ENV"]).open("a") as output:
            print(f"CHROME_DEVEL_SANDBOX={target}", file=output)

    if args.check_launch:
        # Verify the sandbox inside the renderer. A successful blank page
        # alone does not rule out an unsandboxed launch.
        with TemporaryDirectory() as profile:
            result = subprocess.run(
                [
                    # Hosted workers lack a desktop session. Give the probe a
                    # private bus and keep first-run services off the critical
                    # path for loading the sandbox status page.
                    "dbus-run-session",
                    "--",
                    browser,
                    "--headless",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-networking",
                    "--disable-component-update",
                    f"--user-data-dir={profile}",
                    "--allow-chrome-scheme-url",
                    "--dump-dom",
                    "chrome://sandbox",
                ],
                env={**os.environ, "CHROME_DEVEL_SANDBOX": str(target)},
                stdout=subprocess.PIPE,
                text=True,
                timeout=30,
                check=True,
            )
            assert "You are adequately sandboxed." in result.stdout, result.stdout
