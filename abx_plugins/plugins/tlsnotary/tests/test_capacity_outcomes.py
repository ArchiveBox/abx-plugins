# ci-runner: hosted-linux
"""Expected verifier limits must not turn an otherwise usable capture into failure."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import psutil
import pytest

from abx_plugins.plugins.base.testing import install_required_binary_from_config
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    chrome_session,
    resolve_node_with_abxpkg,
)
from abx_plugins.plugins.tlsnotary.tests.test_navigation_headers import (
    CHECK_CAPTURE,
    CHROME_UTILS,
    PLUGIN_DIR,
    PREPARE_HOOK,
    PUBLIC_PROOF_URL,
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
