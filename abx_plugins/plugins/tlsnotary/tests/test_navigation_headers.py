# ci-runner: hosted-linux
# Proof tests need Docker for the pinned amd64 verifier, isolated per test.
"""Real Chrome integration coverage for TLSNotary request-header capture."""

from __future__ import annotations

import base64
import http.client
import json
import os
import shutil
import signal
import subprocess
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from contextlib import ExitStack
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import install_required_binary_from_config
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    chrome_extension_install_env,
    chrome_session,
    kill_chromium_session,
    launch_chromium_session,
    resolve_node_with_abxpkg,
    setup_test_env,
)

PLUGIN_DIR = Path(__file__).resolve().parents[1]
CHROME_UTILS = PLUGIN_DIR.parent / "chrome" / "chrome_utils.js"
PREPARE_HOOK = PLUGIN_DIR / "on_CrawlSetup__80_tlsnotary_prepare.py"
SNAPSHOT_HOOK = PLUGIN_DIR / "on_Snapshot__31_tlsnotary.finite.bg.js"
CHECK_CAPTURE = PLUGIN_DIR / "tests" / "check_capture.mjs"
TARGET_URL = "https://docs.sweeting.me/s/cookie-dilemma"
# Lifecycle tests need a real TLS peer, not a third-party site's rate limit.
PUBLIC_PROOF_URL = "https://archivebox.io/tests/"
pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")
pytest_plugins = ["tests.test_archivewebpage_concurrent_collections"]

# Chrome's session fixture creates a new HOME for its profiles. Capture the
# caller's Docker config during collection so Compose keeps its registry login.
DOCKER_CONFIG_DIR = Path(
    os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker",
).absolute()


@pytest.fixture
def verifier(tmp_path, request):
    """Each proof owns the shipped gateway, real verifier, key and session state."""
    state = tmp_path / "tlsnotary"
    state.mkdir()
    signing_key = state / "signing.pem"
    subprocess.run(
        ["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(signing_key)],
        check=True,
        capture_output=True,
        timeout=10,
    )
    signing_key.chmod(0o600)
    public_key = base64.b64encode(
        subprocess.check_output(
            ["openssl", "pkey", "-in", str(signing_key), "-pubout", "-outform", "DER"],
            timeout=10,
        ),
    ).decode()
    verifier_image = os.environ.get("TLSNOTARY_TEST_VERIFIER_IMAGE")
    gateway_image = f"tlsnotary-gateway-test-{uuid.uuid4().hex}"
    empty_env = tmp_path / "compose.env"
    empty_env.touch()
    # Production disables Docker logs for private captures. These tests use
    # public pages and need verifier/control-channel failures in CI artifacts.
    logging_override = tmp_path / "compose.logging.json"
    logging_override.write_text(
        json.dumps(
            {
                "services": {
                    name: {
                        "logging": {"driver": "local"},
                        **(
                            {
                                # CI must test this checkout before its image is published.
                                "image": gateway_image,
                                "pull_policy": "build",
                                "build": {
                                    "context": str(PLUGIN_DIR / "hub"),
                                    "dockerfile": "Dockerfile",
                                },
                            }
                            if name == "gateway"
                            else {"image": gateway_image, "pull_policy": "never"}
                            if name == "signing-key"
                            else {"image": verifier_image, "pull_policy": "never"}
                            if verifier_image
                            else {}
                        ),
                    }
                    for name in ("verifier", "gateway", "signing-key")
                },
            },
        ),
    )
    # Tests can run concurrently without making the deployment port configurable.
    ports_override = tmp_path / "compose.ports.yml"
    ports_override.write_text(
        'services:\n  gateway:\n    ports: !override ["127.0.0.1::7047"]\n',
    )
    compose = [
        "docker",
        "compose",
        "--env-file",
        str(empty_env),
        "--project-name",
        f"tlsnotary-test-{uuid.uuid4().hex}",
        "--file",
        str(PLUGIN_DIR / "hub" / "docker-compose.yml"),
        "--file",
        str(logging_override),
        "--file",
        str(ports_override),
    ]
    env: dict[str, str] = {
        **os.environ,
        "HUB_DATA_DIR": str(tmp_path),
        "DOCKER_CONFIG": str(DOCKER_CONFIG_DIR),
        "TLSNOTARY_MIN_AVAILABLE_MEMORY_MB": "1024",
        "COMPOSE_PROFILES": "",
    }
    # Exercise the shipped default and explicit operator limits through Compose.
    env.pop("TLSNOTARY_MAX_SESSIONS", None)
    env.pop("TLSNOTARY_MAX_RECV_BYTES", None)
    env.pop("TLSNOTARY_MAX_SENT_BYTES", None)
    if isinstance(getattr(request, "param", None), dict):
        env.update(request.param)
    elif getattr(request, "param", None) is not None:
        env["TLSNOTARY_MAX_SESSIONS"] = str(request.param)
    try:
        started = subprocess.run(
            [*compose, "up", "--detach", "--build", "--wait", "verifier", "gateway"],
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert started.returncode == 0, started.stdout + started.stderr
        identity = json.loads(
            subprocess.check_output(
                [
                    *compose,
                    "exec",
                    "-T",
                    "gateway",
                    "node",
                    "-e",
                    "const s=require('node:fs').statSync('/data/signing.pem');"
                    "console.log(JSON.stringify([process.getuid(),process.getgid(),s.uid,s.gid,s.mode&0o777]))",
                ],
                env=env,
                text=True,
                timeout=10,
            ),
        )
        assert identity == [911, 911, 911, 911, 0o600]
        binding = subprocess.check_output(
            [*compose, "port", "gateway", "7047"],
            env=env,
            text=True,
            timeout=10,
        ).strip()
        url = f"http://{binding}"
        deadline = time.monotonic() + 10
        while True:
            try:
                with urllib.request.urlopen(f"{url}/key", timeout=1) as response:
                    assert json.load(response)["publicKey"] == public_key
                break
            # Docker's port proxy may accept before the gateway starts HTTP.
            # Both a refused connection and a closed one mean it isn't ready.
            except (urllib.error.URLError, http.client.RemoteDisconnected):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        yield {
            "TLSNOTARY_VERIFIER_URL": url,
            "TLSNOTARY_TRUSTED_KEY": public_key,
        }
    finally:
        try:
            logs = subprocess.run(
                [*compose, "logs", "--no-color"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            (tmp_path / "tlsnotary-verifier.stderr.log").write_text(
                logs.stdout + logs.stderr,
            )
            print(logs.stdout + logs.stderr)
        finally:
            # Logs are saved and the isolated proof session is finished.
            stopped = subprocess.run(
                [*compose, "down", "--timeout", "1", "--volumes", "--remove-orphans"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert stopped.returncode == 0, stopped.stdout + stopped.stderr


@pytest.mark.parametrize("verifier", [None, 1, 2], indirect=True)
def test_real_gateway_enforces_session_limit_and_releases_capacity(verifier, request):
    """Real registered verifier sessions consume capacity until their owner closes."""
    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import connect

    limit = request.node.callspec.params["verifier"] or 1
    url = verifier["TLSNOTARY_VERIFIER_URL"]
    websocket_url = url.replace("http://", "ws://", 1) + "/session"
    sessions = []
    connections = ExitStack()

    def register():
        session = connections.enter_context(connect(websocket_url, open_timeout=5))
        sessions.append(session)
        session.send(
            json.dumps(
                {
                    "type": "register",
                    "maxRecvData": 294912,
                    "maxSentData": 2560,
                    "sessionData": {
                        "receiptId": uuid.uuid4().hex + uuid.uuid4().hex,
                        "mode": "Mpc",
                    },
                },
            ),
        )
        registered = json.loads(session.recv(timeout=5))
        assert registered["type"] == "session_registered"
        assert registered["sessionId"]

    def active():
        with urllib.request.urlopen(f"{url}/health", timeout=2) as response:
            return json.load(response)["active"]

    try:
        with urllib.request.urlopen(f"{url}/session", timeout=2) as response:
            assert json.load(response) == {
                "ok": True,
                "maxRecvData": 294912,
                "maxSentData": 2560,
            }
        # A direct WebSocket client can skip the preflight. Neither limit
        # may consume verifier capacity if exceeded by even one byte.
        for recv, sent in [(294913, 2560), (294912, 2561)]:
            with connect(websocket_url, open_timeout=5) as client:
                client.send(
                    json.dumps(
                        {
                            "type": "register",
                            "maxRecvData": recv,
                            "maxSentData": sent,
                            "sessionData": {
                                "mode": "Mpc",
                                "receiptId": uuid.uuid4().hex * 2,
                            },
                        },
                    ),
                )
                assert json.loads(client.recv(timeout=5))["type"] == "error"
            assert active() == 0
        for _ in range(limit):
            register()
        assert active() == limit
        with pytest.raises(urllib.error.HTTPError) as preflight:
            urllib.request.urlopen(f"{url}/session", timeout=2)
        assert preflight.value.code == 503
        assert (
            json.load(preflight.value)["error"]
            == "TLSNotary verifier is at its active proof limit."
        )
        with pytest.raises(InvalidStatus) as upgrade:
            connect(websocket_url, open_timeout=5)
        assert upgrade.value.response.status_code == 503
        assert active() == limit

        sessions.pop().close()
        deadline = time.monotonic() + 5
        while active() != limit - 1:
            assert time.monotonic() < deadline, (
                "Closed session did not release capacity"
            )
            time.sleep(0.05)
        with urllib.request.urlopen(f"{url}/session", timeout=2) as response:
            assert response.status == 200
        register()
        assert active() == limit
    finally:
        connections.close()


@pytest.mark.parametrize("oversized", [False, True])
def test_real_gateway_retains_upstream_rejection(verifier, oversized):
    """The gateway retains a real verifier rejection after the control socket closes."""
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect

    url = verifier["TLSNOTARY_VERIFIER_URL"]
    websocket_url = url.replace("http://", "ws://", 1)
    receipt_id = uuid.uuid4().hex + uuid.uuid4().hex
    with connect(websocket_url + "/session", open_timeout=5) as control:
        control.send(
            json.dumps(
                {
                    "type": "register",
                    "maxRecvData": 1024,
                    "maxSentData": 2560,
                    "sessionData": {"receiptId": receipt_id, "mode": "Mpc"},
                },
            ),
        )
        registered = json.loads(control.recv(timeout=5))
        assert registered["type"] == "session_registered"
        # A hash one byte over the negotiated limit must be rejected even
        # when it would fit within the gateway's global limit.
        reveal = json.dumps(
            {
                "type": "reveal_config",
                "sent": [],
                "recv": [
                    {
                        "start": 0,
                        "end": 1025 if oversized else 9,
                        "handler": {
                            "type": "RECV",
                            "part": "ALL",
                            "action": {"kind": "HASH", "algorithm": "SHA256"},
                        },
                    },
                    {
                        "start": 0,
                        "end": 9,
                        "handler": {
                            "type": "RECV",
                            "part": "PROTOCOL",
                            "action": {"kind": "REVEAL"},
                        },
                    },
                ],
            },
        )
        if oversized:
            control.send(reveal)
            with pytest.raises(ConnectionClosed):
                control.recv(timeout=5)
        else:
            # The verifier requires a text frame for the reveal configuration.
            control.send(reveal.encode())
            assert json.loads(control.recv(timeout=5)) == {
                "type": "error",
                "message": "Expected text message",
            }
    with pytest.raises(urllib.error.HTTPError) as terminal:
        urllib.request.urlopen(f"{url}/receipts/{receipt_id}", timeout=2)
    assert terminal.value.code == (413 if oversized else 422)
    assert json.load(terminal.value) == {
        "error": "TLSNotary response limit exceeded."
        if oversized
        else "TLSNotary verifier rejected this proof.",
    }


def test_real_gateway_refuses_proof_when_host_memory_reserve_is_unavailable(
    tmp_path,
    pnpm_binary,
):
    """Run the real gateway admission test with its locked pnpm dependencies."""

    env = os.environ.copy()
    node_binary = Path(resolve_node_with_abxpkg(env))
    env["PATH"] = f"{node_binary.parent}{os.pathsep}{env.get('PATH', '')}"

    server_dir = tmp_path / "hub"
    server_dir.mkdir()
    for name in ("server.mjs", "memory.cjs", "package.json", "pnpm-lock.yaml"):
        shutil.copy2(PLUGIN_DIR / "hub" / name, server_dir / name)
    (server_dir / "web").mkdir()
    shutil.copy2(PLUGIN_DIR / "hub/web/verify.mjs", server_dir / "web")
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    shutil.copy2(
        PLUGIN_DIR / "tests" / "test_memory_admission.mjs",
        tests_dir / "test_memory_admission.mjs",
    )

    install = subprocess.run(
        [str(pnpm_binary), "install", "--prod", "--frozen-lockfile"],
        cwd=server_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert install.returncode == 0, (install.stdout, install.stderr)
    result = subprocess.run(
        [str(node_binary), "--test", str(tests_dir / "test_memory_admission.mjs")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)


@pytest.fixture(scope="module")
def tlsnotary_env(tmp_path_factory):
    # Share the pinned extension download. Each crawl checks the bundle
    # hashes and maintains its own browser and proof state.
    env, extensions = chrome_extension_install_env(
        tmp_path_factory.mktemp("tlsnotary-ext"),
    )
    loaded = install_required_binary_from_config(PLUGIN_DIR, "tlsnotary", env=env)
    assert loaded.loaded_abspath.parent == extensions
    return {
        "ABXPKG_CHROMEWEBSTORE_ROOT": str(extensions.parent),
        "CHROMEWEBSTORE_EXTENSIONS_DIR": str(extensions),
        "TLSNOTARY_ENABLED": "true",
    }


def _prepare(env: dict[str, str], _chrome_dir: Path) -> None:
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


def _load_extension(env: dict[str, str]) -> str:
    # Crawl setup only validates the build. Preloading here makes the extension
    # profile-owned, so only the direct API and reuse tests should do this.
    script = r"""
const chrome = require(process.argv[1]);
const extension = JSON.parse(process.argv[3]);
(async () => {
  const puppeteer = chrome.resolvePuppeteerModule();
  const browser = await chrome.connectToBrowserEndpoint(puppeteer, process.argv[2], {defaultViewport: null});
  try {
    await chrome.loadUnpackedExtensionsIntoBrowser(browser, [extension], 30000);
    if (!extension.id || extension.reused) throw new Error("Expected a new extension");
    process.stdout.write(extension.id);
  } finally {
    await browser.disconnect();
  }
})().catch(error => { console.error(error); process.exit(1); });
"""
    loaded = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            (Path(env["CRAWL_DIR"]) / "chrome" / "cdp_url.txt").read_text().strip(),
            (Path(env["CRAWL_DIR"]) / "tlsnotary" / "extension.json").read_text(),
        ],
        cwd=env["CRAWL_DIR"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert loaded.returncode == 0, loaded.stderr
    return loaded.stdout.strip()


def _inspect_browser(env: dict[str, str], cdp_url: str) -> dict:
    script = r"""
const chrome = require(process.argv[1]);
(async () => {
  const browser = await chrome.connectToBrowserEndpoint(
    chrome.resolvePuppeteerModule(), process.argv[2], {defaultViewport: null},
  );
  try {
    // Workers can go idle without uninstalling the extension. Check both
    // registrations and live targets so either kind of leak fails the test.
    const { extensions } = await chrome.sendBrowserCommand(browser, "Extensions.getExtensions");
    const extensionTargets = chrome.getExtensionTargets(browser)
      .map(target => target.extensionId).filter(Boolean);
    const pages = [];
    for (const page of await browser.pages()) {
      const target = page.target();
      const targetId = chrome.getTargetIdFromTarget(target);
      let window;
      try {
        window = await chrome.sendBrowserCommand(browser, 'Browser.getWindowForTarget', {targetId});
      } catch (error) {
        // A page may close after browser.pages() snapshots it, especially while
        // the test observes the hook's concurrent cancellation cleanup.
        if (!String(error?.message || error).includes('No target with given id')) throw error;
        continue;
      }
      pages.push({url: page.url(), targetId, windowId: window.windowId});
    }
    process.stdout.write(JSON.stringify({
      extensionIds: extensions.map(extension => extension.id).sort(),
      extensionTargets, pageUrls: pages.map(page => page.url), pages,
    }));
  } finally {
    await browser.disconnect();
  }
})().catch(error => { console.error(error); process.exit(1); });
"""
    result = subprocess.run(
        [env["NODE_BINARY"], "-e", script, str(CHROME_UTILS), cdp_url],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_tlsnotary_extension_loads_only_for_capture(tmp_path, tlsnotary_env):
    """Selected TLSNotary remains available without a large idle renderer."""

    env = setup_test_env(tmp_path)
    env.update(tlsnotary_env, PLUGINS="tlsnotary")
    chrome_dir = Path(env["CRAWL_DIR"]) / "chrome"
    launch, cdp_url = launch_chromium_session(env, chrome_dir, "test-crawl")
    try:
        metadata = json.loads((chrome_dir / "browser.json").read_text())
        extension = next(
            item for item in metadata["extensions"] if item["name"] == "tlsnotary"
        )
        assert extension["load_on_demand"] is True
        assert not extension.get("id"), extension
        assert (
            "--enable-unsafe-extension-debugging" in (chrome_dir / "cmd.sh").read_text()
        )
        script = r"""
const chrome = require(process.argv[1]);
(async () => {
  const browser = await chrome.connectToBrowserEndpoint(
    chrome.resolvePuppeteerModule(), process.argv[2], {defaultViewport: null},
  );
  try {
    process.stdout.write(JSON.stringify(chrome.getExtensionTargets(browser)));
  } finally {
    await browser.disconnect();
  }
})().catch(error => { console.error(error); process.exit(1); });
"""
        result = subprocess.run(
            [env["NODE_BINARY"], "-e", script, str(CHROME_UTILS), cdp_url],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == []
    finally:
        kill_chromium_session(launch, chrome_dir)


def test_extension_reports_real_main_request_headers_before_proof(
    tmp_path,
    tlsnotary_env,
):
    """Exercise the pinned extension's user-facing API and actual managed window."""

    with chrome_session(
        tmp_path,
        test_url=TARGET_URL,
        navigate=True,
        timeout=45,
        env_overrides=tlsnotary_env,
        crawl_setup=_prepare,
    ) as (_process, _pid, snapshot_chrome_dir, env):
        cdp_url = (snapshot_chrome_dir / "cdp_url.txt").read_text().strip()
        script = r"""
const http = require('node:http');
const net = require('node:net');
const {once} = require('node:events');
const chrome = require(process.argv[1]);
const targetUrl = process.argv[3];
const host = new URL(targetUrl).hostname;
const pathname = new URL(targetUrl).pathname;
let server;
let caller;
let browser;
const sockets = new Set();
const started = Date.now();
const progress = (...args) => console.error(`TLSNotary headers +${Date.now() - started}ms:`, ...args);
async function approve(browser, extensionId, requestId) {
  // The matching tab target has the same URL but no Runtime domain.
  const offscreen = await browser.waitForTarget(
    target => target.type() === 'background_page' && target.url() === `chrome-extension://${extensionId}/offscreen.html`,
    {timeout: 10000},
  );
  const session = await offscreen.createCDPSession();
  try {
    const result = await session.send('Runtime.evaluate', {
      expression: `chrome.runtime.sendMessage(${JSON.stringify({type: 'PLUGIN_CONFIRM_RESPONSE', requestId, mode: 'all-session'})})`,
      awaitPromise: true,
      returnByValue: true,
    });
    if (result.exceptionDetails) throw new Error('Extension approval RPC failed');
  } finally {
    await session.detach();
  }
}
(async () => {
  const puppeteer = chrome.resolvePuppeteerModule();
  browser = await chrome.connectToBrowserEndpoint(puppeteer, process.argv[2], {defaultViewport: null});
  server = http.createServer((_request, response) => {
    response.writeHead(200, {'Content-Type': 'text/html; charset=utf-8'});
    response.end('<!doctype html><title>TLSNotary API caller</title>');
  });
  server.on('connection', socket => {
    sockets.add(socket);
    socket.once('close', () => sockets.delete(socket));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  caller = await browser.newPage();
  await caller.goto(`http://127.0.0.1:${server.address().port}/`);
  await caller.waitForFunction(() => !!window.tlsn, {timeout: 10000});

  const extensionId = process.argv[4];
  if (!extensionId) throw new Error('Prepared extension did not expose its runtime ID');
  const confirmation = browser.waitForTarget(
    target => target.url().startsWith(`chrome-extension://${extensionId}/`) && target.url().includes('confirm'),
    {timeout: 20000},
  );
  const code = `const config={name:'Header capture integration',description:'Capture request metadata for a real page',requests:[{method:'GET',host:${JSON.stringify(host)},pathname:${JSON.stringify(pathname)}}],urls:[${JSON.stringify(new URL(targetUrl).origin + '/*')}],timeout:60000};
const url=${JSON.stringify(targetUrl)};
function main(){
 const [request]=useHeaders(items=>items.filter(item=>item.url===url&&item.method==='GET').slice(-1));
 const started=useState('started',false);
 useEffect(()=>{if(!started){setState('started',true);openWindow(url,{width:1024,height:768}).catch(error=>done(JSON.stringify({error:String(error)})));}},[started]);
 useEffect(()=>{if(request){done(JSON.stringify({url:request.url,method:request.method,headerNames:request.requestHeaders.map(header=>header.name.toLowerCase())}));}},[!!request]);
 return div({},['Waiting for the real document request']);
}
export default {config,main};`;
  const resultPromise = caller.evaluate((pluginCode) =>
    window.tlsn.execCode(pluginCode, {sessionData: {mode: 'Mpc'}}), code,
  );
  resultPromise.catch(() => {});
  const confirmationTarget = await confirmation;
  const requestId = new URL(confirmationTarget.url()).searchParams.get('requestId');
  if (!requestId) throw new Error('Extension confirmation omitted request ID');
  await approve(browser, extensionId, requestId);
  const result = await resultPromise;
  const parsed = typeof result === 'string' ? JSON.parse(result) : result;
  process.stdout.write(JSON.stringify(parsed));
  progress('headers captured');
  // Exercise a real speculative connection that has not sent an HTTP request.
  // Chrome may leave these open after the caller tab closes.
  const accepted = once(server, 'connection');
  const preconnection = net.createConnection(server.address().port, '127.0.0.1');
  await Promise.all([once(preconnection, 'connect'), accepted]);
  progress('unrequested TCP connection accepted');
})().catch(error => { console.error(error); process.exitCode = 1; }).finally(async () => {
  progress('closing caller');
  if (caller) await caller.close().catch(() => {});
  progress('caller closed; disconnecting browser');
  if (browser) await browser.disconnect().catch(() => {});
  progress('browser disconnected; closing server', Array.from(sockets, socket => ({
    bytesRead: socket.bytesRead, bytesWritten: socket.bytesWritten, destroyed: socket.destroyed,
  })));
  if (server) {
    const closed = once(server, 'close');
    const socketsClosed = Array.from(sockets, socket => once(socket, 'close'));
    server.close();
    // A TCP preconnection is active to Node even before its first HTTP request.
    // Stop accepting clients before closing all connections owned by this test.
    server.closeAllConnections();
    // The server's close event can precede the sockets' individual close events.
    await Promise.all([closed, ...socketsClosed]);
    if (sockets.size !== 0) throw new Error(`Server retained ${sockets.size} sockets`);
  }
  progress('server closed', process.getActiveResourcesInfo());
});
"""
        completed = subprocess.run(
            [
                env["NODE_BINARY"],
                "-e",
                script,
                str(CHROME_UTILS),
                cdp_url,
                TARGET_URL,
                _load_extension(env),
            ],
            cwd=Path(env["SNAP_DIR"]),
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        print(completed.stderr)
        result = json.loads(completed.stdout)
        assert result["url"] == TARGET_URL
        assert result["method"] == "GET"
        assert {"accept", "user-agent"}.issubset(set(result["headerNames"]))


@pytest.mark.parametrize("preinstalled", [False, True])
def test_real_hook_terminal_result_and_cleanup(
    tmp_path,
    verifier,
    tlsnotary_env,
    preinstalled,
):
    """Verify terminal output and owned cleanup around a real live response."""

    with chrome_session(
        tmp_path,
        test_url=PUBLIC_PROOF_URL,
        navigate=True,
        timeout=45,
        env_overrides={
            **verifier,
            **tlsnotary_env,
            "TLSNOTARY_TIMEOUT": "5",
        },
        crawl_setup=_prepare,
    ) as (_process, _pid, _snapshot_chrome_dir, env):
        cdp_url = (
            (Path(env["CRAWL_DIR"]) / "chrome" / "cdp_url.txt").read_text().strip()
        )
        expected = [_load_extension(env)] if preinstalled else []
        before = _inspect_browser(env, cdp_url)
        assert before["extensionIds"] == expected, before
        hook_output_dir = Path(env["SNAP_DIR"]) / "tlsnotary"
        hook_output_dir.mkdir(parents=True)
        started = time.monotonic()
        result = subprocess.run(
            [
                str(SNAPSHOT_HOOK),
                f"--url={PUBLIC_PROOF_URL}",
                "--snapshot-id=test-snapshot",
            ],
            cwd=hook_output_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
        elapsed = time.monotonic() - started
        records = [
            json.loads(line)
            for line in result.stdout.splitlines()
            if line.startswith("{") and json.loads(line).get("type") == "ArchiveResult"
        ]

        assert elapsed < 15
        assert len(records) == 1, result.stdout
        if records[0]["status"] == "succeeded":
            # A faster proof is valid only with its real signed receipt.
            assert result.returncode == 0, (result.stdout, result.stderr)
            verification = subprocess.run(
                [
                    env["NODE_BINARY"],
                    str(CHECK_CAPTURE),
                    str(hook_output_dir),
                    verifier["TLSNOTARY_TRUSTED_KEY"],
                ],
                cwd=PLUGIN_DIR.parent.parent,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert verification.returncode == 0, verification.stderr
        else:
            assert result.returncode == 1, (result.stdout, result.stderr)
            assert records[0]["status"] == "failed"
            assert records[0]["output_str"] == "TLSNotary capture deadline exceeded"
        assert not (Path(env["CRAWL_DIR"]) / "tlsnotary" / "capture.lock").exists()
        browser_state = _inspect_browser(env, cdp_url)
        assert browser_state["extensionIds"] == expected, browser_state
        assert set(browser_state["extensionTargets"]) <= set(expected), browser_state
        assert {page["targetId"] for page in browser_state["pages"]} == {
            page["targetId"] for page in before["pages"]
        }, browser_state
        assert browser_state["pageUrls"].count(PUBLIC_PROOF_URL) == 1, browser_state


@pytest.mark.parametrize("unrelated_tab", [False, True])
def test_sigterm_finishes_proof_and_closes_its_managed_window(
    tmp_path,
    unrelated_tab,
    verifier,
    tlsnotary_env,
):
    """Snapshot cleanup's SIGTERM lets a real proof finish within its deadline.

    The hook is a finite background hook: like wget, SIGTERM is the polite
    "snapshot is done" signal, not "stop now". It must still end with exactly
    one terminal result and leave no auth page or extension behind in Chrome.
    """

    url = PUBLIC_PROOF_URL
    with chrome_session(
        tmp_path,
        test_url=url,
        navigate=True,
        timeout=45,
        env_overrides={
            **verifier,
            **tlsnotary_env,
            "TLSNOTARY_TIMEOUT": "25",
        },
        crawl_setup=_prepare,
    ) as (_process, _pid, snapshot_chrome_dir, env):
        output_dir = Path(env["SNAP_DIR"]) / "tlsnotary"
        output_dir.mkdir()
        cdp_url = (
            (Path(env["CRAWL_DIR"]) / "chrome" / "cdp_url.txt").read_text().strip()
        )
        original_target_id = (snapshot_chrome_dir / "target_id.txt").read_text().strip()
        stdout_path = tmp_path / "cancelled.stdout"
        stderr_path = tmp_path / "cancelled.stderr"
        unrelated_target_id = None
        state_before_cancel = None
        with stdout_path.open("w") as stdout, stderr_path.open("w") as stderr:
            hook = subprocess.Popen(
                [env["NODE_BINARY"], str(SNAPSHOT_HOOK), f"--url={url}"],
                cwd=output_dir,
                env=env,
                stdout=stdout,
                stderr=stderr,
            )
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline and hook.poll() is None:
                    # Background readiness comes first, before any capture work.
                    first_line = stdout_path.read_text().split("\n", 1)[0]
                    if first_line:
                        assert json.loads(first_line) == {
                            "type": "Process",
                            "status": "ready",
                            "output_str": "tlsnotary capture started",
                        }, first_line
                    state = _inspect_browser(env, cdp_url)
                    if (
                        "capture correlation" in stderr_path.read_text()
                        and state["pageUrls"].count(url) == 2
                    ):
                        assert state["extensionIds"] and state["extensionTargets"], (
                            state
                        )
                        if unrelated_tab:
                            script = r"""
const chrome = require(process.argv[1]);
(async () => {
  const browser = await chrome.connectToBrowserEndpoint(
    chrome.resolvePuppeteerModule(), process.argv[2], {defaultViewport: null},
  );
  try {
    const page = await browser.newPage();
    await page.goto(process.argv[3]);
    process.stdout.write(chrome.getTargetIdFromTarget(page.target()));
  } finally {
    await browser.disconnect();
  }
})().catch(error => { console.error(error); process.exit(1); });
"""
                            opened = subprocess.run(
                                [
                                    env["NODE_BINARY"],
                                    "-e",
                                    script,
                                    str(CHROME_UTILS),
                                    cdp_url,
                                    url,
                                ],
                                env=env,
                                capture_output=True,
                                text=True,
                                timeout=10,
                                check=False,
                            )
                            assert opened.returncode == 0, opened.stderr
                            unrelated_target_id = opened.stdout.strip()
                            assert unrelated_target_id
                            state_before_cancel = _inspect_browser(env, cdp_url)
                            windows = {
                                page["targetId"]: page["windowId"]
                                for page in state_before_cancel["pages"]
                            }
                            assert (
                                windows[unrelated_target_id]
                                == windows[original_target_id]
                            )
                            assert any(
                                page["url"] == url
                                and page["windowId"] != windows[original_target_id]
                                for page in state_before_cancel["pages"]
                            )
                        hook.send_signal(signal.SIGTERM)
                        break
                    time.sleep(0.1)
                else:
                    raise AssertionError(
                        "Real TLSNotary managed window did not open: "
                        f"hook exit={hook.poll()}\n"
                        f"STDOUT:\n{stdout_path.read_text()}\n"
                        f"STDERR:\n{stderr_path.read_text()}",
                    )
                returncode = hook.wait(timeout=40)
            finally:
                if hook.poll() is None:
                    hook.kill()
                    hook.wait(timeout=10)

        state = _inspect_browser(env, cdp_url)
        assert state["extensionTargets"] == [], state
        assert state["extensionIds"] == [], state
        assert state["pageUrls"].count(url) == 1 + int(unrelated_tab), (
            state_before_cancel,
            state,
        )
        assert original_target_id in {page["targetId"] for page in state["pages"]}, (
            state
        )
        if unrelated_tab:
            assert unrelated_target_id in {
                page["targetId"] for page in state["pages"]
            }, state
        assert not (Path(env["CRAWL_DIR"]) / "tlsnotary" / "capture.lock").exists()
        lines = stdout_path.read_text().splitlines()
        assert json.loads(lines[0]) == {
            "type": "Process",
            "status": "ready",
            "output_str": "tlsnotary capture started",
        }, lines
        records = [json.loads(line) for line in lines[1:]]
        assert len(records) == 1, (lines, stderr_path.read_text())
        if records[0]["status"] == "succeeded":
            assert returncode == 0, stderr_path.read_text()
            checked = subprocess.run(
                [
                    env["NODE_BINARY"],
                    str(CHECK_CAPTURE),
                    str(output_dir),
                    verifier["TLSNOTARY_TRUSTED_KEY"],
                ],
                cwd=PLUGIN_DIR.parent.parent,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert checked.returncode == 0, checked.stderr
        else:
            assert returncode == 1, stderr_path.read_text()
            assert records[0]["type"] == "ArchiveResult", records
            assert records[0]["status"] == "failed", records
            assert records[0]["output_str"] == "TLSNotary capture deadline exceeded"
            assert not (output_dir / "receipt.json").exists()


def test_real_proof_does_not_inherit_active_archivewebpage_recorder(
    tmp_path,
    archivewebpage_crawl,
    verifier,
):
    """Private TLS windows must not become children of the recorded snapshot."""
    from tests.test_archivewebpage_concurrent_collections import (
        _run_stop_hook,
        _start_snapshot_recording,
    )

    env, crawl_chrome, tabs = archivewebpage_crawl
    env["TLSNOTARY_ENABLED"] = "true"
    # Keep both extensions in the recorder's own Chrome Web Store directory.
    install_required_binary_from_config(PLUGIN_DIR, "tlsnotary", env=env)
    _prepare(env, crawl_chrome)
    url = PUBLIC_PROOF_URL
    snapshot, env = _start_snapshot_recording(
        tmp_path / "snapshots",
        env,
        tabs,
        snapshot_id="tls-awp",
        url=url,
    )
    cdp_url = (crawl_chrome / "cdp_url.txt").read_text().strip()
    before = _inspect_browser(env, cdp_url)
    env.update(verifier)
    env.update(TLSNOTARY_ENABLED="true", TLSNOTARY_TIMEOUT="120")
    output = snapshot / "tlsnotary"
    output.mkdir()
    result = subprocess.run(
        [str(SNAPSHOT_HOOK), f"--url={url}"],
        cwd=output,
        env=env,
        capture_output=True,
        text=True,
        timeout=150,
    )
    assert result.returncode == 0, result.stderr
    ready, *records = (
        json.loads(line) for line in result.stdout.split("\n") if line.startswith("{")
    )
    assert ready == {
        "type": "Process",
        "status": "ready",
        "output_str": "tlsnotary capture started",
    }
    assert len(records) == 1 and records[0]["status"] == "succeeded", result.stdout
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
    )
    assert checked.returncode == 0, checked.stderr
    state = _inspect_browser(env, cdp_url)
    # The recorder and blocker remain installed, even if their workers went
    # idle during the proof. No other extension may survive the capture.
    assert state["extensionIds"] == before["extensionIds"], state
    assert set(state["extensionTargets"]) <= set(before["extensionIds"]), state
    assert sorted(state["pageUrls"]) == ["about:blank", url], state
    stopped = _run_stop_hook(snapshot, env, url)
    assert stopped.returncode == 0, stopped.stderr
    with zipfile.ZipFile(snapshot / "archivewebpage/archivewebpage.wacz") as archive:
        pages = [
            json.loads(line)
            for line in archive.read("pages/pages.jsonl").decode().split("\n")
            if line
        ]
        assert [page["url"] for page in pages if "url" in page] == [url], pages


def test_background_readiness_preserves_target_before_waiting_for_proof_lock(
    tmp_path,
    verifier,
    tlsnotary_env,
):
    """A queued proof can outlive snapshot-tab cleanup after its ready signal."""
    import select

    from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
        CHROME_NAVIGATE_HOOK,
        launch_snapshot_tab,
        run_hook,
    )

    url = PUBLIC_PROOF_URL
    with chrome_session(
        tmp_path,
        test_url=url,
        timeout=45,
        env_overrides={**verifier, **tlsnotary_env},
        crawl_setup=_prepare,
    ) as (_, _, _, env):
        snapshot_dir = tmp_path / "contended-snapshot"
        chrome_dir = snapshot_dir / "chrome"
        chrome_dir.mkdir(parents=True)
        capture_dir = snapshot_dir / "tlsnotary"
        capture_dir.mkdir()
        capture_env = {**env, "SNAP_DIR": str(snapshot_dir)}
        tab = launch_snapshot_tab(
            snapshot_chrome_dir=chrome_dir,
            tab_env=capture_env,
            test_url=url,
            snapshot_id="contended-snapshot",
            crawl_id="test-crawl",
        )
        lock_script = """
const chrome = require(process.argv[1]);
(async () => {
  const release = await chrome.acquireSessionLock(process.argv[2], 30000);
  console.log('locked');
  process.stdin.once('data', async () => {await release(); process.exit(0);});
})().catch(error => {console.error(error);process.exit(1)});
"""
        lock = None
        hook = None
        try:
            code, _, stderr = run_hook(
                CHROME_NAVIGATE_HOOK,
                url,
                "contended-snapshot",
                cwd=chrome_dir,
                env=capture_env,
            )
            assert code == 0, stderr
            lock = subprocess.Popen(
                [
                    env["NODE_BINARY"],
                    "-e",
                    lock_script,
                    str(CHROME_UTILS),
                    str(Path(env["CRAWL_DIR"]) / "tlsnotary/capture.lock"),
                ],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert lock.stdout is not None
            assert select.select([lock.stdout], [], [], 15)[0]
            assert lock.stdout.readline().strip() == "locked"
            hook = subprocess.Popen(
                [env["NODE_BINARY"], str(SNAPSHOT_HOOK), f"--url={url}"],
                cwd=capture_dir,
                env=capture_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert hook.stdout is not None
            assert select.select([hook.stdout], [], [], 15)[0]
            assert json.loads(hook.stdout.readline()) == {
                "type": "Process",
                "status": "ready",
                "output_str": "tlsnotary capture started",
            }
            # The real snapshot daemon closes its tab when the runner signals
            # all backgrounds. The proof must already be independent of it.
            tab.send_signal(signal.SIGTERM)
            assert tab.wait(timeout=10) == 0
            hook.send_signal(signal.SIGTERM)
            lock.communicate("release\n", timeout=10)
            assert lock.returncode == 0
            stdout, stderr = hook.communicate(timeout=180)
            assert hook.returncode == 0, (stdout, stderr)
            records = [json.loads(line) for line in stdout.splitlines()]
            assert len(records) == 1 and records[0]["status"] == "succeeded", (
                stdout,
                stderr,
            )
            checked = subprocess.run(
                [
                    env["NODE_BINARY"],
                    str(CHECK_CAPTURE),
                    str(capture_dir),
                    verifier["TLSNOTARY_TRUSTED_KEY"],
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert checked.returncode == 0, checked.stderr
        finally:
            for process in (hook, lock, tab):
                if process is not None and process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
