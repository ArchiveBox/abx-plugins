# ci-runner: hosted-linux
# ci-workers: 1
# Compose changes host routes on teardown. A second proof in the same VM
# can lose its browser navigation or compete for the verifier's CPU budget.
"""Check Chrome and verifier memory under real proof load."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import psutil
import pytest

from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    chrome_session,
    resolve_node_with_abxpkg,
)
from abx_plugins.plugins.tlsnotary.tests.test_capacity_outcomes import _prepare
from abx_plugins.plugins.tlsnotary.tests.test_navigation_headers import (
    CHECK_CAPTURE,
    PLUGIN_DIR,
    PUBLIC_PROOF_URL,
    SNAPSHOT_HOOK,
    verifier as verifier,
)

pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")


@pytest.mark.parametrize(
    ("url", "verifier"),
    [
        (PUBLIC_PROOF_URL, None),
        (
            "https://www.rfc-editor.org/rfc/rfc7541.txt",
            {"TLSNOTARY_MAX_RECV_BYTES": "24576"},
        ),
        # At this size a burst of proof messages used to exhaust the
        # verifier's mux streams before the gateway paced delivery.
        ("https://www.rfc-editor.org/rfc/rfc9001.txt", None),
        ("https://www.rfc-editor.org/rfc/rfc4120.html", None),
    ],
    indirect=["verifier"],
)
def test_real_proof_fits_between_admission_and_stop_reserves(tmp_path, verifier, url):
    _check_proof_memory(tmp_path, verifier, url)


def _check_proof_memory(tmp_path, verifier, url, *, timeout=90):
    """A proof that is admitted must be able to finish above its stop reserve.

    Otherwise a host with just enough admission headroom spends minutes in MPC
    and is then stopped for low memory with no proof. Measure a real proof's
    memory growth across Chrome's process tree (resident set, an upper bound)
    against the hook's own reserves, read from the module the hook uses.
    """
    reserves = json.loads(
        subprocess.check_output(
            [
                resolve_node_with_abxpkg(os.environ.copy()),
                "-e",
                "const m = require(process.argv[1]); console.log(JSON.stringify({"
                "start: m.PROOF_START_HEADROOM_BYTES, stop: m.PROOF_STOP_HEADROOM_BYTES,"
                "ram: m.memoryHeadroomBytes({includeSwap: false})}))",
                str(PLUGIN_DIR / "hub" / "memory.cjs"),
            ],
            text=True,
            timeout=30,
        ),
    )
    assert reserves["ram"] > 0, reserves

    with chrome_session(
        tmp_path,
        test_url=url,
        timeout=45,
        env_overrides={
            **verifier,
            "TLSNOTARY_ENABLED": "true",
            "TLSNOTARY_TIMEOUT": str(timeout),
        },
        crawl_setup=_prepare,
    ) as (_process, chrome_pid, _chrome_dir, env):
        output = Path(env["SNAP_DIR"]) / "tlsnotary"
        output.mkdir(exist_ok=True)

        def resident_bytes() -> int:
            total = 0
            root = psutil.Process(chrome_pid)
            for process in (root, *root.children(recursive=True)):
                try:
                    total += process.memory_info().rss
                except psutil.Error:
                    pass
            return total

        baseline = resident_bytes()
        peak = baseline
        finished = threading.Event()

        def sample() -> None:
            nonlocal peak
            while not finished.is_set():
                peak = max(peak, resident_bytes())
                time.sleep(0.05)

        sampler = threading.Thread(target=sample)
        sampler.start()
        try:
            result = subprocess.run(
                [str(SNAPSHOT_HOOK), f"--url={url}", "--snapshot-id=test-snapshot"],
                cwd=output,
                env=env,
                capture_output=True,
                text=True,
                # Let the hook finish its own cleanup and report the failure.
                timeout=timeout + 10,
                check=False,
            )
        finally:
            finished.set()
            sampler.join()
        print(result.stdout, result.stderr, f"growth={peak - baseline}", reserves)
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
        assert (output / "receipt.json").is_file()
        if url.endswith("rfc7541.txt"):
            assert 16384 < (output / "response.http").stat().st_size <= 24576
        if url.endswith("rfc9001.txt"):
            assert 32768 < (output / "response.http").stat().st_size <= 40960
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
        if url.endswith("rfc4120.html"):
            assert 81920 < (output / "response.http").stat().st_size <= 294912
        if url.endswith("genindex-all.html"):
            # Count the compressed body after HTTP chunk decoding. Neither
            # headers nor a large inflated document can meet the target.
            # Node 22 writes a TAP header before the receipt. Require exactly
            # one result, independent of the test reporter's other output.
            (proof,) = (
                json.loads(line)
                for line in checked.stdout.splitlines()
                if line.startswith("{")
            )
            assert proof["encoding"] == "gzip"
            assert proof["encoded_body_bytes"] >= 250 * 1024
            assert proof["decoded_body_bytes"] > proof["encoded_body_bytes"]
            assert proof["response_bytes"] <= 294912
            assert proof["tamper_checks"] == 5
            print("Verified TLSNotary receipt", proof)
        assert peak - baseline > 0
        assert peak - baseline + reserves["stop"] <= reserves["start"], (
            peak - baseline,
            reserves,
        )
