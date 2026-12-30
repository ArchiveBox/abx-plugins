import json
import gzip
import hashlib
import re
import shutil
import signal
import threading
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Iterator
from pathlib import Path
from typing import TypedDict
from urllib.parse import urlsplit

import pytest


from abx_plugins.plugins.base.testing import (
    install_required_binary_from_config,
    parse_jsonl_output,
    wait_for_file,
)
from abx_plugins.plugins.base.wacz import extract
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    chrome_runtime_dir,
    CHROME_UTILS,
    kill_chromium_session,
    launch_chromium_session,
    launch_snapshot_tab,
    setup_test_env,
    wait_for_chrome_session_state,
)


pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")

ARCHIVEWEBPAGE_PLUGIN_DIR = CHROME_UTILS.parent.parent / "archivewebpage"
ARCHIVEWEBPAGE_START_HOOK = (
    ARCHIVEWEBPAGE_PLUGIN_DIR / "on_Snapshot__16_archivewebpage_start.js"
)
ARCHIVEWEBPAGE_STOP_HOOK = (
    ARCHIVEWEBPAGE_PLUGIN_DIR / "on_Snapshot__65_archivewebpage_stop.js"
)
CHROME_NAVIGATE_HOOK = CHROME_UTILS.parent / "on_Snapshot__30_chrome_navigate.js"
UBLOCK_CONFIG_HOOK = (
    CHROME_UTILS.parent.parent / "ublock" / "on_CrawlSetup__95_ublock_config.js"
)
AWP_INTERNAL = ARCHIVEWEBPAGE_PLUGIN_DIR / "awp_internal.js"
AWP_PREPARE_HOOK = (
    ARCHIVEWEBPAGE_PLUGIN_DIR / "on_CrawlSetup__80_archivewebpage_prepare.py"
)
INFINISCROLL_HOOK = (
    CHROME_UTILS.parent.parent / "infiniscroll" / "on_Snapshot__45_infiniscroll.js"
)


class AwpStatus(TypedDict):
    type: str
    recording: bool
    collId: str
    collectionTitle: str
    numUrls: int
    numPages: int
    sizeTotal: int


class CollectionSelection(TypedDict):
    selectedId: str
    matchingId: str


def _run_start_hook(
    snapshot_dir: Path,
    env: dict[str, str],
    url: str,
) -> subprocess.CompletedProcess[str]:
    output_dir = snapshot_dir / "archivewebpage"
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        return subprocess.run(
            [
                str(ARCHIVEWEBPAGE_START_HOOK),
                f"--url={url}",
                # Keep the model identity deliberately different from the output
                # directory name. parseArgs normalizes --snapshot-id to
                # args.snapshot_id; if the hook accidentally reads snapshotId, its
                # directory fallback masks the bug unless these values differ.
                f"--snapshot-id=model-{snapshot_dir.name}",
                "--crawl-id=test-archivewebpage-concurrent-collections",
            ],
            cwd=output_dir,
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
    except subprocess.TimeoutExpired as error:
        stdout = (
            error.stdout.decode(errors="replace")
            if isinstance(error.stdout, bytes)
            else error.stdout
        )
        stderr = (
            error.stderr.decode(errors="replace")
            if isinstance(error.stderr, bytes)
            else error.stderr
        )
        # The original start has already timed out. Ask the existing AWP
        # popup protocol once whether it can now see this exact recording.
        observation = "unavailable"
        try:
            status = _read_awp_status(snapshot_dir / "chrome", env, process_timeout=3)
            if status["recording"]:
                title = status["collectionTitle"].rsplit(" [", 1)[-1]
                observation = (
                    "expected-recording"
                    if title.startswith(f"model-{snapshot_dir.name}/")
                    else "different-recording"
                )
        except (
            AssertionError,
            OSError,
            subprocess.TimeoutExpired,
            ValueError,
            KeyError,
            TypeError,
        ):
            pass  # Never replace the original timeout or print probe output.
        raise AssertionError(
            f"ArchiveWebPage start timed out for {snapshot_dir.name}:\n"
            f"stdout={stdout or ''}\nstderr={stderr or ''}\n"
            f"AWP post-timeout status: {observation}",
        ) from error


def _run_navigate_hook(
    snapshot_dir: Path,
    env: dict[str, str],
    url: str,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(CHROME_NAVIGATE_HOOK), f"--url={url}"],
        cwd=snapshot_dir / "chrome",
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


def _run_stop_hook(
    snapshot_dir: Path,
    env: dict[str, str],
    url: str,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(ARCHIVEWEBPAGE_STOP_HOOK), f"--url={url}"],
        cwd=snapshot_dir / "archivewebpage",
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


def _run_ublock_config_hook(
    crawl_chrome_dir: Path,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(UBLOCK_CONFIG_HOOK), "--url=https://example.com/"],
        cwd=crawl_chrome_dir.parent,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


def _stop_tab_process(tab_process: subprocess.Popen[str]) -> None:
    if tab_process.poll() is None:
        tab_process.send_signal(signal.SIGTERM)
    try:
        tab_process.wait(timeout=20)
    except subprocess.TimeoutExpired:
        tab_process.kill()
        tab_process.wait(timeout=5)
    for attr in ("_stdout_handle", "_stderr_handle"):
        handle = getattr(tab_process, attr, None)
        if handle:
            handle.close()


def test_wacz_publication_observer_owns_real_fs_events_and_errors(tmp_path) -> None:
    """Observe the exact published file and keep watcher errors awaitable.

    WHY: Chrome's completed event can precede the final rename, ``fs.watch``
    filenames are optional, and a watcher backend can fail after startup. The
    observer must therefore stat only the exact expected path on every real
    filesystem event, ignore unrelated publications, and expose filesystem
    failures through its promise rather than an unhandled EventEmitter error.
    """
    env = setup_test_env(tmp_path)
    watch_dir = tmp_path / "chrome-downloads"
    script = r"""
const fs = require("fs");
const path = require("path");
const awpInternal = require(process.argv[1]);
const watchDir = process.argv[2];

(async () => {
  if (typeof awpInternal.observePublishedFile !== "function") {
    throw new Error("awp_internal does not export observePublishedFile");
  }
  fs.mkdirSync(watchDir, { recursive: true });
  const expectedPath = path.join(watchDir, "expected.wacz");
  const publication = awpInternal.observePublishedFile(expectedPath, 5000);
  let settled = false;
  publication.promise.finally(() => { settled = true; });

  fs.writeFileSync(path.join(watchDir, "unrelated.wacz"), "wrong artifact");
  await new Promise((resolve) => setTimeout(resolve, 100));
  if (settled) throw new Error("unrelated file settled exact WACZ observer");

  fs.writeFileSync(expectedPath, "real archivewebpage output");
  const stat = await publication.promise;
  if (stat.size !== Buffer.byteLength("real archivewebpage output")) {
    throw new Error(`observer returned wrong WACZ size: ${stat.size}`);
  }

  // The browser completion event can arrive after publication. Observing a
  // file that already exists must not require another unrelated directory event.
  const alreadyPublished = awpInternal.observePublishedFile(expectedPath, 5000);
  const existingStat = await alreadyPublished.promise;
  if (existingStat.size !== stat.size) throw new Error("Published file size changed");

  const failed = awpInternal.observePublishedFile(
    path.join(watchDir, "missing-directory", "never.wacz"),
    5000
  );
  try {
    await failed.promise;
    throw new Error("missing watch directory unexpectedly succeeded");
  } catch (error) {
    if (!error || !["ENOENT", "ERR_FS_WATCHER_INIT_FAILED"].includes(error.code)) {
      throw error;
    }
  } finally {
    failed.close();
  }
  process.stdout.write("observer behavior verified");
})().catch((error) => {
  console.error(error && (error.stack || error.message || String(error)));
  process.exit(1);
});
"""
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(AWP_INTERNAL),
            str(watch_dir),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "observer behavior verified"


def test_crawl_setup_clears_only_archivewebpage_recording_storage(
    archivewebpage_crawl,
    httpserver_ipv4,
    tmp_path,
):
    import psutil

    env, chrome_dir, tab_processes = archivewebpage_crawl
    httpserver_ipv4.expect_request("/profile-state").respond_with_data(
        "<title>Profile state</title>",
    )
    httpserver_ipv4.expect_request("/favicon.ico").respond_with_data("", status=204)
    url = httpserver_ipv4.url_for("/profile-state")
    snapshot_dir, snapshot_env = _start_snapshot_recording(
        tmp_path,
        env,
        tab_processes,
        snapshot_id="profile-cleanup",
        url=url,
    )
    stopped = _run_stop_hook(snapshot_dir, snapshot_env, url)
    assert stopped.returncode == 0, stopped.stdout + stopped.stderr
    assert (snapshot_dir / "archivewebpage" / "archivewebpage.wacz").is_file()
    script = r"""
const fs = require('fs');
const c = require(process.argv[1]), awp = require(process.argv[2]);
(async () => {
  const dir = process.argv[3], url = process.argv[4];
  const browser = await c.resolvePuppeteerModule().connect({browserWSEndpoint: fs.readFileSync(dir + '/cdp_url.txt', 'utf8').trim()});
  try {
    const {id} = awp.resolveAwpExtension(dir);
    const extension = await awp.openAwpHelperTab(browser, id);
    const website = await browser.newPage();
    await website.goto(url);
    for (const page of [extension, website]) {
      await page.evaluate(() => new Promise((resolve, reject) => {
        const request = indexedDB.open('crawl-setup-storage-test', 1);
        request.onupgradeneeded = () => request.result.createObjectStore('records');
        request.onerror = () => reject(request.error);
        request.onsuccess = () => {
          const db = request.result, tx = db.transaction('records', 'readwrite');
          tx.objectStore('records').put(new Uint8Array(1024 * 1024), 'capture');
          tx.oncomplete = () => { db.close(); resolve(); };
          tx.onerror = () => reject(tx.error);
        };
      }));
    }
    await browser.setCookie({name:'preserve_login', value:'profile-test', url, expires:Date.now()/1000+3600});
    await extension.close(); await website.close();
    process.stdout.write(JSON.stringify({id}));
  } finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exitCode=1; });
"""
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(AWP_INTERNAL),
            str(chrome_dir),
            url,
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    extension_id = json.loads(result.stdout)["id"]
    profile = Path(env["PERSONAS_DIR"]) / env["ACTIVE_PERSONA"] / "chrome_profile"

    # Setup must not remove a database still owned by a running browser.
    live = subprocess.run(
        [str(AWP_PREPARE_HOOK)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert live.returncode != 0 and "Stop Chrome" in live.stderr
    chrome_process = psutil.Process(
        int((chrome_runtime_dir(chrome_dir, env) / "chrome.pid").read_text()),
    )
    closed = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            "const fs=require('fs'), c=require(process.argv[1]); "
            "c.resolvePuppeteerModule().connect({browserWSEndpoint:fs.readFileSync(process.argv[2], 'utf8').trim()})"
            ".then(browser=>browser.close()).catch(error=>{console.error(error);process.exitCode=1});",
            str(CHROME_UTILS),
            str(chrome_dir / "cdp_url.txt"),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert closed.returncode == 0, closed.stderr
    # Browser.close acknowledges before Chrome finishes flushing its databases.
    # Compare stable bytes only after the real browser process has exited.
    chrome_process.wait(timeout=10)

    indexed_db = profile / "Default" / "IndexedDB"
    owned = list(indexed_db.glob(f"chrome-extension_{extension_id}_0*"))
    assert owned, list(indexed_db.iterdir())
    kept = [
        p
        for p in indexed_db.rglob("*")
        if p.is_file() and not any(p.is_relative_to(root) for root in owned)
    ]
    assert kept, "Website IndexedDB must survive recording cleanup"
    kept.extend(
        p
        for p in (profile / "Default" / "Local Extension Settings").rglob("*")
        if p.is_file()
    )
    cookies = profile / "Default" / "Cookies"
    if not cookies.exists():
        cookies = profile / "Default" / "Network" / "Cookies"
    assert cookies.is_file()
    kept.append(cookies)
    assert len(kept) > 1
    before = {p: hashlib.sha256(p.read_bytes()).digest() for p in kept}
    # Preparing another persona must leave this recording intact, even
    # when both use the same version of the extension and personas root.
    other = tmp_path / "other-crawl"
    other.mkdir()
    other_env = env | {"ACTIVE_PERSONA": "Other", "CRAWL_DIR": str(other)}
    other_env.pop("CHROME_USER_DATA_DIR", None)
    recordings = {
        p: hashlib.sha256(p.read_bytes()).digest()
        for root in owned
        for p in root.rglob("*")
        if p.is_file()
    }
    assert recordings
    subprocess.run(
        [str(AWP_PREPARE_HOOK)],
        env=other_env,
        cwd=other,
        check=True,
        timeout=30,
    )
    for path, digest in recordings.items():
        assert hashlib.sha256(path.read_bytes()).digest() == digest

    prepared = subprocess.run(
        [str(AWP_PREPARE_HOOK)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert prepared.returncode == 0, prepared.stderr
    assert not [path for path in owned if path.exists()]
    assert not [
        path
        for path, digest in before.items()
        if hashlib.sha256(path.read_bytes()).digest() != digest
    ]


@pytest.fixture
def archivewebpage_crawl(
    request,
    tmp_path,
    tmp_path_factory,
) -> Iterator[tuple[dict[str, str], Path, list[subprocess.Popen[str]]]]:
    """Run the real shared-browser topology used by an ArchiveBox crawl.

    Indirect parametrization supplies persona config for the crawl browser.
    """
    env = setup_test_env(tmp_path)
    env.update(
        {
            "CHROME_HEADLESS": "true",
            "CHROME_ISOLATION": "crawl",
            "CHROME_KEEPALIVE": "false",
            **getattr(request, "param", {}),
        },
    )
    plugins = ["archivewebpage", "ublock"]
    if env.get("SINGLEFILE_ENABLED") == "true":
        plugins.append("singlefile")
    # Each worker runs these crawls serially. Reuse the pinned downloads
    # within a worker, keeping SingleFile out of cases that do not request it.
    # Profiles, recordings and the patched worker remain private to each crawl.
    root = tmp_path_factory.getbasetemp() / "-".join(plugins) / "chromewebstore"
    env["ABXPKG_CHROMEWEBSTORE_ROOT"] = str(root)
    env["CHROMEWEBSTORE_EXTENSIONS_DIR"] = str(root / "extensions")
    for plugin_name in plugins:
        plugin_dir = CHROME_UTILS.parent.parent / plugin_name
        installed = install_required_binary_from_config(
            plugin_dir,
            plugin_name,
            env=env,
        )
        assert installed.loaded_abspath is not None

    crawl_chrome_dir = Path(env["CRAWL_DIR"]) / "chrome"
    original_id = None
    if env.pop("SEED_UNPATCHED_AWP", None):
        # Reuse a real persona that Chrome has already populated with the
        # stock worker. Checking the prepared files alone misses ScriptCache.
        first = tmp_path / "original" / "chrome"
        launch, _ = launch_chromium_session(env.copy(), first, "original")
        try:
            original = json.loads((first / "browser.json").read_text())
            original_id = next(
                item["id"]
                for item in original["extensions"]
                if item["name"] == "archivewebpage"
            )
            assert original_id
        finally:
            kill_chromium_session(launch, first)
    prepare = subprocess.run(
        [str(AWP_PREPARE_HOOK)],
        cwd=crawl_chrome_dir.parent,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert prepare.returncode == 0, (
        "ArchiveWeb.page crawl preparation failed:\n"
        f"stdout={prepare.stdout}\nstderr={prepare.stderr}"
    )
    launch_process, _cdp_url = launch_chromium_session(
        env,
        crawl_chrome_dir,
        "test-archivewebpage-lifecycle",
    )
    ublock_config = _run_ublock_config_hook(crawl_chrome_dir, env)
    assert ublock_config.returncode == 0, (
        "uBlock crawl configuration failed:\n"
        f"stdout={ublock_config.stdout}\nstderr={ublock_config.stderr}"
    )
    tab_processes: list[subprocess.Popen[str]] = []
    try:
        if original_id:
            current = json.loads((crawl_chrome_dir / "browser.json").read_text())
            assert any(
                item["id"] == original_id and item["name"] == "archivewebpage"
                for item in current["extensions"]
            )
        yield env, crawl_chrome_dir, tab_processes
    finally:
        for tab_process in tab_processes:
            _stop_tab_process(tab_process)
        kill_chromium_session(launch_process, crawl_chrome_dir)


def _start_snapshot_recording(
    root: Path,
    base_env: dict[str, str],
    tab_processes: list[subprocess.Popen[str]],
    *,
    snapshot_id: str,
    url: str,
) -> tuple[Path, dict[str, str]]:
    snapshot_dir = root / snapshot_id
    chrome_dir = snapshot_dir / "chrome"
    chrome_dir.mkdir(parents=True)
    env = base_env | {"SNAP_DIR": str(snapshot_dir)}
    tab_processes.append(
        launch_snapshot_tab(
            snapshot_chrome_dir=chrome_dir,
            tab_env=env,
            test_url=url,
            snapshot_id=snapshot_id,
            crawl_id="test-archivewebpage-lifecycle",
        ),
    )
    start = _run_start_hook(snapshot_dir, env, url)
    assert start.returncode == 0, (
        f"AWP start failed for {url}:\nstdout={start.stdout}\nstderr={start.stderr}"
    )
    navigate = _run_navigate_hook(snapshot_dir, env, url)
    assert navigate.returncode == 0, (
        f"Chrome navigation failed for {url}:\n"
        f"stdout={navigate.stdout}\nstderr={navigate.stderr}"
    )
    return snapshot_dir, env


@pytest.mark.parametrize(
    "archivewebpage_crawl",
    [{"CHROME_ARGS_EXTRA": json.dumps(["--js-flags=--random-seed=12345"])}],
    indirect=True,
)
def test_worker_restart_preserves_seeded_collection_identities(
    archivewebpage_crawl,
    httpserver,
    tmp_path,
):
    """A restarted MV3 worker must not reuse a persistent collection identity."""
    body = b"<!doctype html><h1>Original seeded capture stays intact</h1>"
    httpserver.expect_request("/").respond_with_data(body, content_type="text/html")
    httpserver.expect_request("/favicon.ico").respond_with_data(b"", status=204)
    url = httpserver.url_for("/")
    env, crawl_chrome_dir, tab_processes = archivewebpage_crawl
    first, first_env = _start_snapshot_recording(
        tmp_path,
        env,
        tab_processes,
        snapshot_id="before-worker-restart",
        url=url,
    )
    first_state = json.loads((first / "archivewebpage/recording.json").read_text())
    assert (
        json.loads((crawl_chrome_dir / "browser.json").read_text())["random_seed"]
        == 12345
    )
    script = r"""
const fs = require('fs');
const utils = require(process.argv[1]);
const awp = require(process.argv[2]);
(async () => {
  const {browser, page} = await utils.connectToPage({chromeSessionDir: process.argv[3]});
  try {
    const {id} = awp.resolveAwpExtension(process.argv[3]);
    const helper = await awp.openAwpHelperTab(browser, id, 10000);
    try {
      const state = await helper.evaluate(async ({collId, tabId, stop}) => {
        if (stop) {
          // Stop through AWP's normal UI protocol, retaining the unexported
          // collection exactly as a worker restart between captures would.
          const port = chrome.runtime.connect({name: 'popup-port'});
          try {
            await new Promise(resolve => {
              let stopping = false;
              port.onMessage.addListener(message => {
                if (message?.type !== 'status') return;
                if (!stopping && message.recording) {
                  stopping = true;
                  port.postMessage({type: 'stopRecording'});
                } else if (stopping && !message.recording) resolve();
              });
              port.postMessage({type: 'startUpdates', tabId});
            });
          } finally { port.disconnect(); }
        }
        const index = await fetch('/w/api/coll-index');
        if (!index.ok) throw new Error(`Collection list failed: ${index.status}`);
        const archive = await fetch(`/w/api/c/${encodeURIComponent(collId)}/dl?format=wacz&pages=all&filename=preserved`);
        if (!archive.ok) throw new Error(`Collection export failed: ${archive.status}`);
        return {collections: await index.json(), bytes: Array.from(new Uint8Array(await archive.arrayBuffer()))};
      }, {collId: process.argv[4], tabId: Number(process.argv[5]), stop: process.argv[6] === 'restart'});
      fs.writeFileSync(process.argv[7], Buffer.from(state.bytes));
      console.log(JSON.stringify({extensionId: id, collections: state.collections}));
    } finally { await helper.close(); }
    if (process.argv[6] === 'restart') {
      const worker = browser.targets().find(target => target.type() === 'service_worker' && target.url() === `chrome-extension://${id}/bg.js`);
      if (!worker) throw new Error('Actual AWP service worker is missing');
      const stopped = new Promise(resolve => browser.on('targetdestroyed', target => { if (target === worker) resolve(); }));
      const control = await page.target().createCDPSession();
      try {
        await control.send('ServiceWorker.enable');
        await control.send('ServiceWorker.stopAllWorkers');
        await stopped;
      } finally { await control.detach(); }
    }
  } finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""

    def inspect(snapshot_dir, snapshot_env, *, restart):
        archive = tmp_path / ("before.wacz" if restart else "after.wacz")
        result = subprocess.run(
            [
                env["NODE_BINARY"],
                "-e",
                script,
                str(CHROME_UTILS),
                str(AWP_INTERNAL),
                str(snapshot_dir / "chrome"),
                first_state["collId"],
                str(first_state["chromeTabId"]),
                "restart" if restart else "read",
                str(archive),
            ],
            env=snapshot_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        with zipfile.ZipFile(archive) as wacz:
            assert wacz.testzip() is None
            assert body in gzip.decompress(wacz.read("archive/data.warc.gz"))
        return json.loads(result.stdout)

    before = inspect(first, first_env, restart=True)
    lost = _run_stop_hook(first, first_env, url)
    lost_result = parse_jsonl_output(lost.stdout)
    assert lost.returncode != 0, lost.stderr
    assert lost_result is not None and lost_result["status"] == "failed", lost.stdout
    assert (
        f"recorder no longer exists for tab {first_state['chromeTabId']}" in lost.stderr
    )
    assert "phase=export started" not in lost.stderr
    assert not (first / "archivewebpage/archivewebpage.wacz").exists()

    second = tmp_path / "after-worker-restart"
    (second / "chrome").mkdir(parents=True)
    second_env = env | {"SNAP_DIR": str(second)}
    tab_processes.append(
        launch_snapshot_tab(
            snapshot_chrome_dir=second / "chrome",
            tab_env=second_env,
            test_url=url,
            snapshot_id=second.name,
            crawl_id="test-archivewebpage-lifecycle",
        ),
    )
    start = _run_start_hook(second, second_env, url)
    after = inspect(second, second_env, restart=False)
    # An explicit V8 seed resets Math.random in a restarted worker. Collection
    # IDs outlive that worker: both original metadata and actual WARC bytes must
    # survive, rather than accepting a reused ID merely to satisfy the handshake.
    before_titles = {
        coll["id"]: coll["title"] for coll in before["collections"]["colls"]
    }
    after_titles = {coll["id"]: coll["title"] for coll in after["collections"]["colls"]}
    assert before["extensionId"] == after["extensionId"]
    assert (
        json.loads((crawl_chrome_dir / "browser.json").read_text())["random_seed"]
        == 12345
    )
    assert before_titles.items() <= after_titles.items(), (before, after, start.stderr)
    assert start.returncode == 0, start.stderr
    second_state = json.loads((second / "archivewebpage/recording.json").read_text())
    assert second_state["collId"] not in before_titles
    assert second_state["collId"] in after_titles


def _open_child_target(snapshot_chrome_dir: Path, env: dict[str, str]) -> str:
    script = r"""
const chromeUtils = require(process.argv[1]);
const chromeSessionDir = process.argv[2];

(async () => {
  const puppeteer = chromeUtils.resolvePuppeteerModule();
  const { browser, page } = await chromeUtils.connectToPage({
    chromeSessionDir,
    timeoutMs: 10000,
    requireTargetId: true,
    puppeteer,
  });
  try {
    const existingTargetIds = new Set(
      browser.targets().map((target) => chromeUtils.getTargetIdFromTarget(target))
    );
    const childTargetPromise = browser.waitForTarget(
      (target) =>
        target.type() === "page" &&
        !existingTargetIds.has(chromeUtils.getTargetIdFromTarget(target)),
      { timeout: 10000 }
    );
    const pageSession = await page.target().createCDPSession();
    try {
      await pageSession.send("Runtime.evaluate", {
        expression: "window.open('about:blank', '_blank')",
        userGesture: true,
      });
    } finally {
      await pageSession.detach();
    }
    const childTarget = await childTargetPromise;
    const targetId = chromeUtils.getTargetIdFromTarget(childTarget);
    if (!targetId) throw new Error("Child tab has no CDP target id");
    process.stdout.write(targetId);
  } finally {
    await browser.disconnect();
  }
})().catch((error) => {
  console.error(error && (error.stack || error.message || String(error)));
  process.exit(1);
});
"""
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(snapshot_chrome_dir),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip(), result
    return result.stdout.strip()


def _read_awp_status(
    snapshot_chrome_dir: Path,
    env: dict[str, str],
    *,
    process_timeout: int = 30,
) -> AwpStatus:
    script = r"""
const chromeUtils = require(process.argv[1]);
const awpInternal = require(process.argv[2]);
const chromeSessionDir = process.argv[3];

(async () => {
  const puppeteer = chromeUtils.resolvePuppeteerModule();
  const { browser, page } = await chromeUtils.connectToPage({
    chromeSessionDir,
    timeoutMs: 10000,
    requireTargetId: true,
    puppeteer,
  });
  try {
    const { id: extensionId } = awpInternal.resolveAwpExtension(chromeSessionDir);
    if (!extensionId) throw new Error("ArchiveWeb.page extension is not loaded");
    const helperPage = await awpInternal.openAwpHelperTab(browser, extensionId, 10000);
    try {
      const tabId = await awpInternal.getChromeTabIdForPage(helperPage, page);
      const status = await helperPage.evaluate(async (targetTabId) => {
        const port = document.querySelector("wr-popup-viewer")?.port;
        if (!port) throw new Error("AWP popup port is not ready");
        return await new Promise((resolve, reject) => {
          let recordingStatus = null;
          let collections = [];
          const timeout = setTimeout(() => {
            port.onMessage.removeListener(onMessage);
            reject(new Error("Timed out waiting for AWP recording status"));
          }, 10000);
          const onMessage = (message) => {
            if (message?.type === "collections" && Array.isArray(message.collections)) {
              collections = message.collections;
            } else if (message?.type === "status" && message.recording === true) {
              recordingStatus = message;
            }
            const collection = recordingStatus
              ? collections.find((item) => item.id === recordingStatus.collId)
              : null;
            if (!recordingStatus || !collection) return;
            clearTimeout(timeout);
            port.onMessage.removeListener(onMessage);
            resolve({ ...recordingStatus, collectionTitle: collection.title });
          };
          port.onMessage.addListener(onMessage);
          port.postMessage({ type: "startUpdates", tabId: targetTabId });
        });
      }, tabId);
      process.stdout.write(JSON.stringify(status));
    } finally {
      await helperPage.close({ runBeforeUnload: false }).catch(() => {});
    }
  } finally {
    await browser.disconnect();
  }
})().catch((error) => {
  console.error(error && (error.stack || error.message || String(error)));
  process.exit(1);
});
"""
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(AWP_INTERNAL),
            str(snapshot_chrome_dir),
        ],
        capture_output=True,
        text=True,
        timeout=process_timeout,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    status = json.loads(result.stdout)
    assert status["type"] == "status"
    assert isinstance(status["recording"], bool)
    assert isinstance(status["collId"], str)
    assert isinstance(status["collectionTitle"], str)
    assert isinstance(status.get("numUrls"), int), status
    assert isinstance(status.get("numPages"), int), status
    assert isinstance(status.get("sizeTotal"), int), status
    return AwpStatus(
        type=status["type"],
        recording=status["recording"],
        collId=status["collId"],
        collectionTitle=status["collectionTitle"],
        numUrls=status["numUrls"],
        numPages=status["numPages"],
        sizeTotal=status["sizeTotal"],
    )


def _select_new_collection_after_queued_updates(
    snapshot_chrome_dir: Path,
    env: dict[str, str],
    collection_title: str,
) -> tuple[str, str]:
    script = r"""
const chromeUtils = require(process.argv[1]);
const awpInternal = require(process.argv[2]);
const chromeSessionDir = process.argv[3];
const collectionTitle = process.argv[4];

(async () => {
  const puppeteer = chromeUtils.resolvePuppeteerModule();
  const { browser, page } = await chromeUtils.connectToPage({
    chromeSessionDir,
    timeoutMs: 10000,
    requireTargetId: true,
    puppeteer,
  });
  try {
    const { id: extensionId } = awpInternal.resolveAwpExtension(chromeSessionDir);
    if (!extensionId) throw new Error("ArchiveWeb.page extension is not loaded");
    const helperPage = await awpInternal.openAwpHelperTab(browser, extensionId, 10000);
    try {
      const tabId = await awpInternal.getChromeTabIdForPage(helperPage, page);
      const messages = await helperPage.evaluate(
        async ({ targetTabId, collectionTitle }) => {
          const port = document.querySelector("wr-popup-viewer")?.port;
          if (!port) throw new Error("AWP popup port is not ready");
          const queue = [];
          const waiters = [];
          let collectionsSeen = 0;
          let markSecondCollectionsQueued;
          const secondCollectionsQueued = new Promise((resolve) => {
            markSecondCollectionsQueued = resolve;
          });
          port.onMessage.addListener((message) => {
            if (message?.type === "collections") {
              collectionsSeen += 1;
              if (collectionsSeen === 2) markSecondCollectionsQueued();
            }
            const waiterIndex = waiters.findIndex(({ predicate }) =>
              predicate(message)
            );
            if (waiterIndex === -1) {
              queue.push(message);
              return;
            }
            const [waiter] = waiters.splice(waiterIndex, 1);
            clearTimeout(waiter.timeout);
            waiter.resolve(message);
          });
          function waitFor(predicate) {
            return new Promise((resolve, reject) => {
              const queuedIndex = queue.findIndex(predicate);
              if (queuedIndex !== -1) {
                resolve(queue.splice(queuedIndex, 1)[0]);
                return;
              }
              const waiter = { predicate, resolve, timeout: null };
              waiter.timeout = setTimeout(
                () => reject(new Error("Timed out waiting for AWP message")),
                10000
              );
              waiters.push(waiter);
            });
          }

          // These are two genuine AWP responses on the same popup port, not
          // synthesized messages. Consuming only the first leaves exactly the
          // stale collections reply that the loaded popup UI can leave ahead
          // of the hook's newColl response during a busy crawl.
          port.postMessage({ type: "startUpdates", tabId: targetTabId });
          port.postMessage({ type: "startUpdates", tabId: targetTabId });
          await waitFor((message) => message?.type === "collections");
          await secondCollectionsQueued;

          port.postMessage({ type: "newColl", title: collectionTitle });
          const created = await waitFor(
            (message) =>
              message?.type === "collections" &&
              message.collections?.some(
                (item) => item.title === collectionTitle
              )
          );
          return [
            ...queue.filter((message) => message?.type === "collections"),
            created,
          ];
        },
        { targetTabId: tabId, collectionTitle }
      );
      const selected = messages.find((message) =>
        Boolean(
          awpInternal.resolveCreatedCollectionId(message, collectionTitle)
        )
      );
      const selectedId = awpInternal.resolveCreatedCollectionId(
        selected,
        collectionTitle
      );
      const created = messages.find((message) =>
        message.collections?.some((item) => item.title === collectionTitle)
      );
      const matchingId = created.collections.find(
        (item) => item.title === collectionTitle
      ).id;
      process.stdout.write(JSON.stringify({ selectedId, matchingId }));
    } finally {
      await helperPage.close({ runBeforeUnload: false }).catch(() => {});
    }
  } finally {
    await browser.disconnect();
  }
})().catch((error) => {
  console.error(error && (error.stack || error.message || String(error)));
  process.exit(1);
});
"""
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(AWP_INTERNAL),
            str(snapshot_chrome_dir),
            collection_title,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    selected = json.loads(result.stdout)
    assert isinstance(selected, dict)
    assert isinstance(selected.get("selectedId"), str)
    assert isinstance(selected.get("matchingId"), str)
    typed_selection = CollectionSelection(
        selectedId=selected["selectedId"],
        matchingId=selected["matchingId"],
    )
    return typed_selection["selectedId"], typed_selection["matchingId"]


def _publish_child_snapshot_session(
    crawl_chrome_dir: Path,
    child_chrome_dir: Path,
    child_target_id: str,
    env: dict[str, str],
) -> None:
    child_chrome_dir.mkdir(parents=True)
    chrome_runtime_dir(child_chrome_dir, env).mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        chrome_runtime_dir(crawl_chrome_dir, env) / "chrome.pid",
        chrome_runtime_dir(child_chrome_dir, env) / "chrome.pid",
    )
    for file_name in ("browser.json", "cdp_url.txt"):
        shutil.copy2(crawl_chrome_dir / file_name, child_chrome_dir / file_name)
    (child_chrome_dir / "target_id.txt").write_text(f"{child_target_id}\n")
    (child_chrome_dir / "url.txt").write_text("about:blank\n")
    wait_for_chrome_session_state(
        child_chrome_dir,
        env=env,
        require_target_id=True,
        require_browser_ready=True,
        require_connectable=True,
    )


@pytest.mark.parametrize("inherited", [False, True])
def test_start_preserves_blank_document_and_other_tab_cache(
    archivewebpage_crawl,
    httpserver_ipv4,
    tmp_path,
    inherited,
):
    """Starting the recorder must leave navigation to Chrome and other tabs alone."""
    env, crawl_chrome_dir, tab_processes = archivewebpage_crawl
    httpserver_ipv4.expect_request("/").respond_with_data(
        "<title>ArchiveWeb.page</title>",
        content_type="text/html",
    )
    httpserver_ipv4.expect_request("/cached").respond_with_data(
        b"cached",
        headers={"Cache-Control": "public, max-age=3600"},
    )
    httpserver_ipv4.expect_request("/favicon.ico").respond_with_data("", status=204)
    url = httpserver_ipv4.url_for("/")
    snapshot = tmp_path / "before-navigation"
    chrome = snapshot / "chrome"
    output = snapshot / "archivewebpage"
    output.mkdir(parents=True)
    snapshot_env = env | {"SNAP_DIR": str(snapshot)}
    if inherited:
        opener, opener_env = _start_snapshot_recording(
            tmp_path,
            env,
            tab_processes,
            snapshot_id="opener",
            url=url,
        )
        child_id = _open_child_target(opener / "chrome", opener_env)
        _publish_child_snapshot_session(
            crawl_chrome_dir,
            chrome,
            child_id,
            snapshot_env,
        )
        assert _read_awp_status(chrome, snapshot_env)["recording"] is True
    else:
        chrome.mkdir()
        tab_processes.append(
            launch_snapshot_tab(
                snapshot_chrome_dir=chrome,
                tab_env=snapshot_env,
                test_url=url,
                snapshot_id=snapshot.name,
                crawl_id="test-archivewebpage-lifecycle",
            ),
        )
    script = r"""
const utils = require(process.argv[1]);
const {execFile} = require('node:child_process');
(async () => {
  const {browser, page} = await utils.connectToPage({
    chromeSessionDir:process.argv[2], requireTargetId:true,
  });
  try {
    // A new visible tab would itself inherit the opener's recorder and disable caching.
    const other = await utils.openHiddenPage(browser, 'about:blank', 10000);
    await other.goto(process.argv[4]);
    // only-if-cached rejects on a missing entry instead of fetching it again.
    const cached = cache => other.evaluate(cache =>
      fetch('/cached', {cache, mode:'same-origin'}).then(
        async response => response.ok && (await response.text()) === 'cached',
        () => false
      ), cache);
    if (!await cached('default') || !await cached('only-if-cached')) throw new Error('Cold cache');
    const session = await page.createCDPSession();
    const loader = async () => (await session.send('Page.getFrameTree')).frameTree.frame.loaderId;
    const before = await loader();
    await require('node:util').promisify(execFile)(process.argv[3], ['--url='+process.argv[4]]);
    console.log(JSON.stringify({sameDocument:before === await loader(), cached:await cached('only-if-cached')}));
  } finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(chrome),
            str(ARCHIVEWEBPAGE_START_HOOK),
            url,
        ],
        cwd=output,
        env=snapshot_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"sameDocument": True, "cached": True}
    status = _read_awp_status(chrome, snapshot_env)
    assert status["recording"] is True
    assert (
        status["collId"]
        == json.loads((output / "recording.json").read_text())["collId"]
    )


def test_helper_popup_is_ready_without_taking_recorded_tab_focus(
    archivewebpage_crawl,
    chrome_test_url,
    tmp_path,
):
    """Concurrent helper tabs must work without hiding the recorded page."""
    env, _crawl_chrome_dir, tab_processes = archivewebpage_crawl
    snapshot_dir, snapshot_env = _start_snapshot_recording(
        tmp_path,
        env,
        tab_processes,
        snapshot_id="background-helper",
        url=chrome_test_url,
    )
    script = r"""
const chromeUtils = require(process.argv[1]);
const awpInternal = require(process.argv[2]);
const chromeSessionDir = process.argv[3];

(async () => {
  const { browser, page } = await chromeUtils.connectToPage({
    chromeSessionDir,
    timeoutMs: 10000,
    requireTargetId: true,
    puppeteer: chromeUtils.resolvePuppeteerModule(),
  });
  try {
    await page.bringToFront();
    const { id } = awpInternal.resolveAwpExtension(chromeSessionDir);
    const helper = await awpInternal.openAwpHelperTab(browser, id, 5000);
    try {
      // The recorder owns its port. Loading the interactive popup here
      // would start a second subscription and parse its whole UI.
      const recorder = await awpInternal.openAwpHelperTab(browser, id, 5000, {requirePopupPort: false});
      const scripts = await recorder.evaluate(() => document.scripts.length);
      await recorder.close();
      process.stdout.write(JSON.stringify({
        scripts,
        recordedVisibility: await page.evaluate(() => document.visibilityState),
        helper: await helper.evaluate(() => ({
          visibility: document.visibilityState,
          portReady: Boolean(document.querySelector("wr-popup-viewer")?.port),
        })),
      }));
    } finally {
      await helper.close();
    }
  } finally {
    await browser.disconnect();
  }
})().catch((error) => {
  console.error(error.stack || error.message);
  process.exitCode = 1;
});
"""
    result = subprocess.run(
        [
            snapshot_env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(AWP_INTERNAL),
            str(snapshot_dir / "chrome"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=snapshot_env,
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed["recordedVisibility"] == "visible", observed
    assert observed["scripts"] == 0, observed
    assert observed["helper"] == {"visibility": "hidden", "portReady": True}, observed


@pytest.mark.parametrize("close_newer", [False, True])
@pytest.mark.parametrize(
    "archivewebpage_crawl",
    [{}, {"SEED_UNPATCHED_AWP": "true"}],
    indirect=True,
)
def test_closing_popup_keeps_other_recorder_status_port(
    archivewebpage_crawl,
    chrome_test_url,
    tmp_path,
    close_newer,
):
    """Closing either popup must preserve the remaining recorder subscriber."""
    env, _crawl_chrome_dir, tab_processes = archivewebpage_crawl
    snapshot_dir, snapshot_env = _start_snapshot_recording(
        tmp_path,
        env,
        tab_processes,
        snapshot_id="popup-port-owner",
        url=chrome_test_url,
    )
    script = r"""
const chromeUtils = require(process.argv[1]);
const awpInternal = require(process.argv[2]);
(async () => {
  const { browser, page } = await chromeUtils.connectToPage({
    chromeSessionDir: process.argv[3],
    timeoutMs: 10000,
    requireTargetId: true,
    puppeteer: chromeUtils.resolvePuppeteerModule(),
  });
  const helpers = [];
  try {
    const { id } = awpInternal.resolveAwpExtension(process.argv[3]);
    const readStatus = (helper, stop = false) => helper.evaluate(
      ({ tabId, stop }) => new Promise((resolve, reject) => {
        const port = document.querySelector("wr-popup-viewer").port;
        const timeout = setTimeout(() => {
          port.onMessage.removeListener(onMessage);
          reject(new Error("Recorder status port was lost after closing the older popup"));
        }, 10000);
        const onMessage = (message) => {
          if (message?.type !== "status" || message.recording !== !stop) return;
          clearTimeout(timeout);
          port.onMessage.removeListener(onMessage);
          resolve(message);
        };
        port.onMessage.addListener(onMessage);
        port.postMessage(stop ? { type: "stopRecording" } : { type: "startUpdates", tabId });
      }),
      { tabId, stop }
    );
    await page.bringToFront();
    const older = await awpInternal.openAwpHelperTab(browser, id, 10000);
    helpers.push(older);
    const tabId = await awpInternal.getChromeTabIdForPage(older, page);
    const olderStatus = await readStatus(older);
    const current = await awpInternal.openAwpHelperTab(browser, id, 10000);
    helpers.push(current);
    const currentStatus = await readStatus(current);
    const closeNewer = process.argv[4] === "true";
    await (closeNewer ? current : older).close();
    const stopped = await readStatus(closeNewer ? older : current, true);
    process.stdout.write(JSON.stringify({ olderStatus, currentStatus, stopped }));
  } finally {
    for (const helper of helpers) await helper.close().catch(() => {});
    await browser.disconnect();
  }
})().catch((error) => {
  console.error(error.stack || error.message);
  process.exitCode = 1;
});
"""
    result = subprocess.run(
        [
            snapshot_env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(AWP_INTERNAL),
            str(snapshot_dir / "chrome"),
            str(close_newer).lower(),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=snapshot_env,
    )
    assert result.returncode == 0, result.stderr
    statuses = json.loads(result.stdout)
    assert statuses["olderStatus"]["recording"] is True
    assert statuses["currentStatus"]["recording"] is True
    assert statuses["stopped"]["recording"] is False
    assert len({status["collId"] for status in statuses.values()}) == 1


def test_start_recording_subscribes_if_recorder_appeared_after_start_updates(
    archivewebpage_crawl,
    httpserver,
    tmp_path,
):
    """A genuine intervening recorder must not strand an earlier popup port."""
    body = b"<!doctype html><h1>Keep the intervening recorder's exact response</h1>"
    httpserver.expect_request("/").respond_with_data(body, content_type="text/html")
    httpserver.expect_request("/favicon.ico").respond_with_data(b"", status=204)
    url = httpserver.url_for("/")
    env, _crawl_chrome_dir, tab_processes = archivewebpage_crawl
    chrome_dir = tmp_path / "new-target/chrome"
    chrome_dir.mkdir(parents=True)
    tab_env = env | {"SNAP_DIR": str(chrome_dir.parent)}
    tab_processes.append(
        launch_snapshot_tab(
            snapshot_chrome_dir=chrome_dir,
            tab_env=tab_env,
            test_url=url,
            snapshot_id="new-target",
            crawl_id="test-archivewebpage-lifecycle",
        ),
    )
    script = r"""
const utils = require(process.argv[1]);
const awp = require(process.argv[2]);
const fs = require('fs');
(async () => {
  const {browser, page} = await utils.connectToPage({chromeSessionDir: process.argv[3]});
  let helper;
  try {
    await page.goto(process.argv[4]);
    const {id} = awp.resolveAwpExtension(process.argv[3]);
    helper = await awp.openAwpHelperTab(browser, id, 10000);
    const tabId = await awp.getChromeTabIdForPage(helper, page);
    const statuses = await helper.evaluate(async ({tabId}) => {
      const earlier = chrome.runtime.connect({name: 'popup-port'});
      const intervening = chrome.runtime.connect({name: 'popup-port'});
      const before = [];
      let phase = 'subscribe';
      earlier.onMessage.addListener(message => {
        if (message.type === 'status') before.push(message);
      });
      const exchange = (port, request, type, recording = null, minUrls = 0) => new Promise((resolve, reject) => {
        const listener = message => {
          if (message.type !== type) return;
          if (recording !== null && message.recording !== recording && !message.failureMsg) return;
          if (message.recording && message.numUrls < minUrls) return;
          clearTimeout(timer); port.onMessage.removeListener(listener); resolve(message);
        };
        const timer = setTimeout(() => {
          port.onMessage.removeListener(listener);
          reject(new Error(`No ${type} reply to ${request.type} (${phase})`));
        }, 2500);
        port.onMessage.addListener(listener); port.postMessage(request);
      });
      try {
        const initial = await exchange(earlier, {type: 'startUpdates', tabId}, 'collections');
        const collId = initial.collections[0].id;
        await exchange(intervening, {type: 'startUpdates', tabId}, 'collections');
        if (before.length) throw new Error('The test target already had a recorder');
        phase = 'intervening recorder';
        const other = await exchange(intervening, {type: 'startRecording', collId}, 'status', true, 1);
        if (!other.recording) throw new Error(`The intervening recorder did not start: ${other.failureMsg}`);
        // Both commands are real extension requests. The earlier subscription
        // predates the recorder, just as a tab can acquire an inherited recorder
        // while its snapshot hook is creating its fresh collection.
        phase = 'earlier requester';
        const own = await exchange(earlier, {type: 'startRecording', collId}, 'status', true);
        phase = 'earlier requester stop';
        const stopped = await exchange(earlier, {type: 'stopRecording'}, 'status', false);
        return {other, own, stopped};
      } finally { earlier.disconnect(); intervening.disconnect(); }
    }, {tabId});
    const bytes = await helper.evaluate(async collId => {
      const response = await fetch(`/w/api/c/${encodeURIComponent(collId)}/dl?format=wacz&pages=all&filename=preserved`);
      if (!response.ok) throw new Error(`Export failed: ${response.status}`);
      return Array.from(new Uint8Array(await response.arrayBuffer()));
    }, statuses.own.collId);
    fs.writeFileSync(process.argv[5], Buffer.from(bytes));
    console.log(JSON.stringify(statuses));
  } finally {
    await helper?.close(); await browser.disconnect();
  }
})().catch(error => { console.error(error.stack); process.exitCode = 1; });
"""
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(AWP_INTERNAL),
            str(chrome_dir),
            url,
            str(tmp_path / "preserved.wacz"),
        ],
        env=tab_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    statuses = json.loads(result.stdout)
    assert statuses["other"]["recording"] is True
    assert statuses["other"]["numUrls"] >= 1
    assert statuses["own"]["recording"] is True
    assert statuses["stopped"]["recording"] is False
    assert len({status["collId"] for status in statuses.values()}) == 1
    with zipfile.ZipFile(tmp_path / "preserved.wacz") as wacz:
        assert body in gzip.decompress(wacz.read("archive/data.warc.gz"))


@pytest.fixture
def awp_extension_events(archivewebpage_crawl, tmp_path):
    """Observe actual extension failures during the concurrent startup regression."""
    env, crawl_chrome_dir, _tab_processes = archivewebpage_crawl
    events = tmp_path / "awp-extension-events.jsonl"
    ready = tmp_path / "awp-observer-ready"
    script = r"""
const fs = require('fs');
const utils = require(process.argv[1]);
const awp = require(process.argv[2]);
(async () => {
  const endpoint = await utils.getBrowserCdpUrl(process.argv[3], {requireTargetId: false});
  const browser = await utils.connectToBrowserEndpoint(utils.resolvePuppeteerModule(), endpoint);
  const {id} = awp.resolveAwpExtension(process.argv[3]);
  if (!id) throw new Error('ArchiveWeb.page extension identity is missing');
  const started = Date.now();
  const write = (event, target, data = {}) => fs.appendFileSync(process.argv[4], JSON.stringify({
    elapsed_ms: Date.now() - started, event, target: utils.getTargetIdFromTarget(target),
    url: target.url(), type: target.type(), data,
  }) + '\n');
  const observe = async target => {
    if (!target.url().startsWith(`chrome-extension://${id}/`)) return;
    write('target', target);
    const session = await target.createCDPSession();
    for (const name of ['Runtime.exceptionThrown', 'Runtime.consoleAPICalled']) {
      session.on(name, data => write(name, target, data));
    }
    await session.send('Runtime.enable');
  };
  browser.on('targetcreated', target => {
    observe(target).catch(error => write('observer error', target, {message: error.message}));
  });
  browser.on('targetdestroyed', target => {
    if (target.url().startsWith(`chrome-extension://${id}/`)) write('destroyed', target);
  });
  await Promise.all(browser.targets().map(observe));
  fs.writeFileSync(process.argv[5], 'ready');
  process.on('SIGTERM', () => { browser.disconnect(); process.exit(0); });
})().catch(error => { console.error(error); process.exit(1); });
"""
    with (tmp_path / "awp-observer.log").open("w") as log:
        observer = subprocess.Popen(
            [
                env["NODE_BINARY"],
                "-e",
                script,
                str(CHROME_UTILS),
                str(AWP_INTERNAL),
                str(crawl_chrome_dir),
                str(events),
                str(ready),
            ],
            cwd=tmp_path,
            env=env,
            stdout=log,
            stderr=log,
            text=True,
        )
        try:
            wait_for_file(ready, process=observer)
            yield events
        finally:
            observer.terminate()
            observer.wait(timeout=15)
            if events.exists():
                print(events.read_text())


def test_cowpig_recording_survives_overlapping_snapshot_lifecycles(
    archivewebpage_crawl,
    chrome_test_url,
    tmp_path,
    awp_extension_events,
):
    """AWP must retain the exact Cowpig target until its stop hook completes.

    WHY: the real depth=1 crawl lost this target while its tab-owner daemon was
    still alive, then stop failed in Target.attachToTarget. Three sibling
    snapshots were recording in the same crawl browser at that moment, so this
    regression preserves that overlap and exercises the actual AWP/Chrome
    hooks instead of manufacturing a closed target or protocol exception.
    """
    env, _crawl_chrome_dir, tab_processes = archivewebpage_crawl
    cases = (
        ("cowpig", "https://cowpig.github.io/about/"),
        ("sibling-one", f"{chrome_test_url}#sibling-one"),
        ("sibling-two", f"{chrome_test_url}#sibling-two"),
        ("sibling-three", f"{chrome_test_url}#sibling-three"),
    )
    snapshots_root = tmp_path / "overlapping-snapshots"
    with ThreadPoolExecutor(max_workers=len(cases)) as executor:
        runs = list(
            executor.map(
                lambda case: _start_snapshot_recording(
                    snapshots_root,
                    env,
                    tab_processes,
                    snapshot_id=case[0],
                    url=case[1],
                ),
                cases,
            ),
        )

    cowpig_dir, cowpig_env = runs[0]
    stop = _run_stop_hook(cowpig_dir, cowpig_env, cases[0][1])
    assert stop.returncode == 0, (
        "Cowpig AWP stop lost a live lifecycle-owned target:\n"
        f"stdout={stop.stdout}\nstderr={stop.stderr}"
    )
    result = parse_jsonl_output(stop.stdout)
    assert result is not None and result["num_urls"] > 0, (stop.stdout, stop.stderr)
    assert (cowpig_dir / "archivewebpage" / "archivewebpage.wacz").stat().st_size > 0


def test_concurrent_stops_each_publish_their_exact_wacz(
    archivewebpage_crawl,
    tmp_path,
):
    """Two simultaneous AWP exports must not lose either completed download.

    WHY: the real nicksweeting.com and nicksweeting.com/ snapshots reached the
    stop hook 46ms apart. Chrome reported the second unique download complete,
    but its expected file did not exist in the shared persona download dir.
    These are the same two URLs, one browser, two tabs, two collections, and
    concurrent real stop/export hooks that produced the ENOENT.
    """
    env, _crawl_chrome_dir, tab_processes = archivewebpage_crawl
    cases = (
        ("nicksweeting-no-slash", "https://nicksweeting.com"),
        ("nicksweeting-slash", "https://nicksweeting.com/"),
    )
    snapshots_root = tmp_path / "concurrent-export-snapshots"
    with ThreadPoolExecutor(max_workers=len(cases)) as executor:
        runs = list(
            executor.map(
                lambda case: _start_snapshot_recording(
                    snapshots_root,
                    env,
                    tab_processes,
                    snapshot_id=case[0],
                    url=case[1],
                ),
                cases,
            ),
        )
    # Observe real browser targets while the real hook subprocesses export.
    # A blank export tab is eligible for AWP's automatic recording/reload,
    # competing with the WACZ navigation while another recorder is active.
    script = r"""
const chromeUtils = require(process.argv[1]);
const {execFile} = require("node:child_process");
const path = require("node:path");
(async () => {
  const {browser} = await chromeUtils.connectToPage({chromeSessionDir: process.argv[2]});
  const targets = [];
  const observe = target => {
    if (target.type() === "page") targets.push(target.url());
  };
  browser.on("targetcreated", observe);
  browser.on("targetchanged", observe);
  try {
    const stops = await Promise.all(JSON.parse(process.argv[4]).map(({snapshot, url}) =>
      new Promise(resolve => execFile(process.argv[3], [`--url=${url}`], {
        cwd: path.join(snapshot, "archivewebpage"),
        env: {...process.env, SNAP_DIR: snapshot},
        timeout: 60000,
      }, (error, stdout, stderr) => resolve({code: error?.code ?? 0, stdout, stderr})))
    ));
    console.log(JSON.stringify({stops, targets}));
  } finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    observed = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(runs[0][0] / "chrome"),
            str(ARCHIVEWEBPAGE_STOP_HOOK),
            json.dumps(
                [
                    {"snapshot": str(run[0]), "url": case[1]}
                    for case, run in zip(cases, runs, strict=True)
                ],
            ),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=70,
    )
    assert observed.returncode == 0, observed.stderr
    payload = json.loads(observed.stdout)
    assert "about:blank" not in payload["targets"], payload
    stops = [
        subprocess.CompletedProcess([], item["code"], item["stdout"], item["stderr"])
        for item in payload["stops"]
    ]

    for case, run, stop in zip(cases, runs, stops, strict=True):
        assert stop.returncode == 0, (
            f"Concurrent AWP stop failed for {case[1]}:\n"
            f"stdout={stop.stdout}\nstderr={stop.stderr}"
        )
        result = parse_jsonl_output(stop.stdout)
        assert result is not None and result["num_urls"] > 0, (
            case[1],
            stop.stdout,
            stop.stderr,
        )
        output = run[0] / "archivewebpage" / "archivewebpage.wacz"
        assert output.stat().st_size > 0


@pytest.mark.parametrize(
    "archivewebpage_crawl",
    [{"SINGLEFILE_ENABLED": "true"}],
    indirect=True,
)
def test_singlefile_helper_never_opens_a_blank_recording_tab(
    archivewebpage_crawl,
    tmp_path,
    httpserver,
):
    """Helper creation must not offer AWP a new tab to auto-record/reload."""
    env, _crawl_chrome_dir, tab_processes = archivewebpage_crawl
    httpserver.expect_request("/helper-owner").respond_with_data(
        "<!doctype html><h1>Exact helper owner content</h1>",
        content_type="text/html",
    )
    httpserver.expect_request("/favicon.ico").respond_with_data(b"", status=204)
    url = httpserver.url_for("/helper-owner")
    snapshot, hook_env = _start_snapshot_recording(
        tmp_path,
        env,
        tab_processes,
        snapshot_id="helper-owner",
        url=url,
    )
    output = snapshot / "singlefile"
    output.mkdir()
    script = r"""
const {spawn} = require('child_process');
const utils = require(process.argv[1]);
(async () => {
  const {browser} = await utils.connectToPage({chromeSessionDir: process.argv[2]});
  try {
    const client = await browser.target().createCDPSession();
    const created = [];
    client.on('Target.targetCreated', ({targetInfo}) => {
      if (targetInfo.type === 'page') created.push(targetInfo.url);
    });
    await client.send('Target.setDiscoverTargets', {discover: true});
    created.length = 0; // Existing capture tabs are not helper creations.
    const child = spawn(process.argv[3], [`--url=${process.argv[5]}`], {cwd: process.argv[4]});
    let stdout = '', stderr = '';
    child.stdout.on('data', chunk => { stdout += chunk; });
    child.stderr.on('data', chunk => { stderr += chunk; });
    const code = await new Promise((resolve, reject) => {
      child.on('error', reject); child.on('close', resolve);
    });
    await client.send('Target.getTargets'); // Drain observed creation events.
    console.log(JSON.stringify({code, stdout, stderr, created}));
  } finally { browser.disconnect(); }
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    observed = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(snapshot / "chrome"),
            str(
                CHROME_UTILS.parent.parent / "singlefile/on_Snapshot__50_singlefile.py",
            ),
            str(output),
            url,
        ],
        env=hook_env,
        capture_output=True,
        text=True,
        timeout=70,
    )
    assert observed.returncode == 0, observed.stderr
    result = json.loads(observed.stdout)
    assert result["code"] == 0, result
    assert "Exact helper owner content" in (output / "singlefile.html").read_text()
    assert result["created"], result
    assert all(url.startswith("chrome-extension://") for url in result["created"]), (
        result
    )


@pytest.mark.parametrize(
    "archivewebpage_crawl",
    [{"SINGLEFILE_ENABLED": "true"}],
    indirect=True,
)
def test_wacz_export_does_not_wait_for_another_singlefile_capture(
    archivewebpage_crawl,
    tmp_path,
    request,
):
    """A real pending SingleFile must not serialize another tab's WACZ export.

    WHY: Cabbage's two independent captures shared a browser download-policy
    lock. One timed-out SingleFile held the other snapshot's export for 87 seconds.
    Hold the stylesheet that SingleFile is embedding until the other extension
    publishes. This proves overlap without imposing an arbitrary capture delay.
    Both artifacts must retain their own page content, not merely exit cleanly.
    """
    from pytest_httpserver import HTTPServer
    from werkzeug.wrappers import Response

    env, _crawl_chrome_dir, tab_processes = archivewebpage_crawl
    # The held request must leave the other tab's favicon and WACZ traffic free.
    httpserver = HTTPServer(host="127.0.0.1", threaded=True)
    httpserver.start()
    request.addfinalizer(httpserver.stop)
    capturing = threading.Event()
    requested = threading.Event()
    release = threading.Event()

    def stylesheet(_request):
        # Chrome loads the stylesheet at navigation. SingleFile needs the bytes
        # again for its inline copy, so only that second request blocks.
        if capturing.is_set():
            requested.set()
            release.wait()
        return Response(
            "h1{letter-spacing:3.45px}",
            content_type="text/css",
            headers={"Cache-Control": "no-store"},
        )

    httpserver.expect_request("/singlefile.css").respond_with_handler(stylesheet)
    for name in ("singlefile", "wacz"):
        link = (
            '<link rel="stylesheet" href="/singlefile.css">'
            if name == "singlefile"
            else ""
        )
        httpserver.expect_request(f"/{name}").respond_with_data(
            f"<!doctype html><title>{name}</title>{link}<h1>Exact {name} capture</h1>",
            content_type="text/html",
        )
    httpserver.expect_request("/favicon.ico").respond_with_data(b"", status=204)
    runs = [
        _start_snapshot_recording(
            tmp_path,
            env,
            tab_processes,
            snapshot_id=f"parallel-{name}",
            url=httpserver.url_for(f"/{name}"),
        )
        for name in ("singlefile", "wacz")
    ]
    snapshot, singlefile_env = runs[0]
    output = snapshot / "singlefile"
    output.mkdir()
    log = tmp_path / "singlefile.stderr.log"
    hook_path = CHROME_UTILS.parent.parent / "singlefile/on_Snapshot__50_singlefile.py"
    capturing.set()
    with (
        log.open("w") as stderr,
        subprocess.Popen(
            [str(hook_path), f"--url={httpserver.url_for('/singlefile')}"],
            cwd=output,
            env=singlefile_env,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
        ) as hook,
    ):
        try:
            assert requested.wait(timeout=15), log.read_text()
            assert "phase=capture started" in log.read_text(), log.read_text()
            stopped = _run_stop_hook(
                runs[1][0],
                runs[1][1],
                httpserver.url_for("/wacz"),
            )
            exported_while_singlefile_running = hook.poll() is None
            release.set()
            (tmp_path / "wacz.stderr.log").write_text(stopped.stderr)
            stdout, _ = hook.communicate(timeout=60)
        finally:
            release.set()
            if hook.poll() is None:
                hook.terminate()
                hook.wait(timeout=10)
    assert stopped.returncode == 0, (stopped.stdout, stopped.stderr)
    assert hook.returncode == 0, (stdout, log.read_text())
    singlefile_result = parse_jsonl_output(stdout)
    wacz_result = parse_jsonl_output(stopped.stdout)
    assert (
        singlefile_result is not None and singlefile_result["status"] == "succeeded"
    ), stdout
    assert wacz_result is not None and wacz_result["status"] == "succeeded", (
        stopped.stdout
    )
    saved = (output / "singlefile.html").read_text()
    assert "Exact singlefile capture" in saved
    assert "3.45px" in saved
    with zipfile.ZipFile(runs[1][0] / "archivewebpage/archivewebpage.wacz") as archive:
        assert archive.testzip() is None
        warcs = [name for name in archive.namelist() if name.endswith(".warc.gz")]
        assert warcs
        assert any(
            b"Exact wacz capture" in gzip.decompress(archive.read(name))
            for name in warcs
        )
    assert exported_while_singlefile_running, (
        "Independent WACZ export waited for SingleFile to finish",
        stopped.stderr,
        log.read_text(),
    )


@pytest.mark.parametrize("publication_fails", [False, True])
def test_export_releases_only_its_published_recording(
    archivewebpage_crawl,
    tmp_path,
    chrome_test_url,
    publication_fails,
):
    """The exported WACZ replaces temporary recorder storage, never a sibling or failed export."""
    env, _chrome_dir, tabs = archivewebpage_crawl
    snapshot, snapshot_env = _start_snapshot_recording(
        tmp_path / "recordings",
        env,
        tabs,
        snapshot_id="export",
        url=chrome_test_url,
    )
    sibling, sibling_env = _start_snapshot_recording(
        tmp_path / "recordings",
        env,
        tabs,
        snapshot_id="recording",
        url=chrome_test_url,
    )
    state = json.loads((snapshot / "archivewebpage/recording.json").read_text())
    sibling_state = json.loads((sibling / "archivewebpage/recording.json").read_text())
    output = snapshot / "archivewebpage/archivewebpage.wacz"
    if publication_fails:
        # Real destination collision: the recorder remains the only owned copy.
        output.mkdir()
    stopped = _run_stop_hook(snapshot, snapshot_env, chrome_test_url)
    assert (stopped.returncode != 0) == publication_fails, stopped.stderr
    result = parse_jsonl_output(stopped.stdout)
    assert result is not None, stopped.stdout
    assert result["status"] == ("failed" if publication_fails else "succeeded"), result
    if not publication_fails:
        with zipfile.ZipFile(output) as archive:
            assert archive.testzip() is None
            assert "datapackage.json" in archive.namelist()

    script = r"""
const chromeUtils = require(process.argv[1]);
const awp = require(process.argv[2]);
(async () => {
  const {browser} = await chromeUtils.connectToPage({chromeSessionDir: process.argv[3]});
  try {
    const {id} = awp.resolveAwpExtension(process.argv[3]);
    const helper = await awp.openAwpHelperTab(browser, id, 10000);
    try {
      console.log(JSON.stringify(await helper.evaluate(async () => {
        const response = await fetch('/w/api/coll-index');
        if (!response.ok) throw new Error(`Collection list failed: ${response.status}`);
        return {collections: await response.json(), databases: await indexedDB.databases()};
      })));
    } finally { await helper.close(); }
  } finally { await browser.disconnect(); }
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    observed = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(AWP_INTERNAL),
            str(sibling / "chrome"),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert observed.returncode == 0, observed.stderr
    storage = json.loads(observed.stdout)
    ids = {collection["id"] for collection in storage["collections"]["colls"]}
    databases = {database["name"] for database in storage["databases"]}
    assert (state["collId"] in ids) == publication_fails, storage
    assert (f"db:{state['collId']}" in databases) == publication_fails, storage
    assert sibling_state["collId"] in ids, storage
    assert f"db:{sibling_state['collId']}" in databases, storage
    assert _read_awp_status(sibling / "chrome", sibling_env)["recording"] is True


@pytest.mark.parametrize("failure", ["held-lock", "publication"])
def test_export_failure_releases_stop_export_lock(
    archivewebpage_crawl,
    tmp_path,
    failure,
):
    """A real lock timeout or filesystem publication error must allow the next export."""
    env, _chrome_dir, tabs = archivewebpage_crawl
    url = "https://archivebox.io/tests/"
    snapshot_dir, env = _start_snapshot_recording(
        tmp_path / "export-recovery",
        env,
        tabs,
        snapshot_id="recover-export",
        url=url,
    )
    # AWP still serializes stop/export against its own extension worker. The
    # removed browser-wide download lock must not be a prerequisite for export.
    lock = Path(env["CRAWL_DIR"]) / "archivewebpage/.stop_export.lock"
    output = snapshot_dir / "archivewebpage/archivewebpage.wacz"
    if failure == "held-lock":
        owner = subprocess.Popen(
            [
                env["NODE_BINARY"],
                "-e",
                """
const {acquireSessionLock} = require(process.argv[1]);
acquireSessionLock(process.argv[2], 1000).then(release => {
  console.log('locked');
  process.stdin.once('data', () => {release(); process.stdin.pause();});
}).catch(error => {console.error(error); process.exitCode = 1;});
""",
                str(CHROME_UTILS),
                str(lock),
            ],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert owner.stdout is not None
            assert owner.stdout.readline().strip() == "locked"
            failed = _run_stop_hook(
                snapshot_dir,
                env
                | {
                    "ARCHIVEWEBPAGE_TIMEOUT": "1",
                    "ARCHIVEWEBPAGE_HOOK_BUDGET_MS": "100",
                },
                url,
            )
            assert failed.returncode != 0, failed.stdout
            assert "Timeout acquiring lock" in failed.stderr, failed.stderr
            assert "phase=lock started" in failed.stderr
            assert "phase=lock elapsed_ms=" not in failed.stderr
            assert "export_step=" not in failed.stderr
            assert not output.exists()
            assert lock.exists(), "Waiter removed the other process's lock"
        finally:
            _, stderr = owner.communicate("release", timeout=5)
            assert owner.returncode == 0, stderr
    else:
        # A real destination collision fails rename after the WACZ downloaded.
        output.mkdir()
        failed = _run_stop_hook(snapshot_dir, env, url)
        assert failed.returncode != 0, failed.stdout
        assert "EISDIR" in failed.stderr, failed.stderr
        assert "export_step=move-started" in failed.stderr
        assert "export_step=move-completed" not in failed.stderr
        assert output.is_dir()
        output.rmdir()
    failed_result = parse_jsonl_output(failed.stdout)
    assert failed_result is not None, failed.stdout
    assert failed_result["status"] == "failed", failed_result
    assert not lock.exists()
    # Lock contention failed before stopping; publication failed after stopping.
    # Neither failure may strand the AWP gate or prevent a later valid export.
    snapshot_dir, env = _start_snapshot_recording(
        tmp_path / "export-recovery",
        env,
        tabs,
        snapshot_id="next-export",
        url=url,
    )
    output = snapshot_dir / "archivewebpage/archivewebpage.wacz"
    recovered = _run_stop_hook(snapshot_dir, env, url)
    assert recovered.returncode == 0, recovered.stderr
    steps = dict(
        re.findall(r"export_step=([a-z-]+) elapsed_ms=(\d+)", recovered.stderr),
    )
    assert set(steps) == {
        "navigation-started",
        "navigation-returned",
        "browser-completed",
        "file-published",
        "move-started",
        "move-completed",
    }, recovered.stderr
    assert "phase=lock started" in recovered.stderr
    assert "phase=lock elapsed_ms=" in recovered.stderr
    assert int(steps["navigation-returned"]) >= int(steps["navigation-started"])
    assert int(steps["move-started"]) >= max(
        int(steps[name])
        for name in ("navigation-returned", "browser-completed", "file-published")
    )
    assert int(steps["move-completed"]) >= int(steps["move-started"])
    assert not lock.exists()
    with zipfile.ZipFile(output) as archive:
        assert "datapackage.json" in archive.namelist()
        assert archive.testzip() is None


def test_empty_recordings_are_classified_from_awp_collection_counts(
    archivewebpage_crawl,
    tmp_path,
):
    """Distinguish empty failed navigation from a real binary response.

    WHY: the real cookie-dilemma crawl produced a successful 2.6 KB WACZ that
    contained only WARCinfo after DNS failed. AWP's status reports URL and page
    counts, which let the stop hook reject that empty export without rejecting
    valid attachment-only captures that may have no page-index entry.
    """
    env, _crawl_chrome_dir, tab_processes = archivewebpage_crawl
    attachment_url = (
        "https://docs.monadical.com/uploads/038c6f29-0106-4064-88e2-51affe90bb83.png"
    )
    cases = (
        ("attachment-only", attachment_url, "succeeded"),
        (
            "dns-empty",
            "https://archivebox-awp-empty.invalid/",
            "failed",
        ),
    )

    for snapshot_id, url, expected_status in cases:
        snapshot_dir = tmp_path / "empty-recording-cases" / snapshot_id
        chrome_dir = snapshot_dir / "chrome"
        chrome_dir.mkdir(parents=True)
        snapshot_env = env | {"SNAP_DIR": str(snapshot_dir)}
        tab_processes.append(
            launch_snapshot_tab(
                snapshot_chrome_dir=chrome_dir,
                tab_env=snapshot_env,
                test_url=url,
                snapshot_id=snapshot_id,
                crawl_id="test-archivewebpage-lifecycle",
            ),
        )
        start = _run_start_hook(snapshot_dir, snapshot_env, url)
        assert start.returncode == 0, (start.stdout, start.stderr)
        navigate = _run_navigate_hook(snapshot_dir, snapshot_env, url)
        if snapshot_id == "dns-empty":
            assert navigate.returncode != 0, (navigate.stdout, navigate.stderr)
            navigation = json.loads(
                (snapshot_dir / "chrome" / "navigation.json").read_text(),
            )
            assert "ERR_NAME_NOT_RESOLVED" in navigation["error"]
        elif snapshot_id == "attachment-only":
            assert navigate.returncode != 0, (navigate.stdout, navigate.stderr)
            navigation = json.loads(
                (snapshot_dir / "chrome" / "navigation.json").read_text(),
            )
            assert navigation["status"] == 200
            assert navigation["content_type"] == "image/png"

        live_status = _read_awp_status(chrome_dir, snapshot_env)
        if snapshot_id == "dns-empty":
            assert live_status["numUrls"] == 0, live_status
        else:
            assert live_status["numUrls"] > 0, live_status

        stop = _run_stop_hook(snapshot_dir, snapshot_env, url)
        result = parse_jsonl_output(stop.stdout)
        assert result is not None, (stop.stdout, stop.stderr)
        assert stop.returncode == (0 if expected_status != "failed" else 1), (
            snapshot_id,
            stop.returncode,
            stop.stdout,
            stop.stderr,
        )
        assert result["status"] == expected_status, (
            snapshot_id,
            result,
            stop.stderr,
        )
        if snapshot_id == "dns-empty":
            assert "0 URLs recorded; Chrome navigation failed" in result["output_str"]
            assert "ERR_NAME_NOT_RESOLVED" in result["output_str"]
        assert result["num_urls"] == live_status["numUrls"], result
        assert result["num_pages"] == live_status["numPages"], result
        for phase in ("connect", "lock", "stop", "export"):
            assert f"phase={phase} elapsed_ms=" in stop.stderr, stop.stderr
        output = snapshot_dir / "archivewebpage" / "archivewebpage.wacz"
        assert output.is_file() and output.stat().st_size > 0
        assert result["output_size"] == output.stat().st_size
        if snapshot_id == "attachment-only":
            # A download never commits a new document. Verify the response
            # was stored without fabricating a page to satisfy the recorder.
            assert result["num_pages"] == 0, result
            with zipfile.ZipFile(output) as wacz:
                records = [
                    json.loads(line.split(" ", 2)[2])
                    for line in wacz.read("indexes/index.cdx").decode().splitlines()
                ]
                assert any(
                    entry["url"] == url
                    and entry["status"] == 200
                    and entry["mime"] == "image/png"
                    for entry in records
                ), records
                with gzip.open(wacz.open("archive/data.warc.gz")) as warc:
                    assert b"\x89PNG\r\n\x1a\n" in warc.read()


MINIMAL_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
    b"trailer<</Root 1 0 R>>\n"
    b"%%EOF\n"
)


def test_pdf_viewer_detach_still_exports_the_recorded_pdf(
    archivewebpage_crawl,
    httpserver_ipv4,
    tmp_path,
):
    """Export the PDF that AWP captured before Chrome's PDF viewer detached it.

    WHY: on the demo host, a PDF snapshot rendered in Chrome's built-in PDF
    viewer, Chrome detached AWP's chrome.debugger session, and AWP stopped
    the recorder by itself. The stop hook then failed with "recording is not
    active" and discarded a collection that already held the PDF response.
    """
    env, _crawl_chrome_dir, tab_processes = archivewebpage_crawl
    httpserver_ipv4.expect_request("/paper.pdf").respond_with_data(
        MINIMAL_PDF,
        content_type="application/pdf",
    )
    url = httpserver_ipv4.url_for("/paper.pdf")
    snapshot_dir, snapshot_env = _start_snapshot_recording(
        tmp_path,
        env,
        tab_processes,
        snapshot_id="pdf-viewer",
        url=url,
    )

    stop = _run_stop_hook(snapshot_dir, snapshot_env, url)
    result = parse_jsonl_output(stop.stdout)
    assert result is not None, (stop.stdout, stop.stderr)
    assert stop.returncode == 0, (stop.stdout, stop.stderr)
    assert result["status"] == "succeeded", (result, stop.stderr)
    # The precondition this test guards: AWP really had stopped on its own.
    assert "had already stopped" in stop.stderr, stop.stderr
    assert result["num_urls"] >= 1, result

    output = snapshot_dir / "archivewebpage" / "archivewebpage.wacz"
    assert result["output_size"] == output.stat().st_size
    with zipfile.ZipFile(output) as wacz:
        cdx_lines = wacz.read("indexes/index.cdx").decode().splitlines()
        records = [json.loads(line.split(" ", 2)[2]) for line in cdx_lines]
        pdf_records = [record for record in records if record["url"] == url]
        assert pdf_records, records
        assert pdf_records[0]["mime"] == "application/pdf", pdf_records
        assert pdf_records[0]["status"] == 200, pdf_records
        with gzip.open(wacz.open("archive/data.warc.gz")) as warc:
            assert MINIMAL_PDF in warc.read()


def test_ublock_never_replaces_the_recorded_page_with_strictblock(
    archivewebpage_crawl,
    tmp_path,
):
    """uBlock must not replace AWP's recorded top-level document.

    WHY: the real Cloudflare beacon snapshot began recording successfully, but
    uBlock replaced its top-level navigation with strictblock.html. AWP then
    reported recording=false for the same tab and exact collection, and the
    stop hook failed without exporting the already captured collection.
    """
    env, _crawl_chrome_dir, tab_processes = archivewebpage_crawl
    url = (
        "https://static.cloudflareinsights.com/beacon.min.js/"
        "v3d52b47920f24c319d37e2661827c42b1787588026925"
    )
    snapshot_dir, snapshot_env = _start_snapshot_recording(
        tmp_path / "strictblock-snapshots",
        env,
        tab_processes,
        snapshot_id="cloudflare-beacon",
        url=url,
    )
    navigation = json.loads((snapshot_dir / "chrome" / "navigation.json").read_text())
    assert not navigation["finalUrl"].startswith("chrome-extension://"), navigation
    assert "/strictblock.html#" not in navigation["finalUrl"], navigation

    stop = _run_stop_hook(snapshot_dir, snapshot_env, url)
    assert stop.returncode == 0, (
        "AWP discarded the exact collection after uBlock strict-blocked navigation:\n"
        f"stdout={stop.stdout}\nstderr={stop.stderr}"
    )
    assert (snapshot_dir / "archivewebpage" / "archivewebpage.wacz").stat().st_size > 0


@pytest.mark.parametrize(
    "delivery",
    ["network", "worker", "redirect-network", "redirect-worker"],
)
@pytest.mark.parametrize("body_size", [1024, 1025])
def test_top_level_document_body_survives_navigation_commit(
    archivewebpage_crawl,
    httpserver_ipv4,
    tmp_path,
    delivery,
    body_size,
):
    """A rendered document must retain its real HTTP body in the exported WARC."""
    env, _chrome_dir, tabs = archivewebpage_crawl
    document = "<!doctype html><title>Recorded document</title><main>Complete response body</main>"
    # ArchiveWeb.page stores bodies over 1024 bytes separately by digest.
    # Exercise both storage paths and verify the exact bytes in the export.
    document = document.ljust(body_size)
    httpserver_ipv4.expect_request("/document").respond_with_data(
        document,
        content_type="text/html",
    )
    httpserver_ipv4.expect_request("/register").respond_with_data(
        "<!doctype html><title>Install worker</title>",
        content_type="text/html",
    )
    httpserver_ipv4.expect_request("/favicon.ico").respond_with_data("", status=404)
    httpserver_ipv4.expect_request("/redirect").respond_with_data(
        "",
        status=302,
        headers={"Location": f"/document?{delivery.removeprefix('redirect-')}"},
    )
    httpserver_ipv4.expect_request("/worker.js").respond_with_data(
        """
self.addEventListener('install', event => event.waitUntil(
  caches.open('documents').then(cache => cache.add('/document?worker'))
    .then(() => self.skipWaiting())
));
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', event => {
  if (new URL(event.request.url).search === '?worker') {
    event.respondWith(caches.open('documents').then(cache => cache.match(event.request)));
  }
});
""",
        content_type="application/javascript",
    )
    url = httpserver_ipv4.url_for(f"/document?{delivery.removeprefix('redirect-')}")
    navigation_url = (
        httpserver_ipv4.url_for("/redirect")
        if delivery.startswith("redirect-")
        else url
    )
    snapshot = tmp_path / f"document-{delivery}"
    (snapshot / "chrome").mkdir(parents=True)
    snapshot_env = env | {"SNAP_DIR": str(snapshot)}
    tabs.append(
        launch_snapshot_tab(
            snapshot_chrome_dir=snapshot / "chrome",
            tab_env=snapshot_env,
            test_url=url,
            snapshot_id=f"document-{delivery}",
            crawl_id="test-archivewebpage-lifecycle",
        ),
    )
    script = r"""
const chrome = require(process.argv[1]);
(async () => {
  const {browser, page} = await chrome.connectToPage({
    chromeSessionDir: process.argv[2], requireTargetId: true,
    puppeteer: chrome.resolvePuppeteerModule(), timeoutMs: 10000,
  });
  try {
    await page.goto(process.argv[3]);
    await page.evaluate(async () => {
      await navigator.serviceWorker.register('/worker.js');
      await navigator.serviceWorker.ready;
      if (!navigator.serviceWorker.controller) {
        await new Promise(resolve => navigator.serviceWorker.addEventListener(
          'controllerchange', resolve, {once: true}
        ));
      }
    });
  } finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    setup = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(snapshot / "chrome"),
            httpserver_ipv4.url_for("/register"),
        ],
        env=snapshot_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert setup.returncode == 0, setup.stderr
    start = _run_start_hook(snapshot, snapshot_env, url)
    assert start.returncode == 0, (start.stdout, start.stderr)
    navigate = _run_navigate_hook(snapshot, snapshot_env, navigation_url)
    assert navigate.returncode == 0, (navigate.stdout, navigate.stderr)
    observe = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            r"""
const chrome = require(process.argv[1]);
(async () => {
  const {browser, page} = await chrome.connectToPage({
    chromeSessionDir: process.argv[2], requireTargetId: true,
    puppeteer: chrome.resolvePuppeteerModule(), timeoutMs: 10000,
  });
  try {
    console.log(JSON.stringify(await page.evaluate(() => ({
      text: document.querySelector('main')?.textContent,
      workerStart: performance.getEntriesByType('navigation')[0].workerStart,
    }))));
  } finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
""",
            str(CHROME_UTILS),
            str(snapshot / "chrome"),
        ],
        env=snapshot_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert observe.returncode == 0, observe.stderr
    observed = json.loads(observe.stdout)
    assert observed["text"] == "Complete response body", observed
    assert observed["workerStart"] > 0, observed
    stop = _run_stop_hook(snapshot, snapshot_env, url)
    assert stop.returncode == 0, (stop.stdout, stop.stderr)
    wacz = snapshot / "archivewebpage/archivewebpage.wacz"
    with zipfile.ZipFile(wacz) as archive:
        rows = [
            json.loads(line.split(" ", 2)[2])
            for line in archive.read("indexes/index.cdx").decode().splitlines()
        ]
        if delivery.startswith("redirect-"):
            assert any(
                row["url"] == navigation_url and row["status"] == 302 for row in rows
            ), rows
        records = []
        for row in rows:
            if row["url"] != url:
                continue
            assert (
                row["digest"]
                == "sha256:" + hashlib.sha256(document.encode()).hexdigest()
            )
            compressed = archive.read("archive/" + row["filename"])
            offset, length = int(row["offset"]), int(row["length"])
            records.append(gzip.decompress(compressed[offset : offset + length]))
    assert records, "Rendered document is missing from WACZ"
    assert any(document.encode() in record for record in records), (
        "Rendered document was archived without its response body",
        records,
    )
    assert extract(wacz, navigation_url) == document.encode()


def test_webrecorder_embedded_replay_keeps_worker_response_in_wacz(
    archivewebpage_crawl,
    httpserver_ipv4,
    tmp_path,
):
    """Keep ReplayWeb.page's service-worker response usable during recording.

    WHY: ArchiveWeb.page's recorder normally enables CDP service-worker bypass
    for its own capture bookkeeping. Recording the viewer must still preserve
    both ReplayWeb.page's worker-served shell and the nested archived page.
    """
    from types import SimpleNamespace

    from jinja2 import Environment

    from abx_plugins.plugins.archivewebpage.staticfiles import serve_static_asset

    env, _crawl_chrome_dir, tab_processes = archivewebpage_crawl
    # Use ArchiveBox's actual replay viewer to capture Webrecorder's published
    # tweet archive. The public demo's first iframe can instead stay on its
    # origin 404 page while its unrelated service worker is activating.
    source = "https://dh-preserve.sfo2.cdn.digitaloceanspaces.com/webarchives/misc/tweet-embed.wacz"
    config = SimpleNamespace(
        ABXPKG_LIB_DIR=Path(env["CHROMEWEBSTORE_EXTENSIONS_DIR"]).parent.parent,
    )
    static_base = "/_static/"
    for file in ("ui.js", "sw-index.js", "replay.html"):
        path = f"{static_base}{file}"
        asset = serve_static_asset(path.lstrip("/"), config)
        assert asset is not None, path
        body, mime_type, headers = asset
        httpserver_ipv4.expect_request(path).respond_with_data(
            body,
            content_type=mime_type,
            headers=headers,
        )
    viewer = (
        Environment(autoescape=True)
        .from_string(
            (ARCHIVEWEBPAGE_PLUGIN_DIR / "templates" / "full.html").read_text(),
        )
        .render(
            output_path=source,
            output_path_raw="Webrecorder's tweet archive",
            archived_url="page:0",
            static_base=static_base,
            wacz_index={},
        )
    )
    httpserver_ipv4.expect_request("/viewer/").respond_with_data(
        viewer,
        content_type="text/html",
    )
    httpserver_ipv4.expect_request("/").respond_with_data(
        "<!doctype html><title>Webrecorder tweet archive</title>"
        '<iframe title="Public tweet archive" src="/viewer/" style="width: 100%; height: 2400px"></iframe>',
        content_type="text/html",
    )
    httpserver_ipv4.expect_request("/favicon.ico").respond_with_data("", status=204)
    url = httpserver_ipv4.url_for("/")
    snapshot_dir = tmp_path / "webrecorder-replaywebpage"
    chrome_dir = snapshot_dir / "chrome"
    chrome_dir.mkdir(parents=True)
    infiniscroll_dir = snapshot_dir / "infiniscroll"
    infiniscroll_dir.mkdir(parents=True)
    snapshot_env = env | {"SNAP_DIR": str(snapshot_dir)}
    tab_processes.append(
        launch_snapshot_tab(
            snapshot_chrome_dir=chrome_dir,
            tab_env=snapshot_env,
            test_url=url,
            snapshot_id="webrecorder-replaywebpage",
            crawl_id="test-archivewebpage-lifecycle",
        ),
    )

    start = _run_start_hook(snapshot_dir, snapshot_env, url)
    assert start.returncode == 0, (
        f"ArchiveWeb.page start failed:\nstdout={start.stdout}\nstderr={start.stderr}"
    )

    monitor_script = r"""
const { spawn } = require("child_process");
const chromeUtils = require(process.argv[1]);
const chromeSessionDir = process.argv[2];
const navigateHook = process.argv[3];
const url = process.argv[4];
const cwd = process.argv[5];
const screenshotPath = process.argv[6];
const infiniscrollHook = process.argv[7];
const infiniscrollCwd = process.argv[8];
const started = Date.now();
const progress = (...args) => console.error(`Replay probe +${Date.now() - started}ms:`, ...args);

(async () => {
  progress("connecting");
  const puppeteer = chromeUtils.resolvePuppeteerModule();
  const { browser, page } = await chromeUtils.connectToPage({
    chromeSessionDir,
    timeoutMs: 10000,
    requireTargetId: true,
    puppeteer,
  });
  try {
    const shellPath = "/_static/replay.html";
    const replayResponses = [];
    // buffer() waits for Puppeteer's completion event before sending its
    // separately bounded CDP body command. Keep both event streams so a hang
    // distinguishes a stalled response from missing observer bookkeeping.
    const replayRequestIds = new Set();
    const observedClients = new WeakSet();
    for (const event of ["requestfinished", "requestfailed"]) {
      page.on(event, (request) => {
        if (replayRequestIds.has(request.id) || event === "requestfailed") {
          progress(event, { id: request.id, url: request.url().split("?")[0], failure: request.failure() });
        }
      });
    }
    page.on("response", (response) => {
      let pathname;
      try { pathname = new URL(response.url()).pathname; } catch { return; }
      if (pathname !== shellPath) return;
      const request = response.request();
      replayRequestIds.add(request.id);
      progress("replay response", { id: request.id, status: response.status(), worker: response.fromServiceWorker() });
      if (observedClients.has(request.client)) return;
      observedClients.add(request.client);
      for (const event of ["Network.loadingFinished", "Network.loadingFailed"]) {
        request.client.on(event, (details) => {
          if (replayRequestIds.has(details.requestId)) progress(event, details);
        });
      }
    });
    // Several frames request the same replay shell. Chrome can replace one
    // after headers arrive and never finish its body. Observe a completed
    // worker response before asking CDP for the bytes of that exact request.
    const workerResponse = new Promise((resolve, reject) => {
      const finished = (request) => {
        const response = request.response();
        if (new URL(request.url()).pathname !== shellPath ||
            response?.status() !== 200 || !response.fromServiceWorker()) return;
        clearTimeout(timer);
        page.off("requestfinished", finished);
        resolve(response);
      };
      const timer = setTimeout(() => {
        page.off("requestfinished", finished);
        reject(new Error("No completed replay shell response from the service worker"));
      }, 30000);
      page.on("requestfinished", finished);
    }).then(
      async (response) => {
        progress("service-worker response received; reading body");
        return {
          status: response.status(),
          fromServiceWorker: response.fromServiceWorker(),
          mimeType: response.headers()["content-type"] || "",
          bodyBytes: (await response.buffer()).byteLength,
        };
      },
      (error) => ({ error: error.message })
    );
    page.on("response", (response) => {
      let parsed;
      try { parsed = new URL(response.url()); } catch { return; }
      if (parsed.pathname === shellPath) {
        replayResponses.push({
          path: parsed.pathname,
          status: response.status(),
          fromServiceWorker: response.fromServiceWorker(),
          mimeType: response.headers()["content-type"] || "",
        });
      }
    });

    const navigation = spawn(navigateHook, [`--url=${url}`], {
      cwd,
      env: process.env,
      stdio: ["ignore", "pipe", "pipe"],
    });
    navigation.stdout.pipe(process.stderr);
    navigation.stderr.pipe(process.stderr);
    const exit = await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        navigation.kill("SIGTERM");
        reject(new Error("Chrome navigation hook exceeded its existing test bound"));
      }, 65000);
      navigation.once("error", (error) => { clearTimeout(timeout); reject(error); });
      navigation.once("exit", (code, signal) => {
        clearTimeout(timeout);
        resolve({ code, signal });
      });
    });
    progress("navigation finished", exit);
    const worker = await workerResponse;
    progress("service-worker response body read", worker);
    const scroll = spawn(infiniscrollHook, [`--url=${url}`], {
      cwd: infiniscrollCwd,
      env: process.env,
      stdio: ["ignore", "ignore", "pipe"],
    });
    scroll.stderr.pipe(process.stderr);
    const scrollExit = await new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        scroll.kill("SIGTERM");
        reject(new Error("Infiniscroll hook exceeded its configured timeout"));
      }, 130000);
      scroll.once("error", (error) => { clearTimeout(timeout); reject(error); });
      scroll.once("exit", (code, signal) => {
        clearTimeout(timeout);
        resolve({ code, signal });
      });
    });
    progress("scrolling finished", scrollExit);
    // DOMContentLoaded and scrolling do not finish an asynchronously loaded
    // archive. Wait for the same document state asserted below, including
    // replay frames attached after scrolling, inside the existing probe budget.
    await page.waitForFrame(async (frame) => {
      try {
        if (!new URL(frame.url()).pathname.startsWith("/_static/w/")) return false;
        const ready = await frame.waitForFunction(() =>
          document.readyState === "complete" &&
          new TextEncoder().encode(document.body?.innerText || "").length > 1000 &&
          document.body?.childElementCount > 0,
          { timeout: Math.max(1, 180000 - (Date.now() - started)) }
        );
        await ready.dispose();
        return true;
      } catch { return false; }
    }, { timeout: Math.max(1, 180000 - (Date.now() - started)) });
    progress("archived document finished loading");
    const frames = await Promise.all(page.frames().map(async (frame) => {
      try {
        const parsed = new URL(frame.url());
        const state = await frame.evaluate(() => ({
          readyState: document.readyState,
          bodyText: (document.body?.innerText || "").slice(0, 512),
          bodyBytes: new TextEncoder().encode(document.documentElement?.outerHTML || "").length,
          textBytes: new TextEncoder().encode(document.body?.innerText || "").length,
          bodyElements: document.body?.childElementCount || 0,
          childFrames: document.querySelectorAll("iframe").length,
        })).catch(() => null);
        return {
          url: frame.url(),
          pathKind: parsed.pathname === shellPath
            ? "replay-shell"
            : parsed.pathname.startsWith("/_static/w/")
              ? "archived-replay"
              : parsed.pathname.startsWith("/_static/")
                ? "replay-resource"
                : "other",
          state,
        };
      } catch { return null; }
    }));
    progress("frames inspected");
    const widgets = await page.evaluate(() => Array.from(
      document.querySelector("iframe").contentDocument.querySelectorAll("replay-web-page")
    ).map((widget) => {
      const rect = widget.getBoundingClientRect();
      const frame = widget.shadowRoot?.querySelector("iframe");
      return {
        visible: Boolean(rect.width && rect.height),
        framePresent: Boolean(frame),
        frameReadyState: frame?.contentDocument?.readyState || null,
        frameBodyBytes: new TextEncoder().encode(frame?.contentDocument?.documentElement?.outerHTML || "").length,
      };
    }));
    progress("widgets inspected; taking screenshot");
    await page.screenshot({ path: screenshotPath, fullPage: false });
    progress("screenshot saved");
    process.stdout.write(JSON.stringify({
      navigation: exit,
      infiniscroll: scrollExit,
      worker,
      replayResponses: {
        count: replayResponses.length,
        statuses: replayResponses.reduce((counts, response) => {
          const key = `${response.status}:${response.fromServiceWorker}`;
          counts[key] = (counts[key] || 0) + 1;
          return counts;
        }, {}),
      },
      frames,
      widgets,
    }));
  } finally {
    await browser.disconnect();
  }
})().catch((error) => {
  console.error(error && (error.stack || error.message || String(error)));
  process.exit(1);
});
"""
    command = [
        snapshot_env["NODE_BINARY"],
        "-e",
        monitor_script,
        str(CHROME_UTILS),
        str(chrome_dir),
        str(CHROME_NAVIGATE_HOOK),
        url,
        str(chrome_dir),
        str(tmp_path / "webrecorder-replay-captured.png"),
        str(INFINISCROLL_HOOK),
        str(infiniscroll_dir),
    ]
    try:
        monitor = subprocess.run(
            command,
            cwd=chrome_dir,
            capture_output=True,
            text=True,
            timeout=180,
            env=snapshot_env,
        )
    except subprocess.TimeoutExpired as error:
        # TimeoutExpired.__str__ omits captured stderr, which is where the
        # last completed phase and real hook diagnostics identify the stall.
        stderr = error.stderr or b""
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        raise AssertionError(f"Replay probe exceeded 180s:\n{stderr}") from error
    print(monitor.stderr)
    assert monitor.returncode == 0, monitor.stderr
    observed = json.loads(monitor.stdout)
    assert observed["navigation"]["code"] == 0, observed
    assert observed["infiniscroll"]["code"] == 0, observed
    assert observed["worker"] is not None, (
        "ReplayWeb.page's /_static/ application was not served by its service "
        f"worker with response bytes: {observed}"
    )
    assert "error" not in observed["worker"], observed
    assert observed["worker"]["bodyBytes"] > 0, observed
    assert observed["worker"]["mimeType"].startswith("text/html"), observed
    archived_frames = [
        frame
        for frame in observed["frames"]
        if frame and frame["pathKind"] == "archived-replay" and frame["state"]
    ]
    assert any(
        frame["state"]["readyState"] == "complete"
        and frame["state"]["textBytes"] > 1000
        and frame["state"]["bodyElements"] > 0
        for frame in archived_frames
    ), json.dumps(observed, indent=2)
    assert any(
        widget["visible"] and widget["framePresent"] for widget in observed["widgets"]
    ), observed

    stop = _run_stop_hook(snapshot_dir, snapshot_env, url)
    assert stop.returncode == 0, (
        f"ArchiveWeb.page stop failed:\nstdout={stop.stdout}\nstderr={stop.stderr}"
    )
    result = parse_jsonl_output(stop.stdout)
    assert result is not None and result["status"] == "succeeded", (
        stop.stdout,
        stop.stderr,
    )
    wacz = snapshot_dir / "archivewebpage" / "archivewebpage.wacz"
    assert wacz.is_file() and wacz.stat().st_size > 0
    with zipfile.ZipFile(wacz) as archive:
        warc_bytes = gzip.decompress(archive.read("archive/data.warc.gz"))
    replay_shell_bodies = []
    archived_page_bodies = []
    offset = 0
    while offset < len(warc_bytes):
        header_end = warc_bytes.find(b"\r\n\r\n", offset)
        if header_end < 0:
            break
        warc_header = warc_bytes[offset:header_end]
        length_match = re.search(rb"(?im)^Content-Length:\s*(\d+)", warc_header)
        assert length_match is not None, f"WARC record lacks Content-Length at {offset}"
        payload_length = int(length_match.group(1))
        payload_start = header_end + 4
        payload_end = payload_start + payload_length
        payload = warc_bytes[payload_start:payload_end]
        fields = {}
        for header in warc_header.split(b"\r\n")[1:]:
            if b": " in header:
                key, value = header.split(b": ", 1)
                fields[key.decode("latin1")] = value.decode("latin1")
        if fields.get("WARC-Type") == "response":
            target = urlsplit(fields.get("WARC-Target-URI", ""))
            http_header_end = payload.find(b"\r\n\r\n")
            if target.path.startswith("/_static/") and http_header_end >= 0:
                status_line = payload[:http_header_end].split(b"\r\n", 1)[0]
                response_headers = payload[:http_header_end].lower()
                response_body = payload[http_header_end + 4 :]
                if status_line.startswith(b"HTTP/") and b" 200 " in status_line:
                    if target.path == "/_static/replay.html":
                        replay_shell_bodies.append(response_body)
                    elif (
                        target.path.startswith("/_static/w/")
                        and b"content-type: text/html" in response_headers
                    ):
                        archived_page_bodies.append(response_body)
        offset = payload_end
        while warc_bytes[offset : offset + 4] == b"\r\n\r\n":
            offset += 4
    assert any(body for body in replay_shell_bodies), (
        "WACZ has no non-empty HTTP 200 body for the service-worker /_static/ page"
    )
    assert any(body for body in archived_page_bodies), (
        "WACZ has no non-empty HTTP 200 HTML body for the embedded archived page"
    )


def test_start_reassigns_inherited_tab_recorder_to_its_requested_collection(
    tmp_path,
    chrome_test_url,
):
    env = setup_test_env(tmp_path)
    env.update(
        {
            "CHROME_HEADLESS": "true",
            "CHROME_ISOLATION": "crawl",
            "CHROME_KEEPALIVE": "false",
        },
    )
    extensions_dir = Path(env["CHROMEWEBSTORE_EXTENSIONS_DIR"])
    installed = install_required_binary_from_config(
        ARCHIVEWEBPAGE_PLUGIN_DIR,
        "archivewebpage",
        env=env,
    )
    assert installed.loaded_abspath is not None
    assert extensions_dir.joinpath("archivewebpage.extension.json").is_file()

    crawl_dir = Path(env["CRAWL_DIR"])
    crawl_chrome_dir = crawl_dir / "chrome"
    prepared = subprocess.run(
        [str(AWP_PREPARE_HOOK)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert prepared.returncode == 0, prepared.stderr
    launch_process = None
    first_tab_process = None
    try:
        launch_process, _cdp_url = launch_chromium_session(
            env,
            crawl_chrome_dir,
            "test-archivewebpage-concurrent-collections",
        )

        first_snapshot_dir = tmp_path / "snapshots" / "first"
        first_chrome_dir = first_snapshot_dir / "chrome"
        first_chrome_dir.mkdir(parents=True)
        first_env = env | {"SNAP_DIR": str(first_snapshot_dir)}
        first_tab_process = launch_snapshot_tab(
            snapshot_chrome_dir=first_chrome_dir,
            tab_env=first_env,
            test_url=chrome_test_url,
            snapshot_id="first",
            crawl_id="test-archivewebpage-concurrent-collections",
        )
        first_start = _run_start_hook(first_snapshot_dir, first_env, chrome_test_url)
        assert first_start.returncode == 0, (
            f"First AWP start failed:\nstdout={first_start.stdout}\nstderr={first_start.stderr}"
        )
        first_state = json.loads(
            (first_snapshot_dir / "archivewebpage" / "recording.json").read_text(),
        )
        first_status = _read_awp_status(first_chrome_dir, first_env)
        assert first_status["collId"] == first_state["collId"]
        assert (
            f"[model-{first_snapshot_dir.name}/" in first_status["collectionTitle"]
        ), (
            "The collection title lost the --snapshot-id model identity and silently "
            "fell back to the output directory name"
        )

        selected_id, matching_id = _select_new_collection_after_queued_updates(
            first_chrome_dir,
            first_env,
            "queued-collections-regression",
        )
        assert selected_id == matching_id, (
            "The newColl response selector consumed an older queued collections "
            "message instead of the collection with the requested title"
        )

        # Exercise the user-facing inherited-tab path with the same four-way
        # snapshot concurrency as ArchiveBox. The lower-stack assertion above
        # covers queued newColl correlation; these hooks prove each real child
        # recorder still moves off its opener's collection independently.
        child_runs: list[tuple[Path, Path, dict[str, str], str]] = []
        for index in range(4):
            child_target_id = _open_child_target(first_chrome_dir, first_env)
            child_snapshot_dir = tmp_path / "snapshots" / f"child-{index}"
            child_chrome_dir = child_snapshot_dir / "chrome"
            child_env = env | {"SNAP_DIR": str(child_snapshot_dir)}
            child_url = f"{chrome_test_url}#child-{index}"
            _publish_child_snapshot_session(
                crawl_chrome_dir,
                child_chrome_dir,
                child_target_id,
                child_env,
            )
            if index == 0:
                inherited_status = _read_awp_status(child_chrome_dir, child_env)
                assert inherited_status["collId"] == first_state["collId"]
            child_runs.append(
                (child_snapshot_dir, child_chrome_dir, child_env, child_url),
            )

        with ThreadPoolExecutor(max_workers=len(child_runs)) as executor:
            child_starts = list(
                executor.map(
                    lambda run: _run_start_hook(run[0], run[2], run[3]),
                    child_runs,
                ),
            )
        for child_start in child_starts:
            assert child_start.returncode == 0, (
                "Concurrent child AWP start failed:\n"
                f"stdout={child_start.stdout}\nstderr={child_start.stderr}"
            )

        child_states = [
            json.loads(
                (snapshot_dir / "archivewebpage" / "recording.json").read_text(),
            )
            for snapshot_dir, _chrome_dir, _child_env, _url in child_runs
        ]
        child_collection_ids = {state["collId"] for state in child_states}
        assert first_state["collId"] not in child_collection_ids
        assert len(child_collection_ids) == len(child_runs), (
            "Concurrent ArchiveWeb.page newColl requests reused a collection id"
        )

        for child_run, child_state in zip(child_runs, child_states, strict=True):
            _snapshot_dir, child_chrome_dir, child_env, _url = child_run
            child_status = _read_awp_status(child_chrome_dir, child_env)
            assert child_status["collId"] == child_state["collId"], (
                "The ArchiveWeb.page start hook reported success without moving the "
                "child tab from its inherited collection to the newly requested collection"
            )
        first_status_after_reassignment = _read_awp_status(first_chrome_dir, first_env)
        assert first_status_after_reassignment["recording"] is True
        assert first_status_after_reassignment["collId"] == first_state["collId"]
    finally:
        if first_tab_process is not None:
            _stop_tab_process(first_tab_process)
        if launch_process is not None:
            kill_chromium_session(launch_process, crawl_chrome_dir)


def test_background_stop_keeps_its_collection_while_another_tab_starts(
    archivewebpage_crawl,
    chrome_test_url,
    tmp_path,
):
    """Reproduce Cabbage's overlapping personal-intake recorder lifecycles."""
    env, _crawl_chrome_dir, tab_processes = archivewebpage_crawl
    root = tmp_path / "start-stop-overlap"
    first = _start_snapshot_recording(
        root,
        env,
        tab_processes,
        snapshot_id="first",
        url=f"{chrome_test_url}#first",
    )
    sibling = _start_snapshot_recording(
        root,
        env,
        tab_processes,
        snapshot_id="sibling",
        url=f"{chrome_test_url}#sibling",
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        stopping = executor.submit(
            _run_stop_hook,
            first[0],
            first[1],
            f"{chrome_test_url}#first",
        )
        starting = executor.submit(
            _start_snapshot_recording,
            root,
            env,
            tab_processes,
            snapshot_id="newcomer",
            url=f"{chrome_test_url}#newcomer",
        )
        stopped = stopping.result()
        newcomer = starting.result()
    assert stopped.returncode == 0, (stopped.stdout, stopped.stderr)
    for run, suffix in [(sibling, "sibling"), (newcomer, "newcomer")]:
        stopped = _run_stop_hook(run[0], run[1], f"{chrome_test_url}#{suffix}")
        assert stopped.returncode == 0, (stopped.stdout, stopped.stderr)
    collection_ids = set()
    for run in [first, sibling, newcomer]:
        state = json.loads((run[0] / "archivewebpage/recording.json").read_text())
        collection_ids.add(state["collId"])
        with zipfile.ZipFile(run[0] / "archivewebpage/archivewebpage.wacz") as archive:
            assert archive.testzip() is None
            assert any(name.endswith(".warc.gz") for name in archive.namelist())
    assert len(collection_ids) == 3


@pytest.mark.parametrize(
    "archivewebpage_crawl",
    [
        {
            "BROWSER_LANGUAGE": "fr-FR",
            "BROWSER_TIMEZONE": "Europe/Paris",
            # CI observed ERR_ABORTED after recorder readiness, while repeated real
            # local runs passed. Retain command/event ordering for this localhost-only
            # case so an abort can be traced without ignoring it or retrying navigation.
            "NODE_DEBUG": "puppeteer:protocol*",
        },
    ],
    indirect=True,
)
def test_concurrent_starts_attach_helpers_while_other_tabs_record(
    archivewebpage_crawl,
    chrome_test_url,
    tmp_path,
    awp_extension_events,
):
    """Concurrent AWP starts must survive persona locale/timezone hydration.

    WHY: the demo server's persona sets a browser language and timezone. More
    than half of its AWP starts failed right after the tab-id helper popup was
    attached, with puppeteer's bare ``Waiting failed`` / ``frame got
    detached`` errors. Blink owns locale and timezone overrides per renderer
    process, and every AWP popup shares the extension's process. Hydrating a
    second concurrent popup reported "Another locale override is already in
    effect", and the launch daemon closed that popup under the start hook.
    """
    env, crawl_chrome_dir, tab_processes = archivewebpage_crawl
    root = tmp_path / "concurrent-starts"
    _start_snapshot_recording(
        root,
        env,
        tab_processes,
        snapshot_id="already-recording",
        url=f"{chrome_test_url}#already-recording",
    )
    snapshot_ids = [f"concurrent-{index}" for index in range(8)]
    with ThreadPoolExecutor(max_workers=len(snapshot_ids)) as executor:
        runs = list(
            executor.map(
                lambda snapshot_id: _start_snapshot_recording(
                    root,
                    env,
                    tab_processes,
                    snapshot_id=snapshot_id,
                    url=f"{chrome_test_url}#{snapshot_id}",
                ),
                snapshot_ids,
            ),
        )
    collection_ids = {
        json.loads((snapshot_dir / "archivewebpage/recording.json").read_text())[
            "collId"
        ]
        for snapshot_dir, _env in runs
    }
    assert len(collection_ids) == len(snapshot_ids)
    launch_log = (crawl_chrome_dir / "chrome_launch.stderr.log").read_text()
    assert "Persona hydration failed" not in launch_log, launch_log


# A 4s 96x64 VP9 fragmented MP4 (init segment + one moof/mdat per second),
# made with: ffmpeg -f lavfi -i testsrc=size=96x64:rate=10 -t 4 -c:v libvpx-vp9
# -b:v 20k -g 10 -f mp4 -movflags frag_keyframe+empty_moov+default_base_moof
DASH_FIXTURE = Path(__file__).parent / "fixtures/media/dash_vp9_fragmented.mp4"


def _mp4_boxes(data: bytes) -> list[tuple[str, int, int]]:
    boxes, offset = [], 0
    while offset < len(data):
        size = int.from_bytes(data[offset : offset + 4], "big")
        boxes.append((data[offset + 4 : offset + 8].decode("ascii"), offset, size))
        offset += size
    return boxes


def _read_dash_player_state(snapshot_chrome_dir: Path, env: dict[str, str]) -> dict:
    script = r"""
const chromeUtils = require(process.argv[1]);
(async () => {
  const { browser, page } = await chromeUtils.connectToPage({
    chromeSessionDir: process.argv[2], requireTargetId: true,
    puppeteer: chromeUtils.resolvePuppeteerModule(), timeoutMs: 10000,
  });
  try {
    // Poll with Node timers: a hidden page's own timers may be throttled.
    let state = null;
    for (let attempt = 0; attempt < 60; attempt++) {
      state = await page.evaluate(() => ({
        ...window.__dashPlayer,
        visibility: document.visibilityState,
        currentTime: document.querySelector('video').currentTime,
      }));
      if (state.status !== 'pending' && state.currentTime > 1) break;
      await new Promise(resolve => setTimeout(resolve, 250));
    }
    process.stdout.write(JSON.stringify(state));
  } finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [env["NODE_BINARY"], "-e", script, str(CHROME_UTILS), str(snapshot_chrome_dir)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_background_snapshot_tab_still_records_range_as_query_dash_video(
    archivewebpage_crawl,
    httpserver_ipv4,
    tmp_path,
):
    """A snapshot tab that is not the selected tab must still play and record video.

    WHY: Facebook post snapshots replayed "Sorry, we're having trouble playing
    this video". Snapshot tabs are created in the background, and other hooks
    and concurrent snapshots select their own tabs. Chrome defers media loading
    in a hidden tab, so the player never opened its MediaSource or requested
    its ``bytestart``/``byteend`` segments, and Facebook aborted in-flight
    segment fetches when the tab was hidden. ArchiveWeb.page records
    range-as-query media (``video*.fbcdn.net``) by fetching the whole file only
    once the page requests a segment, so the WACZ had no video to replay.
    """
    env, _crawl_chrome_dir, tab_processes = archivewebpage_crawl
    clip = DASH_FIXTURE.read_bytes()
    boxes = _mp4_boxes(clip)
    init_end = boxes[1][1] + boxes[1][2] - 1
    segments = [
        [offset, next_offset + next_size - 1]
        for (kind, offset, _size), (_next_kind, next_offset, next_size) in zip(
            boxes,
            boxes[1:],
        )
        if kind == "moof"
    ]
    assert len(segments) >= 3, boxes
    clip_path = "/video.fbcdn.net/o1/clip.mp4"

    def clip_response(request):
        from werkzeug.wrappers import Response

        # Facebook's CDN serves DASH segments as query-string byte ranges.
        if "bytestart" in request.args:
            start = int(request.args["bytestart"])
            end = int(request.args["byteend"])
            return Response(clip[start : end + 1], content_type="video/mp4")
        return Response(clip, content_type="video/mp4")

    httpserver_ipv4.expect_request(clip_path).respond_with_handler(clip_response)
    httpserver_ipv4.expect_request("/favicon.ico").respond_with_data("", status=404)
    httpserver_ipv4.expect_request("/other").respond_with_data(
        "<!doctype html><title>Other snapshot</title>",
        content_type="text/html",
    )
    httpserver_ipv4.expect_request("/player").respond_with_data(
        f"""<!doctype html><title>DASH player</title>
<video muted autoplay playsinline></video>
<script>
window.__dashPlayer = {{status: 'pending', segments: 0}};
const video = document.querySelector('video');
const source = new MediaSource();
video.src = URL.createObjectURL(source);
source.addEventListener('sourceopen', async () => {{
  const buffer = source.addSourceBuffer('video/mp4; codecs="vp09.00.10.08"');
  const append = data => new Promise((resolve, reject) => {{
    buffer.addEventListener('updateend', resolve, {{once: true}});
    buffer.addEventListener('error', reject, {{once: true}});
    buffer.appendBuffer(data);
  }});
  try {{
    for (const [start, end] of {json.dumps([[0, init_end], *segments])}) {{
      const response = await fetch(`{clip_path}?oh=sig&bytestart=${{start}}&byteend=${{end}}`);
      if (!response.ok) throw new Error(`HTTP ${{response.status}}`);
      await append(await response.arrayBuffer());
      window.__dashPlayer.segments++;
    }}
    source.endOfStream();
    window.__dashPlayer.status = 'loaded';
  }} catch (error) {{
    window.__dashPlayer.status = `error: ${{error}}`;
  }}
}});
</script>""",
        content_type="text/html",
    )
    url = httpserver_ipv4.url_for("/player")
    snapshot = tmp_path / "background-player"
    (snapshot / "chrome").mkdir(parents=True)
    snapshot_env = env | {"SNAP_DIR": str(snapshot)}
    tab_processes.append(
        launch_snapshot_tab(
            snapshot_chrome_dir=snapshot / "chrome",
            tab_env=snapshot_env,
            test_url=url,
            snapshot_id="background-player",
            crawl_id="test-archivewebpage-lifecycle",
        ),
    )
    start = _run_start_hook(snapshot, snapshot_env, url)
    assert start.returncode == 0, (start.stdout, start.stderr)
    # A concurrent snapshot in the same crawl selects its own tab, exactly as
    # crawls with several URLs do while this snapshot is still navigating.
    other_dir, other_env = _start_snapshot_recording(
        tmp_path,
        env,
        tab_processes,
        snapshot_id="selected-snapshot",
        url=httpserver_ipv4.url_for("/other"),
    )
    navigate = _run_navigate_hook(snapshot, snapshot_env, url)
    assert navigate.returncode == 0, (navigate.stdout, navigate.stderr)

    player = _read_dash_player_state(snapshot / "chrome", snapshot_env)
    assert player["visibility"] == "visible", player
    assert player["status"] == "loaded", player
    assert player["segments"] == len(segments) + 1, player
    assert player["currentTime"] > 1, player

    stop = _run_stop_hook(snapshot, snapshot_env, url)
    assert stop.returncode == 0, (stop.stdout, stop.stderr)
    other_stop = _run_stop_hook(other_dir, other_env, httpserver_ipv4.url_for("/other"))
    assert other_stop.returncode == 0, (other_stop.stdout, other_stop.stderr)

    full_clip_url = httpserver_ipv4.url_for(f"{clip_path}?oh=sig")
    with zipfile.ZipFile(snapshot / "archivewebpage/archivewebpage.wacz") as archive:
        rows = [
            json.loads(line.split(" ", 2)[2])
            for line in archive.read("indexes/index.cdx").decode().splitlines()
        ]
        clip_rows = [row for row in rows if row["url"] == full_clip_url]
        assert clip_rows, [row["url"] for row in rows]
        compressed = archive.read("archive/" + clip_rows[0]["filename"])
        offset, length = int(clip_rows[0]["offset"]), int(clip_rows[0]["length"])
        record = gzip.decompress(compressed[offset : offset + length])
    # Replay slices bytestart/byteend requests out of this one full response.
    assert clip_rows[0]["status"] == 200, clip_rows
    assert record.rstrip(b"\r\n").endswith(clip), "WACZ lacks the full video file"


@pytest.mark.parametrize(
    ("starting", "stall"),
    [(False, False), (True, False), (True, True), (False, True)],
    ids=["stop", "start", "stalled-start", "stalled-stop"],
)
def test_recording_worker_exits_during_detach(
    starting,
    stall,
    archivewebpage_crawl,
    chrome_test_url,
    tmp_path,
):
    """A dead port cannot acknowledge either a final stop or an inherited recorder handoff."""
    env, _, tab_processes = archivewebpage_crawl
    snapshot, snapshot_env = _start_snapshot_recording(
        tmp_path,
        env,
        tab_processes,
        snapshot_id="worker-exits-during-stop",
        url=chrome_test_url,
    )
    directory = snapshot / "archivewebpage"
    script = r"""
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const utils = require(process.argv[1]);
const state = JSON.parse(require("node:fs").readFileSync("recording.json"));
(async () => {
  const { browser, page } = await utils.connectToPage({chromeSessionDir: process.argv[2]});
  const control = await page.target().createCDPSession();
  let child;
  try {
    // Stop the real worker as it receives stopRecording. Pausing detach
    // avoids racing a normal acknowledgement on small local captures.
    await control.send("ServiceWorker.enable");
    const target = browser.targets().find(t => t.url() === `chrome-extension://${state.extensionId}/bg.js`);
    const worker = await target.createCDPSession();
    await worker.send("Debugger.enable");
    const {result} = await worker.send("Runtime.evaluate", {
      expression: `self.recorders[${state.chromeTabId}].detach`
    });
    await worker.send("Debugger.setBreakpointOnFunctionCall", {objectId: result.objectId});
    const paused = once(worker, "Debugger.paused");
    // Starting on a tab with an existing recording must detach it before
    // switching to the new collection. Neither hook may wait on a lost port.
    child = spawn(process.argv[3], ["--url=" + process.argv[4]], {stdio: ["ignore", "inherit", "inherit"]});
    const exit = once(child, "exit");
    await paused;
    // A live but unresponsive worker keeps its port connected. Keep the
    // debugger paused until the hook's own handshake deadline expires.
    if (process.argv[5] === "stall") {
      console.error("paused test worker");
      const guard = setTimeout(() => child.kill(), 10000);
      const [code] = await exit;
      clearTimeout(guard);
      await worker.send("Debugger.resume");
      if (code === null) throw new Error("Hook still blocked after ten seconds");
      process.exitCode = code;
      return;
    }
    console.error("stopping test worker");
    await control.send("ServiceWorker.stopAllWorkers");
    const [code] = await exit;
    process.exitCode = code;
  } finally {
    child?.kill();
    await control.detach();
    await browser.disconnect();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(snapshot / "chrome"),
            str(ARCHIVEWEBPAGE_START_HOOK if starting else ARCHIVEWEBPAGE_STOP_HOOK),
            chrome_test_url,
            "stall" if stall else "stop",
        ],
        cwd=directory,
        capture_output=True,
        env=snapshot_env
        | {
            "ARCHIVEWEBPAGE_TIMEOUT": "600" if stall else "10",
            "CHROME_TIMEOUT": "600" if stall else "10",
            "ARCHIVEWEBPAGE_HOOK_BUDGET_MS": "2000",
        },
        text=True,
        timeout=30,
    )
    if stall:
        assert "paused test worker" in result.stderr, result.stderr
        expected = (
            "AWP popup-port handshake (inherited recorder stop"
            if starting
            else "timed out waiting for recording stop"
        )
        assert expected in result.stderr, result.stderr
        assert "Hook still blocked" not in result.stderr, result.stderr
    else:
        assert "stopping test worker" in result.stderr, result.stderr
    assert result.returncode == 1, result.stderr
    if starting and not stall:
        assert (
            "disconnected while waiting for inherited recorder stop" in result.stderr
        ), result.stderr
    elif not starting and not stall:
        assert "disconnected while waiting for recording stop" in result.stderr, (
            result.stderr
        )
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "failed", result.stdout
    assert "phase=export started" not in result.stderr
    if starting:
        assert not (directory / "recording.json").exists()
    else:
        assert (directory / "recording.json").is_file()
    assert not (directory / "archivewebpage.wacz").exists()
    assert not (Path(env["CRAWL_DIR"]) / "archivewebpage/.stop_export.lock").exists()


def test_inactive_status_cannot_acknowledge_inherited_recorder_stop(
    archivewebpage_crawl,
    chrome_test_url,
    tmp_path,
):
    """Another popup starts recording while the hook is creating its collection."""
    env, _, tab_processes = archivewebpage_crawl
    snapshot, snapshot_env = _start_snapshot_recording(
        tmp_path,
        env,
        tab_processes,
        snapshot_id="intervening-popup",
        url=chrome_test_url,
    )
    directory = snapshot / "archivewebpage"
    previous = json.loads((directory / "recording.json").read_text())
    script = r"""
const {spawn} = require("node:child_process");
const {once} = require("node:events");
const utils = require(process.argv[1]);
const awp = require(process.argv[2]);
const state = JSON.parse(require("node:fs").readFileSync("recording.json"));
(async () => {
  const {browser, page} = await utils.connectToPage({chromeSessionDir: process.argv[3]});
  let child, popup;
  try {
    popup = await awp.openAwpHelperTab(browser, state.extensionId, 10000);
    await popup.bringToFront();
    const send = (type, recording) => popup.evaluate(({state, type, recording}) => {
      const port = window.otherPopupPort ??= chrome.runtime.connect({name: "popup-port"});
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error(`No status after ${type}`)), 10000);
        const onMessage = message => {
          if (message.type !== "status" || message.recording !== recording) return;
          clearTimeout(timer);
          port.onMessage.removeListener(onMessage);
          resolve(message.collId);
        };
        port.onMessage.addListener(onMessage);
        port.postMessage({type, tabId:state.chromeTabId, collId:state.collId});
      });
    }, {state, type, recording});
    await send("startUpdates", true);
    await send("stopRecording", false);
    const target = browser.targets().find(t => t.url() === `chrome-extension://${state.extensionId}/bg.js`);
    const worker = await target.createCDPSession();
    await worker.send("Debugger.enable");
    const {result} = await worker.send("Runtime.evaluate", {
      expression: `self.recorders[${state.chromeTabId}].doUpdateStatus`
    });
    await worker.send("Debugger.setBreakpointOnFunctionCall", {objectId:result.objectId});
    const paused = once(worker, "Debugger.paused");
    child = spawn(process.execPath, [process.argv[4], "--url=" + process.argv[5]], {
      stdio: ["ignore", "inherit", "inherit"]
    });
    const exit = once(child, "exit");
    await paused;
    // The hook has subscribed to the idle recorder. Hold its Node collection
    // lookup until the second popup has started the original recorder again.
    if (!child.kill("SIGSTOP")) throw new Error("Could not pause collection lookup");
    await worker.send("Debugger.disable");
    try {
      const other = await send("startRecording", true);
      if (other !== state.collId) throw new Error("Wrong intervening recorder");
      console.error("intervening recording started");
    } finally {
      child.kill("SIGCONT");
    }
    const [code] = await exit;
    process.exitCode = code;
  } finally {
    child?.kill("SIGCONT");
    child?.kill();
    await popup?.close();
    await browser.disconnect();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(AWP_INTERNAL),
            str(snapshot / "chrome"),
            str(ARCHIVEWEBPAGE_START_HOOK),
            chrome_test_url,
        ],
        cwd=directory,
        capture_output=True,
        env=snapshot_env | {"CHROME_TIMEOUT": "10"},
        text=True,
        timeout=35,
    )
    assert "intervening recording started" in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr
    current = json.loads((directory / "recording.json").read_text())
    assert current["chromeTabId"] == previous["chromeTabId"]
    assert current["collId"] != previous["collId"]
    status = _read_awp_status(snapshot / "chrome", snapshot_env)
    assert status["recording"] and status["collId"] == current["collId"]
