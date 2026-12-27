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
    if args.install:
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
        # Exercise the real sandbox before loading a persona or visiting a
        # provider so that native startup errors are visible in the setup log.
        with TemporaryDirectory() as profile:
            subprocess.run(
                [
                    # Hosted workers lack a desktop session. Give the probe a
                    # private bus and keep first-run services off the critical
                    # path for rendering the blank page with the real sandbox.
                    "dbus-run-session",
                    "--",
                    browser,
                    "--headless",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-background-networking",
                    "--disable-component-update",
                    f"--user-data-dir={profile}",
                    "--dump-dom",
                    "about:blank",
                ],
                env={**os.environ, "CHROME_DEVEL_SANDBOX": str(target)},
                timeout=30,
                check=True,
            )
        with Path(os.environ["GITHUB_ENV"]).open("a") as output:
            print(f"CHROME_DEVEL_SANDBOX={target}", file=output)
