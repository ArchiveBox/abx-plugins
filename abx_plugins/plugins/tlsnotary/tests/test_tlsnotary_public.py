# ci-environment: provider-public
# ci-runner: hosted-linux
"""Measure the deployed service with the prover and verifier on separate hosts."""

import json
import os
import subprocess

import pytest

from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    resolve_node_with_abxpkg,
)
from abx_plugins.plugins.tlsnotary.tests.test_capacity_outcomes import (
    PLUGIN_DIR,
    _check_proof_memory,
)


@pytest.mark.usefixtures("ensure_chrome_test_prereqs")
def test_public_verifier_authenticates_250_kib_compressed(tmp_path):
    # Running both MPC peers on a shared CI CPU measures contention instead
    # of public service capacity. Use the shipped endpoint and signing key.
    config = json.loads((PLUGIN_DIR / "config.json").read_text())
    key = subprocess.check_output(
        [
            resolve_node_with_abxpkg(os.environ.copy()),
            "--input-type=module",
            "-e",
            "import { TRUSTED_PUBLIC_KEY } from './hub/web/verify.mjs'; console.log(TRUSTED_PUBLIC_KEY)",
        ],
        cwd=PLUGIN_DIR,
        text=True,
        timeout=10,
    ).strip()
    assert key
    verifier = {
        "TLSNOTARY_VERIFIER_URL": config["properties"]["TLSNOTARY_VERIFIER_URL"][
            "default"
        ],
        "TLSNOTARY_TRUSTED_KEY": key,
    }
    _check_proof_memory(
        tmp_path,
        verifier,
        "https://docs.python.org/3.14/genindex-all.html",
        # A hosted ARM runner needed 96s for the proof alone. Exercise the
        # shipped deadline here, leaving the local verifier tests at 90s.
        timeout=config["properties"]["TLSNOTARY_TIMEOUT"]["default"],
    )
