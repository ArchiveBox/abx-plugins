# ci-runner: hosted-linux
# ci-workers: 1
# Compose changes host routes on teardown. A second proof in the same VM
# can lose its browser navigation or compete for the verifier's CPU budget.
"""Expected verifier limits must not turn an otherwise usable capture into failure."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import install_required_binary_from_config
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    chrome_session,
    resolve_node_with_abxpkg,
)
from abx_plugins.plugins.tlsnotary.tests.test_navigation_headers import (
    PLUGIN_DIR,
    PREPARE_HOOK,
    SNAPSHOT_HOOK,
    _inspect_browser,
    verifier as verifier,
)

pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")


def _prepare(env: dict[str, str], _chrome_dir: Path) -> None:
    install_required_binary_from_config(PLUGIN_DIR, "tlsnotary", env=env)
    prepared = subprocess.run(
        [str(PREPARE_HOOK)],
        cwd=env["CRAWL_DIR"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert prepared.returncode == 0, prepared.stderr


@pytest.fixture
def unavailable_gateway(tmp_path, request, pnpm_binary):
    """Use the shipped gateway and real refused sockets, never a substitute server."""
    env = os.environ.copy()
    node = Path(resolve_node_with_abxpkg(env))
    env["PATH"] = f"{node.parent}{os.pathsep}{env.get('PATH', '')}"
    server_dir = tmp_path / "gateway"
    server_dir.mkdir()
    for name in ("server.mjs", "memory.cjs", "package.json", "pnpm-lock.yaml"):
        shutil.copy2(PLUGIN_DIR / "hub" / name, server_dir / name)
    (server_dir / "web").mkdir()
    shutil.copy2(PLUGIN_DIR / "hub/web/verify.mjs", server_dir / "web")
    installed = subprocess.run(
        [str(pnpm_binary), "install", "--prod", "--frozen-lockfile"],
        cwd=server_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert installed.returncode == 0, installed.stdout + installed.stderr
    key = tmp_path / "signing.pem"
    subprocess.run(
        ["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(key)],
        check=True,
        capture_output=True,
        timeout=10,
    )
    with socket.socket() as backend:
        # A bound but non-listening socket exercises the OS refusal/timeout path
        # without borrowing another process's port or emulating the verifier.
        backend.bind(("127.0.0.1", 0))
        backend_port = backend.getsockname()[1]
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        env = {
            **env,
            "SIGNING_KEY": str(key),
            "PORT": str(port),
            "WEBHOOK_PORT": "0",
            "VERIFIER_URL": f"ws://127.0.0.1:{backend_port}",
            "TLSNOTARY_MIN_AVAILABLE_MEMORY_MB": (
                "1048576" if request.param == "memory" else "512"
            ),
        }
        with (tmp_path / "gateway.log").open("w+") as log:
            gateway = subprocess.Popen(
                [str(node), str(server_dir / "server.mjs")],
                env=env,
                stdout=log,
                stderr=log,
            )
            try:
                url = f"http://127.0.0.1:{port}"
                deadline = time.monotonic() + 5
                while True:
                    assert gateway.poll() is None
                    try:
                        with urllib.request.urlopen(
                            url + "/health",
                            timeout=1,
                        ) as response:
                            assert json.load(response) == {"ok": True, "active": 0}
                        break
                    except urllib.error.URLError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.05)
                if request.param == "offline":
                    url = f"http://127.0.0.1:{backend_port}"
                yield {"TLSNOTARY_VERIFIER_URL": url}
            finally:
                gateway.terminate()
                gateway.wait(timeout=10)
                log.seek(0)
                print(log.read())


@pytest.mark.parametrize(
    ("unavailable_gateway", "reason"),
    [
        ("memory", "low on memory"),
        ("offline", "unavailable"),
        ("backend_refused", "could not connect to the verifier"),
    ],
    indirect=["unavailable_gateway"],
)
def test_real_hook_reports_expected_verifier_absence(
    tmp_path,
    unavailable_gateway,
    reason,
):
    url = "https://archivebox.io/tests/"
    with chrome_session(
        tmp_path,
        test_url=url,
        timeout=45,
        env_overrides={
            **unavailable_gateway,
            "TLSNOTARY_ENABLED": "true",
            "TLSNOTARY_TIMEOUT": "30",
        },
        crawl_setup=_prepare,
    ) as (_process, _pid, snapshot_chrome_dir, env):
        output = Path(env["SNAP_DIR"]) / "tlsnotary"
        output.mkdir(exist_ok=True)
        # A failed attempt must not destroy a previously saved proof on rerun.
        previous = output / "previous-proof.txt"
        previous.write_text("previous capture remains available")
        result = subprocess.run(
            [str(SNAPSHOT_HOOK), f"--url={url}", "--snapshot-id=test-snapshot"],
            cwd=output,
            env=env,
            capture_output=True,
            text=True,
            timeout=40,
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
        assert result.returncode == 0, result.stdout + result.stderr
        assert len(records) == 1, records
        assert records[0]["type"] == "ArchiveResult"
        assert records[0]["status"] == "noresults", records
        assert reason in records[0]["output_str"]
        assert "WARNING" in result.stderr
        assert reason in result.stderr
        assert previous.read_text() == "previous capture remains available"
        assert not (output / "receipt.json").exists()
        assert not (output / "response.http").exists()
        assert not (Path(env["CRAWL_DIR"]) / "tlsnotary/capture.lock").exists()
        state = _inspect_browser(
            env,
            (snapshot_chrome_dir / "cdp_url.txt").read_text().strip(),
        )
        assert state["extensionIds"] == [], state
        assert state["extensionTargets"] == [], state
        assert state["pageUrls"].count(url) == 1, state
        assert all(
            not page.startswith("chrome-extension://") for page in state["pageUrls"]
        ), state


@pytest.mark.parametrize(
    ("setting", "limit", "direction", "effective", "rfc", "verifier"),
    [
        ("TLSNOTARY_MAX_RECV_BYTES", 1024, "response", 1024, "8441.txt", None),
        ("TLSNOTARY_MAX_SENT_BYTES", 512, "request", 512, "8441.txt", None),
        # A long request used to reach MPC and fail opening a mux stream.
        pytest.param(
            "TLSNOTARY_MAX_SENT_BYTES",
            4096,
            "request",
            2560,
            "9052.txt?" + "a" * 2500,
            None,
            id="long-query",
        ),
        # The former client default stalled on RFC 9112. The gateway must
        # lower it before registration and the hook must report the actual cap.
        (
            "TLSNOTARY_MAX_RECV_BYTES",
            131072,
            "response",
            40960,
            "9112.html",
            {"TLSNOTARY_MAX_RECV_BYTES": "40960"},
        ),
        # Both documents exceed the default even after gzip. RFC 5661
        # previously reached the capture deadline during the proof.
        ("TLSNOTARY_MAX_RECV_BYTES", 294912, "response", 294912, "5661.txt", None),
        ("TLSNOTARY_MAX_RECV_BYTES", 294912, "response", 294912, "8881.txt", None),
    ],
    indirect=["verifier"],
)
def test_real_hook_reports_explicit_transcript_size_limit(
    tmp_path,
    verifier,
    setting,
    limit,
    direction,
    effective,
    rfc,
):
    # WHY: exercise the real TLS record-layer refusal, including Chrome's
    # request headers, instead of treating any crash or deadline as oversized.
    url = f"https://www.rfc-editor.org/rfc/rfc{rfc}"
    with chrome_session(
        tmp_path,
        test_url=url,
        timeout=45,
        env_overrides={
            **verifier,
            "TLSNOTARY_ENABLED": "true",
            "TLSNOTARY_TIMEOUT": "60",
            setting: str(limit),
        },
        crawl_setup=_prepare,
    ) as (_process, _pid, snapshot_chrome_dir, env):
        output = Path(env["SNAP_DIR"]) / "tlsnotary"
        output.mkdir(exist_ok=True)
        previous = output / "previous-proof.txt"
        previous.write_text("previous capture remains available")
        result = subprocess.run(
            [str(SNAPSHOT_HOOK), f"--url={url}", "--snapshot-id=test-snapshot"],
            cwd=output,
            env=env,
            capture_output=True,
            text=True,
            timeout=70,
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
        assert result.returncode == 0, result.stdout + result.stderr
        assert len(records) == 1, records
        assert records[0]["type"] == "ArchiveResult"
        assert records[0]["status"] == "noresults", records
        expected = (
            f"{direction} exceeds the configured size limit ({setting}={effective})"
        )
        assert expected in records[0]["output_str"], records
        assert "WARNING" in result.stderr
        assert expected in result.stderr
        assert previous.read_text() == "previous capture remains available"
        assert not (output / "receipt.json").exists()
        assert not (output / "response.http").exists()
        assert not (Path(env["CRAWL_DIR"]) / "tlsnotary/capture.lock").exists()
        state = _inspect_browser(
            env,
            (snapshot_chrome_dir / "cdp_url.txt").read_text().strip(),
        )
        assert state["extensionIds"] == [], state
        assert state["extensionTargets"] == [], state
        assert state["pageUrls"].count(url) == 1, state
        assert all(
            not page.startswith("chrome-extension://") for page in state["pageUrls"]
        ), state
