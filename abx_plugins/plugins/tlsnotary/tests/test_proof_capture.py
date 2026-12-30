# ci-runner: hosted-linux
# ci-workers: 1
# Compose changes host routes on teardown. A second proof in the same VM
# can lose its browser navigation or compete for the verifier's CPU budget.
"""Verify receipts and proof completion with competing tabs."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    chrome_session,
)
from abx_plugins.plugins.tlsnotary.tests.test_capacity_outcomes import _prepare
from abx_plugins.plugins.tlsnotary.tests.test_navigation_headers import (
    CHECK_CAPTURE,
    CHROME_UTILS,
    SNAPSHOT_HOOK,
    verifier as verifier,
)

pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")


def test_real_hook_rejects_a_receipt_signed_by_an_untrusted_key(tmp_path, verifier):
    """Service availability does not relax cryptographic acceptance of a proof."""
    url = "https://archivebox.io/tests/"
    with chrome_session(
        tmp_path,
        test_url=url,
        timeout=45,
        env_overrides={
            **verifier,
            "TLSNOTARY_ENABLED": "true",
            "TLSNOTARY_TIMEOUT": "90",
        },
        crawl_setup=_prepare,
    ) as (_process, _pid, _chrome_dir, env):
        output = Path(env["SNAP_DIR"]) / "tlsnotary"
        output.mkdir(exist_ok=True)
        saved = {}
        for trusted in (True, False):
            proof_env = env.copy()
            if not trusted:
                # The bundled public service key is different from this fixture's
                # real signer. A valid proof from the wrong signer must fail.
                proof_env["TLSNOTARY_TRUSTED_KEY"] = ""
            result = subprocess.run(
                [str(SNAPSHOT_HOOK), f"--url={url}", "--snapshot-id=test-snapshot"],
                cwd=output,
                env=proof_env,
                capture_output=True,
                text=True,
                timeout=100,
                check=False,
            )
            print(result.stdout, result.stderr)
            ready, *records = (
                json.loads(line)
                for line in result.stdout.splitlines()
                if line.startswith("{")
            )
            assert ready == {
                "type": "Process",
                "status": "ready",
                "output_str": "tlsnotary capture started",
            }
            assert len(records) == 1, records
            if trusted:
                assert result.returncode == 0, result.stdout + result.stderr
                assert records[0]["status"] == "succeeded", records
                checked = subprocess.run(
                    [
                        env["NODE_BINARY"],
                        str(CHECK_CAPTURE),
                        str(output),
                        verifier["TLSNOTARY_TRUSTED_KEY"],
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                assert checked.returncode == 0, checked.stdout + checked.stderr
                saved = {
                    name: (output / name).read_bytes()
                    for name in ("receipt.json", "response.http")
                }
            else:
                assert result.returncode == 1, result.stdout + result.stderr
                assert records[0]["status"] == "failed", records
                assert "signature" in result.stderr.lower(), result.stderr
                assert {name: (output / name).read_bytes() for name in saved} == saved


def test_real_proof_succeeds_while_another_snapshot_tab_is_in_front(
    tmp_path,
    verifier,
):
    """A concurrent snapshot selecting its own tab must not stall the proof.

    In a crawl-shared browser, other snapshots' hooks (screencast, screenshot,
    SingleFile, ArchiveWeb.page) bring their tabs to the front. That hides the
    page this hook opens for the extension's ``window.tlsn`` API, and on a busy
    host that API is injected only after the page has loaded.
    """
    url = "https://archivebox.io/tests/"
    with chrome_session(
        tmp_path,
        test_url=url,
        timeout=45,
        env_overrides={
            **verifier,
            "TLSNOTARY_ENABLED": "true",
            "TLSNOTARY_TIMEOUT": "90",
        },
        crawl_setup=_prepare,
    ) as (_process, _pid, snapshot_chrome_dir, env):
        output = Path(env["SNAP_DIR"]) / "tlsnotary"
        output.mkdir(exist_ok=True)
        # Another snapshot's tab keeps re-selecting itself through its own real
        # CDP connection, as concurrent snapshots' hooks do in one crawl.
        other_snapshot = subprocess.Popen(
            [
                env["NODE_BINARY"],
                "-e",
                r"""
const chrome = require(process.argv[1]);
(async () => {
  const browser = await chrome.connectToBrowserEndpoint(
    chrome.resolvePuppeteerModule(), process.argv[2], {defaultViewport: null},
  );
  const page = await browser.newPage();
  await page.goto("data:text/html,<title>other snapshot</title>");
  // Shared-host CPU load: renderers of pages opened from now on run their main
  // thread slowed from their first instruction, as on a busy host.
  const root = await browser.target().createCDPSession();
  const connection = root.connection();
  root.on("Target.attachedToTarget", async ({sessionId, targetInfo}) => {
    const session = connection.session(sessionId);
    try {
      if (targetInfo.type === "page") {
        await session.send("Emulation.setCPUThrottlingRate", {rate: 100});
      }
    } finally {
      await session.send("Runtime.runIfWaitingForDebugger").catch(() => {});
    }
  });
  await root.send("Target.setAutoAttach", {
    autoAttach: true, waitForDebuggerOnStart: true, flatten: true,
  });
  console.log("ready");
  for (;;) {
    await page.bringToFront();
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
})().catch((error) => { console.error(error); process.exit(1); });
""",
                str(CHROME_UTILS),
                (snapshot_chrome_dir / "cdp_url.txt").read_text().strip(),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert other_snapshot.stdout is not None
            assert other_snapshot.stdout.readline().strip() == "ready"
            result = subprocess.run(
                [str(SNAPSHOT_HOOK), f"--url={url}", "--snapshot-id=test-snapshot"],
                cwd=output,
                env=env,
                capture_output=True,
                text=True,
                timeout=100,
                check=False,
            )
            assert other_snapshot.poll() is None, other_snapshot.stderr
        finally:
            other_snapshot.kill()
            other_snapshot.communicate(timeout=10)
        print(result.stdout, result.stderr)
        ready, *records = (
            json.loads(line)
            for line in result.stdout.splitlines()
            if line.startswith("{")
        )
        assert ready == {
            "type": "Process",
            "status": "ready",
            "output_str": "tlsnotary capture started",
        }
        assert result.returncode == 0, result.stdout + result.stderr
        assert [record["status"] for record in records] == ["succeeded"], records
        checked = subprocess.run(
            [
                env["NODE_BINARY"],
                str(CHECK_CAPTURE),
                str(output),
                verifier["TLSNOTARY_TRUSTED_KEY"],
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert checked.returncode == 0, checked.stdout + checked.stderr
