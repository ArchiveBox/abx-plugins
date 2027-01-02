# ci-runner: hosted
# Reopening persisted extension profiles and timing renderer crash recovery
# need predictable disk access while other jobs are also launching Chrome.
"""
Integration tests for chrome plugin

Tests verify:
1. Chromium install via @puppeteer/browsers
2. Verify deps with abxpkg
3. Chrome hooks exist
4. Chromium launches at crawl level
5. Tab creation at snapshot level
6. Tab navigation works
7. Tab cleanup on SIGTERM
8. Chromium cleanup on crawl end

NOTE: Extension tests use Chromium/Canary and load unpacked extensions via CDP
before snapshot tabs are created.
"""

import json
import re
import hashlib
import os
import signal
import select
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

import pytest
import psutil
from werkzeug.wrappers import Response
from websockets.sync.client import connect

from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    chrome_runtime_dir,
    CHROME_LAUNCH_HOOK,
    CHROME_CRAWL_WAIT_HOOK,
    CHROME_WAIT_HOOK,
    CHROME_NAVIGATE_HOOK,
    CHROME_SNAPSHOT_LAUNCH_HOOK,
    CHROME_TAB_HOOK,
    CHROME_UTILS,
    LoggedPopen,
    _call_chrome_utils,
    close_target_and_wait_destroyed,
    chrome_session,
    create_target_via_cdp,
    fetch_devtools_targets,
    get_extensions_dir,
    get_cookies_via_cdp,
    get_test_env,
    is_pid_alive,
    install_chromium_with_abxpkg,
    kill_chrome,
    kill_chromium_session,
    launch_chromium_session,
    launch_snapshot_tab,
    port_from_cdp_url,
    wait_for_extensions_metadata,
    wait_for_chrome_session_state,
    write_browser_metadata,
)
from abx_plugins.plugins.base.testing import (
    assert_isolated_snapshot_env,
    install_required_binary_from_config,
    parse_jsonl_output,
    parse_jsonl_records,
)

pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")

TEST_EXTENSION_NAME = "ublock"
TEST_EXTENSION_WEBSTORE_ID = "ddkjiahejlhfcafbddmgiahcphecmpfh"
ARCHIVEWEBPAGE_PLUGIN_DIR = CHROME_UTILS.parent.parent / "archivewebpage"
ARCHIVEWEBPAGE_PREPARE_HOOK = (
    ARCHIVEWEBPAGE_PLUGIN_DIR / "on_CrawlSetup__80_archivewebpage_prepare.py"
)
ARCHIVEWEBPAGE_START_HOOK = (
    ARCHIVEWEBPAGE_PLUGIN_DIR / "on_Snapshot__16_archivewebpage_start.js"
)
CHROME_EXTENSION_PLUGIN_NAMES = (
    "archivewebpage",
    "istilldontcareaboutcookies",
    "singlefile",
    "twocaptcha",
    "ublock",
)
DAEMON_LIFECYCLE = CHROME_UTILS.parent.parent / "base" / "daemon_lifecycle.js"


@dataclass
class _ConcurrentChromeSession:
    snapshot_id: str
    chrome_dir: Path
    env: dict[str, str]
    launch_process: subprocess.Popen[str]
    tab_process: subprocess.Popen[str] | None = None
    chrome_pid: int | None = None


@pytest.mark.parametrize("synchronous_startup", [False, True])
@pytest.mark.parametrize("keep_alive", [False, True])
def test_daemon_lifecycle_replays_signal_received_during_startup(
    synchronous_startup,
    keep_alive,
):
    install_handler = (
        "install((signal) => {\n"
        "  process.stdout.write(`HANDLED:${signal}\\n`);\n"
        "  process.exit(0);\n"
        "});\n"
    )
    startup = (
        "require('fs').readSync(0, Buffer.alloc(1), 0, 1, null);\n" + install_handler
        if synchronous_startup
        else "setTimeout(() => {\n" + install_handler + "}, 250);\n"
    )
    script = (
        f"const install = require({json.dumps(str(DAEMON_LIFECYCLE))}).captureShutdownSignals({{keepAlive: {json.dumps(keep_alive)}}});\n"
        "process.stdout.write('READY\\n');\n"
        + startup
        + "setTimeout(() => process.exit(2), 5000);\n"
    )
    env = {**os.environ, **get_test_env()}
    process = subprocess.Popen(
        [env["NODE_BINARY"], "-e", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert process.stdout is not None
    assert process.stdout.readline().strip() == "READY"
    process.send_signal(signal.SIGTERM)
    stdout, stderr = process.communicate(
        input="x" if synchronous_startup else None,
        timeout=10,
    )

    assert process.returncode == 0, stderr
    assert "HANDLED:SIGTERM" in stdout


def test_export_page_owner_exits_after_normal_completion(tmp_path, chrome_test_url):
    """Finite exporters share signal handling, but must not inherit daemon lifetime."""
    with chrome_session(tmp_path, test_url=chrome_test_url) as (
        _process,
        _pid,
        chrome_dir,
        env,
    ):
        script = f"""
const assert = require('node:assert/strict');
const utils = require({json.dumps(str(CHROME_UTILS))});
(async () => {{
  const chromeSessionDir = process.argv[1];
  const {{browser, page}} = await utils.connectToPage({{chromeSessionDir}});
  const exported = await utils.openExportPage({{page, chromeSessionDir}});
  await exported.goto({json.dumps(chrome_test_url)}, {{waitUntil: 'domcontentloaded'}});
  assert.equal(await exported.title(), 'Example Domain');
  await utils.closeExportPage({{page: exported, chromeSessionDir}});
  assert.equal(exported.isClosed(), true);
  assert.equal(page.isClosed(), false);
  await browser.disconnect();
  console.log('EXPORT_COMPLETE');
}})().catch(error => {{ console.error(error); process.exitCode = 1; }});
"""
        # Do not process.exit() in the child: the real finite hook must exit on
        # its own after releasing its browser connection and export target.
        result = subprocess.run(
            [env["NODE_BINARY"], "-e", script, str(chrome_dir)],
            env=env,
            text=True,
            capture_output=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "EXPORT_COMPLETE"
        assert not list(
            (chrome_runtime_dir(chrome_dir, env) / "export-tabs").glob("*.json"),
        )


def test_acquire_session_lock_creates_missing_parent_dir(tmp_path):
    lock_file = tmp_path / "missing" / "nested" / ".chrome-launch.lock"
    script = (
        f"const chromeUtils = require({json.dumps(str(CHROME_UTILS))});\n"
        "(async () => {\n"
        "  const release = await chromeUtils.acquireSessionLock(process.argv[1]);\n"
        "  release();\n"
        "})().catch((error) => {\n"
        "  console.error(error);\n"
        "  process.exit(1);\n"
        "});\n"
    )
    env = {**os.environ, **get_test_env()}
    result = subprocess.run(
        [env["NODE_BINARY"], "-e", script, str(lock_file)],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert lock_file.parent.is_dir()
    assert not lock_file.exists()


def _probe_browser_page_via_cdp(cdp_url: str, env: dict) -> dict:
    script = (
        f"const chromeUtils = require({json.dumps(str(CHROME_UTILS))});\n"
        "const puppeteer = chromeUtils.resolvePuppeteerModule();\n"
        "(async () => {\n"
        "  const browser = await puppeteer.connect({ browserWSEndpoint: process.argv[1], defaultViewport: null });\n"
        "  try {\n"
        "    const pages = await browser.pages();\n"
        "    const page = pages.find(candidate => candidate.url() === 'about:blank') || pages[0];\n"
        "    if (!page) {\n"
        "      throw new Error('No page available in browser');\n"
        "    }\n"
        "    process.stdout.write(JSON.stringify({\n"
        "      url: page.url(),\n"
        "      title: await page.title(),\n"
        "      targetId: page.target()._targetId || page.target()._targetInfo?.targetId || null,\n"
        "    }));\n"
        "  } finally {\n"
        "    await browser.disconnect();\n"
        "  }\n"
        "})().catch((error) => {\n"
        "  console.error(error);\n"
        "  process.exit(1);\n"
        "});\n"
    )
    result = subprocess.run(
        [env["NODE_BINARY"], "-e", script, cdp_url],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert result.returncode == 0, (
        f"Failed to probe browser page via CDP: {result.stderr}\nStdout: {result.stdout}"
    )
    return json.loads(result.stdout.strip())


def _cleanup_session_artifacts(
    session_dir: Path,
    env: dict,
    *,
    require_target_id: bool = False,
) -> dict:
    script = """
const path = require('path');
const utils = require(process.argv[1]);
const sessionDir = process.argv[2];
const requireTargetId = process.argv[3] === 'true';
(async () => {
  const result = await utils.cleanupStaleChromeSessionArtifacts(sessionDir, { requireTargetId, probeTimeoutMs: 250 });
  const payload = {
    hasArtifacts: result.hasArtifacts,
    stale: result.stale,
    reason: result.reason,
    cleanedFiles: result.cleanedFiles.map(filePath => path.basename(filePath)),
  };
  process.stdout.write(JSON.stringify(payload));
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
"""
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(session_dir),
            str(require_target_id).lower(),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
    )
    assert result.returncode == 0, (
        f"cleanupStaleChromeSessionArtifacts failed: {result.stderr}\nStdout: {result.stdout}"
    )
    return json.loads(result.stdout.strip())


def _assert_snapshot_page_state_cleared(snapshot_chrome_dir: Path) -> None:
    for file_name in [
        "target_id.txt",
        "url.txt",
        "navigation.json",
    ]:
        assert not (snapshot_chrome_dir / file_name).exists(), (
            f"{file_name} should be removed from snapshot chrome dir during teardown"
        )


def _assert_snapshot_browser_state_cleared(snapshot_chrome_dir: Path) -> None:
    assert not (chrome_runtime_dir(snapshot_chrome_dir) / "chrome.pid").exists()
    for file_name in [
        "cdp_url.txt",
        "chrome.pid",
        "browser.json",
    ]:
        assert not (snapshot_chrome_dir / file_name).exists(), (
            f"{file_name} should be removed from snapshot chrome dir during browser teardown"
        )


def _assert_snapshot_chrome_state_cleared(snapshot_chrome_dir: Path) -> None:
    _assert_snapshot_page_state_cleared(snapshot_chrome_dir)
    _assert_snapshot_browser_state_cleared(snapshot_chrome_dir)


def test_cleanup_chrome_profile_lock_files_removes_all_stale_profile_locks(tmp_path):
    profile_dir = tmp_path / "chrome_profile"
    profile_dir.mkdir()
    for file_name in [
        "SingletonLock",
        "SingletonSocket",
        "SingletonCookie",
        "DevToolsActivePort",
    ]:
        (profile_dir / file_name).write_text("stale")

    script = """
const path = require('path');
const utils = require(process.argv[1]);
const cleaned = utils.cleanupChromeProfileLockFiles(process.argv[2], { quiet: true });
process.stdout.write(JSON.stringify(cleaned.map(filePath => path.basename(filePath)).sort()));
"""
    env = {**os.environ, **get_test_env()}
    result = subprocess.run(
        [env["NODE_BINARY"], "-e", script, str(CHROME_UTILS), str(profile_dir)],
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        "DevToolsActivePort",
        "SingletonCookie",
        "SingletonLock",
        "SingletonSocket",
    ]
    assert not any(profile_dir.iterdir())


def test_cleanup_chrome_profile_lock_files_removes_dangling_symlink_locks(tmp_path):
    profile_dir = tmp_path / "chrome_profile"
    profile_dir.mkdir()
    (profile_dir / "SingletonLock").symlink_to("old-container-46929")
    (profile_dir / "SingletonSocket").symlink_to("/tmp/missing-chrome-socket")
    (profile_dir / "SingletonCookie").symlink_to("5206236564510194239")

    script = """
const path = require('path');
const utils = require(process.argv[1]);
const cleaned = utils.cleanupChromeProfileLockFiles(process.argv[2], { quiet: true });
process.stdout.write(JSON.stringify(cleaned.map(filePath => path.basename(filePath)).sort()));
"""
    env = {**os.environ, **get_test_env()}
    result = subprocess.run(
        [env["NODE_BINARY"], "-e", script, str(CHROME_UTILS), str(profile_dir)],
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        "SingletonCookie",
        "SingletonLock",
        "SingletonSocket",
    ]
    assert not any(profile_dir.iterdir())


def test_chrome_user_data_dir_defaults_to_persona_chrome_profile(tmp_path):
    personas_dir = tmp_path / "personas"
    script = """
const chromeUtils = require(process.argv[1]);
const baseUtils = require(process.argv[2]);
const configPath = process.argv[3];
const config = baseUtils.loadConfig(configPath);
const options = chromeUtils.resolveChromeLaunchOptions(config);
process.stdout.write(options.CHROME_USER_DATA_DIR);
"""
    env = os.environ.copy()
    env.update(get_test_env())
    env["PERSONAS_DIR"] = str(personas_dir)
    env.pop("ACTIVE_PERSONA", None)
    env.pop("CHROME_USER_DATA_DIR", None)

    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(CHROME_UTILS),
            str(CHROME_UTILS.parent.parent / "base" / "utils.js"),
            str(CHROME_UTILS.parent / "config.json"),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == str(personas_dir / "Default" / "chrome_profile")


def _install_test_extension(extensions_dir: Path, env: dict[str, str]) -> dict:
    """Install the shipped uBlock plugin through its real abxpkg provider."""
    plugin_dir = CHROME_UTILS.parent.parent / TEST_EXTENSION_NAME
    loaded = install_required_binary_from_config(
        plugin_dir,
        TEST_EXTENSION_NAME,
        env=env,
    )
    assert loaded.loaded_abspath is not None
    manifest_path = Path(loaded.loaded_abspath)
    assert manifest_path.is_file(), manifest_path
    cache_file = extensions_dir / f"{TEST_EXTENSION_NAME}.extension.json"
    assert cache_file.is_file(), cache_file
    cache_data = json.loads(cache_file.read_text())
    assert cache_data["webstore_id"] == TEST_EXTENSION_WEBSTORE_ID
    return cache_data


def test_cached_extension_respects_plugin_selection_and_enabled_config(tmp_path):
    env = _isolated_test_env(str(tmp_path))
    extensions_dir = Path(get_extensions_dir(env=env))
    cached = _install_test_extension(extensions_dir, env)
    script = "const u=require(process.argv[1]); console.log(JSON.stringify(u.loadInstalledExtensionsFromCache(process.argv[2]).installedExtensions.map(e=>e.name)));"

    def loaded_names(overrides):
        result = subprocess.run(
            [env["NODE_BINARY"], "-e", script, str(CHROME_UTILS), str(extensions_dir)],
            env=env | overrides,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    assert cached["name"] == "ublock"
    assert loaded_names({"PLUGINS": "title,screenshot"}) == []
    assert loaded_names({"PLUGINS": "title,ublock", "UBLOCK_ENABLED": "true"}) == [
        "ublock",
    ]
    assert loaded_names({"PLUGINS": "title,ublock", "UBLOCK_ENABLED": "false"}) == []
    assert loaded_names({"PLUGINS": "", "UBLOCK_ENABLED": "true"}) == ["ublock"]


def _hash_extension_tree(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def test_empty_extension_directory_uses_managed_cache(tmp_path):
    env = _isolated_test_env(tmp_path)
    extensions_dir = Path(get_extensions_dir(env=env))
    cached = _install_test_extension(extensions_dir, env)
    # The saved default is an empty string, meaning the managed lib directory.
    # Keep the installed provider files and exercise the real launch hook.
    env.update(
        ABXPKG_LIB_DIR=str(tmp_path),
        CHROMEWEBSTORE_EXTENSIONS_DIR="",
        PLUGINS="chrome,ublock",
        UBLOCK_ENABLED="true",
        CHROME_HEADLESS="true",
    )
    # Changing the lib root invalidates the shared runtime prepared by the
    # fixture. Install into this root before measuring browser readiness.
    install_chromium_with_abxpkg(env)
    env["CHROMEWEBSTORE_EXTENSIONS_DIR"] = ""
    chrome_dir = Path(env["CRAWL_DIR"]) / "chrome"
    chrome_dir.mkdir()
    process, _cdp_url = launch_chromium_session(
        env,
        chrome_dir,
        "default-extension-cache",
        timeout=45,
    )
    try:
        metadata = json.loads((chrome_dir / "browser.json").read_text())
        extension = next(
            (item for item in metadata["extensions"] if item["name"] == "ublock"),
            None,
        )
        assert extension is not None, metadata
        assert extension["webstore_id"] == cached["webstore_id"]
        assert extension["id"]
        assert not extension.get("load_error"), extension
    finally:
        kill_chromium_session(process, chrome_dir)


@pytest.mark.parametrize(
    "plugin_name",
    ["archivewebpage", "istilldontcareaboutcookies", "ublock"],
)
def test_disabled_extension_prepare_skips_missing_metadata(tmp_path, plugin_name):
    lib_dir = tmp_path / "lib"
    env = _isolated_test_env(tmp_path, ABXPKG_LIB_DIR=str(lib_dir))
    env[f"{plugin_name.upper()}_ENABLED"] = "false"
    plugin = CHROME_UTILS.parent.parent / plugin_name
    # A disabled hook must skip both the launcher's dependency installation
    # and the preparation script's metadata lookup.
    result = subprocess.run(
        [str(plugin / f"on_CrawlSetup__80_{plugin_name}_prepare.py")],
        cwd=env["CRAWL_DIR"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert not list(Path(env["CRAWL_DIR"]).iterdir())
    assert not list(Path(env["CHROMEWEBSTORE_EXTENSIONS_DIR"]).iterdir())
    assert not (lib_dir / "pnpm").exists()
    assert not (lib_dir / "puppeteer").exists()
    assert not (lib_dir / "chromewebstore").exists()


def test_prepared_awp_extension_respects_selection_and_preserves_provider_cache(
    tmp_path,
):
    env = _isolated_test_env(str(tmp_path))
    extensions_dir = Path(get_extensions_dir(env=env))
    loaded = install_required_binary_from_config(
        ARCHIVEWEBPAGE_PLUGIN_DIR,
        "archivewebpage",
        env=env,
    )
    assert loaded.loaded_abspath is not None
    cache_file = extensions_dir / "archivewebpage.extension.json"
    cache_before = cache_file.read_bytes()
    cache = json.loads(cache_before)
    source = Path(cache["unpacked_path"])
    source_digest = _hash_extension_tree(source)
    source_bg = (source / "bg.js").read_bytes()

    prepared = subprocess.run(
        [str(ARCHIVEWEBPAGE_PREPARE_HOOK)],
        cwd=env["CRAWL_DIR"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert prepared.returncode == 0, prepared.stderr
    prepared_file = (
        Path(env["CRAWL_DIR"])
        / "chrome"
        / "extensions"
        / "archivewebpage.extension.json"
    )
    prepared_data = json.loads(prepared_file.read_text())
    prepared_path = Path(prepared_data["unpacked_path"])
    assert prepared_data["name"] == "archivewebpage"
    assert prepared_data["version"] == cache["version"]
    assert prepared_path.is_relative_to(Path(env["PERSONAS_DIR"]))
    prepared_manifest = json.loads((prepared_path / "manifest.json").read_text())
    assert prepared_manifest["version"] == cache["version"]
    prepared_bg = (prepared_path / "bg.js").read_text()
    assert b'"Network.setBypassServiceWorker",{bypass:!0}' in source_bg
    assert '"Network.setBypassServiceWorker",{bypass:!1}' in prepared_bg

    script = """
const chrome = require(process.argv[1]);
const extensions = chrome.loadInstalledExtensionsFromCache().installedExtensions;
process.stdout.write(JSON.stringify(extensions.map(({name, version, unpacked_path}) => ({name, version, unpacked_path}))));
"""

    def selected_extensions(**overrides):
        result = subprocess.run(
            [env["NODE_BINARY"], "-e", script, str(CHROME_UTILS)],
            env=env | overrides,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return result

    selected = selected_extensions(
        PLUGINS="archivewebpage",
        ARCHIVEWEBPAGE_ENABLED="true",
    )
    assert selected.returncode == 0, selected.stderr
    selected_data = json.loads(selected.stdout)
    assert selected_data == [
        {
            "name": "archivewebpage",
            "version": cache["version"],
            "unpacked_path": str(prepared_path),
        },
    ]

    unselected = selected_extensions(
        PLUGINS="title,screenshot",
        ARCHIVEWEBPAGE_ENABLED="true",
    )
    assert unselected.returncode == 0, unselected.stderr
    assert json.loads(unselected.stdout) == []

    disabled = selected_extensions(
        PLUGINS="archivewebpage",
        ARCHIVEWEBPAGE_ENABLED="false",
    )
    assert disabled.returncode == 0, disabled.stderr
    assert json.loads(disabled.stdout) == []

    # Warm starts must republish the per-crawl selection without replacing
    # the extension, and a corrupted worker must never reach Chrome.
    worker = prepared_path / "bg.js"
    before = worker.stat()
    prepared_file.unlink()
    subprocess.run(
        [str(ARCHIVEWEBPAGE_PREPARE_HOOK)],
        cwd=env["CRAWL_DIR"],
        env=env,
        timeout=120,
        check=True,
    )
    assert json.loads(prepared_file.read_text()) == prepared_data
    assert worker.stat().st_ino == before.st_ino
    assert worker.stat().st_mtime_ns == before.st_mtime_ns
    assert worker.read_text() == prepared_bg

    # Image builds ship the same unmodified preparation output beside
    # the installed extensions. A new crawl gets a private persona root.
    bundled = extensions_dir.parent / ".archivewebpage" / prepared_path.name
    assert bundled.is_relative_to(tmp_path.resolve())
    bundled.parent.mkdir()
    prepared_path.rename(bundled)
    worker = bundled / "bg.js"
    other = tmp_path / "other"
    env = env | {"PERSONAS_DIR": str(other / "personas"), "CRAWL_DIR": str(other)}
    other.mkdir()
    prepared_file = other / "chrome" / "extensions" / prepared_file.name
    subprocess.run(
        [str(ARCHIVEWEBPAGE_PREPARE_HOOK)],
        cwd=other,
        env=env,
        timeout=120,
        check=True,
    )
    assert Path(json.loads(prepared_file.read_text())["unpacked_path"]) == bundled
    assert not (other / "personas" / ".archivewebpage").exists()
    assert worker.stat().st_ino == before.st_ino
    assert worker.stat().st_mtime_ns == before.st_mtime_ns

    prepared_file.unlink()
    worker.write_bytes(worker.read_bytes()[:-1])
    damaged = subprocess.run(
        [str(ARCHIVEWEBPAGE_PREPARE_HOOK)],
        cwd=env["CRAWL_DIR"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert damaged.returncode != 0
    assert "differs from pinned service-worker patch" in damaged.stderr
    assert not prepared_file.exists()

    prepared_file.write_text("{malformed json")
    unselected_malformed = selected_extensions(
        PLUGINS="title,screenshot",
        ARCHIVEWEBPAGE_ENABLED="true",
    )
    assert unselected_malformed.returncode == 0, unselected_malformed.stderr
    assert json.loads(unselected_malformed.stdout) == []

    selected_malformed = selected_extensions(
        PLUGINS="archivewebpage",
        ARCHIVEWEBPAGE_ENABLED="true",
    )
    assert selected_malformed.returncode != 0
    assert "SyntaxError" in selected_malformed.stderr

    assert cache_file.read_bytes() == cache_before
    assert _hash_extension_tree(source) == source_digest
    assert (source / "bg.js").read_bytes() == source_bg


def _probe_current_snapshot_page(chrome_session_dir: Path, env: dict) -> dict:
    base_utils = CHROME_UTILS.parent.parent / "base" / "utils.js"
    script = """
const { ensureNodeModuleResolution } = require(process.argv[1]);
ensureNodeModuleResolution(module);
const utils = require(process.argv[2]);
const chromeSessionDir = process.argv[3];
function resolvePuppeteer() {
  for (const moduleName of ['puppeteer-core', 'puppeteer']) {
    try {
      return require(moduleName);
    } catch (error) {}
  }
  throw new Error('Missing puppeteer dependency (need puppeteer-core or puppeteer)');
}
const puppeteer = resolvePuppeteer();
(async () => {
  const { browser, page, targetId } = await utils.connectToPage({
    chromeSessionDir,
    timeoutMs: 10000,
    waitForNavigationComplete: true,
    postLoadDelayMs: 200,
    puppeteer,
  });
  const title = await page.title() || await page.evaluate(() => {
    return document.title || document.querySelector('h1')?.textContent?.trim() || '';
  });
  const payload = {
    title,
    url: page.url(),
    targetId,
    actualTargetId: utils.getTargetIdFromPage(page),
    bodyText: await page.evaluate(() => document.body?.innerText || ''),
  };
  process.stdout.write(JSON.stringify(payload));
  await browser.disconnect();
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
"""
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            script,
            str(base_utils),
            str(CHROME_UTILS),
            str(chrome_session_dir),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert result.returncode == 0, (
        f"snapshot page probe should succeed:\nStdout: {result.stdout}\nStderr: {result.stderr}"
    )
    return json.loads(result.stdout)


@pytest.mark.parametrize("plugin_name", ["ublock", "archivewebpage", "claudechrome"])
def test_extension_identity_and_indexeddb_survive_browser_restart(
    tmp_path,
    plugin_name,
):
    env = _isolated_test_env(tmp_path)
    loaded = install_required_binary_from_config(
        CHROME_UTILS.parent.parent / plugin_name,
        plugin_name,
        env=env,
    )
    assert loaded.loaded_abspath is not None
    cached = json.loads(
        (
            Path(get_extensions_dir(env=env)) / f"{plugin_name}.extension.json"
        ).read_text(),
    )
    source_manifest = Path(cached["unpacked_path"]) / "manifest.json"
    before = source_manifest.read_bytes()
    assert bool(json.loads(before).get("key")) == (plugin_name == "claudechrome")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const utils = require(process.argv[1]);
const extension = JSON.parse(process.argv[2]);
const root = process.argv[3];
const runs = [];
(async () => {
  const persona = process.env.ACTIVE_PERSONA;
  for (let index = 0; index < 5; index++) {
    // Restart, clone the same persona, switch to an independent persona,
    // then switch back. Only the installed extension code is shared.
    const separate = index === 3;
    process.env.ACTIVE_PERSONA = separate ? 'Other' : persona;
    if (index === 2) {
      const clonedPersonas = path.join(root, 'cloned-personas');
      await fs.promises.cp(process.env.PERSONAS_DIR, clonedPersonas, {recursive: true});
      process.env.PERSONAS_DIR = clonedPersonas;
    }
    const outputDir = path.join(root, `browser-${index}`);
    const launch = await utils.launchChromium({binary: process.env.CHROME_BINARY, outputDir, enableExtensionDebugging: true});
    assert(launch.success, launch.error);
    const browser = await utils.connectToBrowserEndpoint(utils.resolvePuppeteerModule(), launch.cdpUrl, {defaultViewport: null});
    try {
      const loaded = [{...extension}];
      await utils.loadUnpackedExtensionsIntoBrowser(browser, loaded, 30000);
      const current = loaded[0];
      const profile = path.join(process.env.PERSONAS_DIR, process.env.ACTIVE_PERSONA, 'chrome_profile');
      assert.equal(utils.resolveChromeLaunchOptions().CHROME_USER_DATA_DIR, profile);
      assert(current.unpacked_path.startsWith(profile + path.sep));
      const manifest = utils.loadExtensionManifest(current.unpacked_path);
      runs.push({id: current.id, path: current.unpacked_path, endpoint: launch.cdpUrl});
      const original = JSON.parse(fs.readFileSync(path.join(extension.unpacked_path, 'manifest.json')));
      if (index) {
        assert.notEqual(runs[0].endpoint, launch.cdpUrl);
        assert.notEqual(runs[0].path, current.unpacked_path);
        if (separate && !original.key) {
          assert.notEqual(current.id, runs[0].id, 'Independent persona reused a generated key');
        } else {
          assert.equal(current.id, runs[0].id, 'Restart changed the installed extension storage origin');
        }
      }
      if (original.key) {
        assert.equal(fs.readFileSync(path.join(current.unpacked_path, 'manifest.json'), 'utf8'), fs.readFileSync(path.join(extension.unpacked_path, 'manifest.json'), 'utf8'));
      } else {
        const {key, ...rest} = manifest;
        assert.deepEqual(rest, original);
        assert.equal(require('node:crypto').createPublicKey({key: Buffer.from(key, 'base64'), type: 'spki', format: 'der'}).asymmetricKeyType, 'ed25519');
      }
      const workerUrl = `chrome-extension://${current.id}/${manifest.background.service_worker.replace(/^\/+/, '')}`;
      const target = await utils.waitForExtensionTargetHandle(browser, current.id, 10000, workerUrl,
        manifest.action?.default_popup ? {wakePath: `/${manifest.action.default_popup}`} : {});
      const worker = await target.worker();
      assert(worker, 'Real extension service worker unavailable');
      const value = await worker.evaluate(async (write) => {
        const db = await new Promise((resolve, reject) => {
          const request = indexedDB.open('archivebox-identity-regression', 1);
          request.onupgradeneeded = () => request.result.createObjectStore('saved');
          request.onsuccess = () => resolve(request.result);
          request.onerror = () => reject(request.error);
        });
        try {
          if (write) await new Promise((resolve, reject) => {
            const transaction = db.transaction('saved', 'readwrite');
            transaction.objectStore('saved').put(new Uint8Array([0, 17, 128, 255]), 'bytes');
            transaction.oncomplete = resolve;
            transaction.onerror = () => reject(transaction.error);
          });
          return await new Promise((resolve, reject) => {
            const request = db.transaction('saved').objectStore('saved').get('bytes');
            request.onsuccess = () => resolve(Array.from(request.result || []));
            request.onerror = () => reject(request.error);
          });
        } finally { db.close(); }
      }, index === 0);
      assert.deepEqual(value, separate ? [] : [0, 17, 128, 255]);
      const url = 'https://www.freebsd.org/';
      if (!index) await browser.setCookie({name:'persona', value:persona, url, expires:Date.now()/1000+3600});
      const cookie = (await browser.cookies()).find(item => item.name === 'persona');
      assert.equal(cookie?.value, separate ? undefined : persona);
    } finally {
      try { assert(await utils.closeBrowserInChromeSession({outputDir, cdpUrl: launch.cdpUrl, pid: launch.pid, processIsLocal: true})); }
      finally { await browser.disconnect(); }
    }
  }
  console.log(JSON.stringify(runs));
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
    source_dir = source_manifest.parent
    source_digest = _hash_extension_tree(source_dir)
    source_modes = {
        p: p.stat().st_mode & 0o777 for p in [source_dir, *source_dir.rglob("*")]
    }
    try:
        for p in source_modes:
            p.chmod(0o555 if p.is_dir() else 0o444)
        result = subprocess.run(
            [
                env["NODE_BINARY"],
                "-e",
                script,
                str(CHROME_UTILS),
                json.dumps(cached),
                str(tmp_path),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        for p, mode in source_modes.items():
            p.chmod(mode)
    assert result.returncode == 0, result.stderr
    assert source_manifest.read_bytes() == before
    assert _hash_extension_tree(source_dir) == source_digest


def test_load_cached_extension_publishes_runtime_id_without_stale_target_state():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir_path = Path(tmpdir)
        env = _isolated_test_env(
            tmpdir,
        )
        extensions_dir = Path(get_extensions_dir(env=env))
        cached_ext = _install_test_extension(extensions_dir, env)
        output_dir = tmpdir_path / "chrome"
        script = r"""
const chromeUtils = require(process.argv[1]);
const outputDir = process.argv[2];
const extensionJson = process.argv[3];

(async () => {
  const extension = JSON.parse(extensionJson);
  const binary = process.env.CHROME_BINARY;
  const result = await chromeUtils.launchChromium({
    binary,
    outputDir,
    enableExtensionDebugging: true,
  });
  if (!result.success) {
    throw new Error(result.error || 'Chrome launch failed');
  }
  const puppeteer = chromeUtils.resolvePuppeteerModule();
  const browser = await chromeUtils.connectToBrowserEndpoint(puppeteer, result.cdpUrl, {
    defaultViewport: null,
  });
  try {
    const extensions = [extension];
    await chromeUtils.loadUnpackedExtensionsIntoBrowser(browser, extensions, 30000);
    const launchMetadata = {...extensions[0]};
    const manifest = chromeUtils.loadExtensionManifest(extensions[0].unpacked_path);
    const preferredTargetUrl = `chrome-extension://${extensions[0].id}/${manifest.background.service_worker.replace(/^\/+/, '')}`;
    const extensionTarget = await chromeUtils.waitForExtensionTargetHandle(
      browser,
      extensions[0].id,
      5000,
      preferredTargetUrl,
      { wakePath: `/${manifest.action.default_popup}` },
    );
    const attachedExtension = await chromeUtils.loadExtensionFromTarget(
      extensions,
      extensionTarget,
    );
    const targets = browser.targets()
      .filter(target => target.url().includes(extensions[0].id))
      .map(target => ({ type: target.type(), url: target.url() }));
    const wakePath = `/${extensions[0].manifest.action.default_popup}`;
    const wakeUrl = `chrome-extension://${extensions[0].id}${wakePath}`;
    let targetError = null;
    try {
      await chromeUtils.waitForExtensionTargetHandle(
        browser,
        extensions[0].id,
        1,
        `${wakeUrl}-never-matches`,
        { wakePath },
      );
    } catch (error) {
      targetError = `${error.name}: ${error.message}`;
    }
    const wakePageStillOpen = (await browser.pages())
      .some(page => page.url() === wakeUrl);
    const runtimePath = extensions[0].unpacked_path;
    const manifestInode = require('fs').statSync(`${runtimePath}/manifest.json`).ino;
    await chromeUtils.loadUnpackedExtensionsIntoBrowser(browser, extensions, 30000);
    require('assert').strictEqual(extensions[0].unpacked_path, runtimePath);
    require('assert').strictEqual(
      require('fs').statSync(`${runtimePath}/manifest.json`).ino,
      manifestInode,
    );
    await chromeUtils.sendBrowserCommand(browser, 'Extensions.uninstall', {
      id: extensions[0].id,
    });
    const missingTargets = [];
    browser.on('targetcreated', target => missingTargets.push(target));
    const missingStarted = Date.now();
    let missingError = '';
    try {
      await chromeUtils.waitForExtensionTargetHandle(
        browser, extensions[0].id, 5000, preferredTargetUrl, { wakePath },
      );
    } catch (error) {
      missingError = error.message;
    }
    const missingElapsed = Date.now() - missingStarted;
    require('assert')(missingElapsed < 1000, `Unavailable extension waited ${missingElapsed}ms: ${missingError}`);
    require('assert').strictEqual(missingError, `Extension ${extensions[0].id} is not installed`);
    require('assert').strictEqual(missingTargets.length, 0, 'Missing extension created a helper target');
    process.stdout.write(JSON.stringify({
      cdpUrl: result.cdpUrl,
      extension: extensions[0],
      launchMetadata,
      attachedExtension,
      targets,
      targetError,
      wakePageStillOpen,
    }));
  } finally {
    // This test owns the launched process. Browser.close() only acknowledges
    // shutdown; profile writers can still be alive when TemporaryDirectory is
    // removed, masking the actual assertion with a directory-not-empty error.
    try {
      require('assert')(await chromeUtils.killChrome(result.pid, outputDir), 'Chrome process tree did not exit');
    } finally {
      await browser.disconnect();
    }
  }
})().catch((error) => {
  console.error(error && (error.stack || error.message || String(error)));
  process.exit(1);
});
"""
        extensions_dir.chmod(0o555)
        source_dir = Path(cached_ext["unpacked_path"])
        source_directories = [
            source_dir,
            *(p for p in source_dir.rglob("*") if p.is_dir()),
        ]
        for directory in source_directories:
            directory.chmod(0o555)
        try:
            result = subprocess.run(
                [
                    env["NODE_BINARY"],
                    "-e",
                    script,
                    str(CHROME_UTILS),
                    str(output_dir),
                    json.dumps(cached_ext),
                ],
                capture_output=True,
                text=True,
                timeout=120,
                env=env,
            )
        finally:
            for directory in source_directories:
                directory.chmod(0o755)
            extensions_dir.chmod(0o755)

        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert payload["extension"]["id"], payload
        assert payload["extension"]["unpacked_path"] != str(source_dir)
        assert not (source_dir / "_metadata").exists()
        launch_metadata = payload["launchMetadata"]
        assert launch_metadata["id"] == payload["extension"]["id"], payload
        assert launch_metadata["manifest_version"] == 3, payload
        assert "target" not in launch_metadata, payload
        assert "target_type" not in launch_metadata, payload
        assert "target_url" not in launch_metadata, payload
        assert "target_error" not in launch_metadata, payload
        target_url = payload["attachedExtension"].get("target_url", "")
        assert target_url.startswith(
            f"chrome-extension://{payload['extension']['id']}/",
        ), payload
        assert any(target.get("url") == target_url for target in payload["targets"])
        assert "load_error" not in payload["extension"], payload
        assert any(target["type"] == "service_worker" for target in payload["targets"])
        assert payload["targetError"].startswith("TimeoutError:"), payload
        assert payload["wakePageStillOpen"] is False, payload


def test_launch_chromium_replaces_static_user_agent_version_with_real_browser_version(
    tmp_path: Path,
):
    env = _isolated_test_env(
        tmp_path,
        CHROME_USER_AGENT="Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    )
    output_dir = tmp_path / "chrome"
    script = r"""
const { execFileSync } = require('child_process');
  const chromeUtils = require(process.argv[1]);
  const outputDir = process.argv[2];

(async () => {
  const binary = process.env.CHROME_BINARY;
  const versionOutput = execFileSync(binary, ['--version'], { encoding: 'utf8' }).trim();
  const expectedVersion = chromeUtils.parseChromiumUserAgentVersion(versionOutput);
  const result = await chromeUtils.launchChromium({
    binary,
    outputDir,
  });
  if (!result.success) {
    throw new Error(result.error || 'Chrome launch failed');
  }
  const puppeteer = chromeUtils.resolvePuppeteerModule();
  const browser = await chromeUtils.connectToBrowserEndpoint(puppeteer, result.cdpUrl, {
    defaultViewport: null,
  });
  try {
    const page = await browser.newPage();
    const userAgent = await page.evaluate(() => navigator.userAgent);
    process.stdout.write(JSON.stringify({ expectedVersion, userAgent }));
  } finally {
    await browser.close().catch(() => {});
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
            str(output_dir),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["expectedVersion"]
    assert f"Chrome/{payload['expectedVersion']}" in payload["userAgent"]
    assert "Chrome/131.0.0.0" not in payload["userAgent"]


def _cleanup_launch_process(
    chrome_launch_process: subprocess.Popen[str] | None,
    chrome_dir: Path,
) -> None:
    if chrome_launch_process is not None:
        kill_chromium_session(chrome_launch_process, chrome_dir)


@pytest.mark.parametrize("isolation", ["crawl", "snapshot"])
@pytest.mark.parametrize("keepalive", [False, True])
def test_shutdown_clears_service_worker_caches_and_preserves_login_storage(
    tmp_path,
    httpserver,
    isolation,
    keepalive,
):
    httpserver.expect_request("/").respond_with_data(
        "<title>Persistent login</title>",
        content_type="text/html",
    )
    httpserver.expect_request("/favicon.ico").respond_with_data("", status=204)
    httpserver.expect_request("/sw.js").respond_with_data(
        "self.addEventListener('activate', event => event.waitUntil(clients.claim()));"
        "self.addEventListener('fetch', event => {if(new URL(event.request.url).pathname === '/worker-state')"
        "event.respondWith(new Response('worker alive'));});",
        content_type="application/javascript",
    )
    env = _isolated_test_env(
        tmp_path,
        CHROME_ISOLATION=isolation,
        CHROME_KEEPALIVE=str(keepalive).lower(),
    )
    chrome_dir = (
        Path(env["CRAWL_DIR"] if isolation == "crawl" else env["SNAP_DIR"]) / "chrome"
    )
    chrome_dir.mkdir(parents=True)
    hook = CHROME_LAUNCH_HOOK if isolation == "crawl" else CHROME_SNAPSHOT_LAUNCH_HOOK
    script = r"""
const fs = require('fs'), assert = require('node:assert/strict');
const utils = require(process.argv[1]);
(async () => {
  const browser = await utils.resolvePuppeteerModule().connect({browserWSEndpoint:fs.readFileSync(process.argv[2], 'utf8').trim()});
  try {
    const page = await browser.newPage();
    await page.goto(process.argv[3]);
    const state = await page.evaluate(async seed => {
      if (seed) {
        await navigator.serviceWorker.register('/sw.js');
        await navigator.serviceWorker.ready;
        document.cookie = 'login=preserve; path=/; max-age=3600';
        localStorage.setItem('login', 'preserve');
      }
      const bucket = await navigator.storageBuckets.open('login-state');
      if (seed) {
        for (const storage of [caches, bucket.caches]) {
          const cache = await storage.open('capture-cache');
          await cache.put('/cached', new Response(new Uint8Array(1024 * 1024)));
        }
      }
      const login = await new Promise((resolve, reject) => {
        const request = indexedDB.open('login', 1);
        request.onupgradeneeded = () => request.result.createObjectStore('state');
        request.onerror = () => reject(request.error);
        request.onsuccess = () => {
          const db = request.result, tx = db.transaction('state', seed ? 'readwrite' : 'readonly');
          if (seed) tx.objectStore('state').put('preserve', 'login');
          const value = tx.objectStore('state').get('login');
          tx.oncomplete = () => {db.close(); resolve(value.result);};
          tx.onerror = () => reject(tx.error);
        };
      });
      return {cache:await caches.keys(), bucket:await bucket.caches.keys(), cookie:document.cookie,
        local:localStorage.getItem('login'), login, worker:Boolean(await navigator.serviceWorker.getRegistration())};
    }, process.argv[4] === 'seed');
    if (process.argv[4] !== 'seed') assert.equal(await page.evaluate(() => fetch('/worker-state').then(r=>r.text())), 'worker alive');
    process.stdout.write(JSON.stringify(state));
    await page.close();
  } finally {await browser.disconnect();}
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    process = None
    with (tmp_path / "launch.log").open("w+") as log:
        try:
            for phase in ("seed", "read"):
                if phase == "seed" or not keepalive:
                    process = subprocess.Popen(
                        [str(hook)],
                        cwd=chrome_dir,
                        env=env,
                        stdout=log,
                        stderr=log,
                        text=True,
                    )
                    wait_for_chrome_session_state(
                        chrome_dir,
                        env=env,
                        require_browser_ready=True,
                    )
                result = subprocess.run(
                    [
                        env["NODE_BINARY"],
                        "-e",
                        script,
                        str(CHROME_UTILS),
                        str(chrome_dir / "cdp_url.txt"),
                        httpserver.url_for("/"),
                        phase,
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                assert result.returncode == 0, result.stderr
                state = json.loads(result.stdout)
                assert state["cookie"] == "login=preserve"
                assert state["local"] == state["login"] == "preserve"
                assert state["worker"] is True
                expected = ["capture-cache"] if phase == "seed" or keepalive else []
                assert state["cache"] == state["bucket"] == expected
                if phase == "seed":
                    assert process is not None
                    process.send_signal(signal.SIGTERM)
                    process.wait(timeout=20)
                    assert process.returncode == 0, (
                        tmp_path / "launch.log"
                    ).read_text()
        finally:
            if process is not None:
                kill_chromium_session(process, chrome_dir)


def _run_keepalive_launch(
    command: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    timeout: int,
    capture_output: bool,
    text: bool,
) -> subprocess.CompletedProcess[str]:
    """Exercise daemon readiness and SIGTERM cleanup while retaining its browser."""
    assert capture_output and text
    assert env["CHROME_KEEPALIVE"] == "true"
    with tempfile.TemporaryDirectory(prefix="chrome-keepalive-launch-") as log_dir:
        stdout_path = Path(log_dir) / "stdout.log"
        stderr_path = Path(log_dir) / "stderr.log"
        with stdout_path.open("w") as stdout, stderr_path.open("w") as stderr:
            process = LoggedPopen(
                command,
                cwd=cwd,
                env=env,
                stdout=stdout,
                stderr=stderr,
                text=True,
            )
        deadline = time.monotonic() + timeout
        try:
            # Fresh process output distinguishes this launch from reused session markers.
            while True:
                output = stdout_path.read_text()
                errors = stderr_path.read_text()
                assert process.poll() is None, (output, errors, process.returncode)
                if "session started" in output:
                    break
                assert time.monotonic() < deadline, (output, errors)
                time.sleep(0.1)
            remaining = int(deadline - time.monotonic())
            assert remaining > 0, (output, errors)
            state = wait_for_chrome_session_state(
                Path(cwd),
                env=env,
                timeout_seconds=remaining,
                require_browser_ready=True,
                require_connectable=True,
            )
            process.send_signal(signal.SIGTERM)
            process.wait(timeout=15)
            output = stdout_path.read_text()
            errors = stderr_path.read_text()
            assert process.returncode == 0, (output, errors)
            if state.get("pid"):
                assert is_pid_alive(int(state["pid"])), (
                    "Keepalive browser died during SIGTERM cleanup"
                )
            fetch_devtools_targets(state["cdpUrl"])
            return subprocess.CompletedProcess(
                command,
                process.returncode,
                output,
                errors,
            )
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def _launch_keepalive_local_provider_browser(
    tmpdir: str | Path,
    *,
    crawl_dir_name: str,
) -> tuple[Path, Path, dict, str, int]:
    provider_dir = Path(tmpdir) / crawl_dir_name
    provider_dir.mkdir()
    provider_chrome_dir = provider_dir / "chrome"
    provider_chrome_dir.mkdir()

    provider_env = _isolated_test_env(
        tmpdir,
        CRAWL_DIR=str(provider_dir),
        PERSONAS_DIR=str(provider_dir / "personas"),
        CHROME_HEADLESS="true",
        CHROME_KEEPALIVE="true",
    )
    provider_launch = _run_keepalive_launch(
        [str(CHROME_LAUNCH_HOOK), f"--crawl-id={crawl_dir_name}"],
        cwd=str(provider_chrome_dir),
        capture_output=True,
        text=True,
        timeout=60,
        env=provider_env,
    )
    assert provider_launch.returncode == 0, (
        f"provider launch should succeed:\nStdout: {provider_launch.stdout}\nStderr: {provider_launch.stderr}"
    )

    cdp_url = (provider_chrome_dir / "cdp_url.txt").read_text().strip()
    pid = int(
        (chrome_runtime_dir(provider_chrome_dir) / "chrome.pid").read_text().strip(),
    )
    assert cdp_url.startswith("ws://"), cdp_url
    assert is_pid_alive(pid), f"provider browser pid should be running: {pid}"
    return provider_dir, provider_chrome_dir, provider_env, cdp_url, pid


def _launch_snapshot_tab_allowing_optional_pid(
    *,
    snapshot_chrome_dir: Path,
    tab_env: dict[str, str],
    test_url: str,
    snapshot_id: str,
    crawl_id: str,
    require_pid: bool,
    timeout: int = 60,
) -> LoggedPopen:
    return launch_snapshot_tab(
        snapshot_chrome_dir=snapshot_chrome_dir,
        tab_env=tab_env,
        test_url=test_url,
        snapshot_id=snapshot_id,
        crawl_id=crawl_id,
        timeout=timeout,
        require_pid=require_pid,
    )


def _isolated_test_env(tmpdir: str | Path, **updates: str) -> dict:
    tmpdir = Path(tmpdir).resolve()
    env = get_test_env()

    snap_dir = tmpdir / "snap"
    crawl_dir = tmpdir / "crawl"
    personas_dir = tmpdir / "personas"
    chromewebstore_extensions_dir = tmpdir / "chromewebstore" / "extensions"
    home_dir = tmpdir / "home"
    xdg_config_home = home_dir / ".config"
    xdg_cache_home = home_dir / ".cache"
    xdg_data_home = home_dir / ".local" / "share"
    lib_dir = Path(env["ABXPKG_LIB_DIR"]).resolve()

    for path in (
        snap_dir,
        crawl_dir,
        personas_dir,
        chromewebstore_extensions_dir,
        home_dir,
        xdg_config_home,
        xdg_cache_home,
        xdg_data_home,
    ):
        path.mkdir(parents=True, exist_ok=True)

    env.update(
        {
            "SNAP_DIR": str(snap_dir),
            "CRAWL_DIR": str(crawl_dir),
            "ABXPKG_LIB_DIR": str(lib_dir),
            "PERSONAS_DIR": str(personas_dir),
            "ACTIVE_PERSONA": "Default",
            "ABXPKG_CHROMEWEBSTORE_ROOT": str(
                chromewebstore_extensions_dir.parent,
            ),
            "CHROMEWEBSTORE_EXTENSIONS_DIR": str(chromewebstore_extensions_dir),
            "HOME": str(home_dir),
            "XDG_CONFIG_HOME": str(xdg_config_home),
            "XDG_CACHE_HOME": str(xdg_cache_home),
            "XDG_DATA_HOME": str(xdg_data_home),
        },
    )
    for inherited_key in (
        "CHROME_DOWNLOADS_DIR",
        "CHROME_USER_DATA_DIR",
        "COOKIES_FILE",
    ):
        env.pop(inherited_key, None)
    env.update(updates)
    returncode, extensions_stdout, extensions_stderr = _call_chrome_utils(
        "getExtensionsDir",
        env=env,
        resolve_required_binary_env=False,
    )
    if returncode != 0 or not extensions_stdout.strip():
        raise RuntimeError(
            "chrome utils failed to resolve Chrome extensions dir: "
            f"{extensions_stderr or extensions_stdout}",
        )
    assert Path(extensions_stdout.strip()).resolve() == chromewebstore_extensions_dir
    assert_isolated_snapshot_env(env)
    return env


@pytest.fixture(scope="session", autouse=True)
def _ensure_chrome_prereqs(ensure_chromium_and_puppeteer_installed):
    """Make the shared Chrome install fixture autouse for this module."""
    return ensure_chromium_and_puppeteer_installed


def test_hook_scripts_exist():
    """Verify chrome hooks exist."""
    assert CHROME_LAUNCH_HOOK.exists(), f"Hook not found: {CHROME_LAUNCH_HOOK}"
    assert CHROME_TAB_HOOK.exists(), f"Hook not found: {CHROME_TAB_HOOK}"
    assert CHROME_NAVIGATE_HOOK.exists(), f"Hook not found: {CHROME_NAVIGATE_HOOK}"


def test_verify_chrome_available():
    """Verify Chrome is available via CHROME_BINARY env var."""
    chrome_binary = os.environ["CHROME_BINARY"]

    assert chrome_binary, "Chrome binary should be set by the abxpkg fixture"
    assert Path(chrome_binary).exists(), (
        f"Chrome binary should exist at {chrome_binary}"
    )

    # Verify it's actually a Chrome-family browser by checking version
    result = subprocess.run(
        [chrome_binary, "--version"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, f"Failed to get Chrome version: {result.stderr}"
    assert any(
        browser_name in result.stdout for browser_name in ("Chrome", "Chromium")
    ), f"Unexpected version output: {result.stdout}"
    script = "const utils = require(process.argv[1]); process.stdout.write(String(utils.isSupportedChromiumVersionOutput(process.argv[2])));"
    env = {**os.environ, **get_test_env()}
    support_result = subprocess.run(
        [env["NODE_BINARY"], "-e", script, str(CHROME_UTILS), result.stdout],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )
    assert support_result.returncode == 0, support_result.stderr
    assert support_result.stdout == "true", (
        f"Chromium >=156 is required, got: {result.stdout}"
    )


@pytest.mark.parametrize(
    ("in_docker", "sandbox", "enabled"),
    [
        ("false", None, True),
        ("true", None, False),
        ("true", "true", True),
        ("false", "false", False),
    ],
)
def test_chrome_launch_sandbox(tmp_path, in_docker, sandbox, enabled):
    """Headless Chrome uses the Docker default unless explicitly configured."""
    env = _isolated_test_env(
        tmp_path,
        IN_DOCKER=in_docker,
        CHROME_HEADLESS="true",
        DISPLAY="",
    )
    if sandbox is None:
        env.pop("CHROME_SANDBOX", None)
    else:
        env["CHROME_SANDBOX"] = sandbox
    chrome_dir = Path(env["CRAWL_DIR"]) / "chrome"
    chrome_dir.mkdir(exist_ok=True)
    chrome_launch_process = None
    try:
        chrome_launch_process, _cdp_url = launch_chromium_session(
            env,
            chrome_dir,
            "test-sandbox",
        )
        cmd_contents = (chrome_dir / "cmd.sh").read_text()
        assert "--headless=new" in cmd_contents, cmd_contents
        assert ("--no-sandbox" in cmd_contents) is not enabled, cmd_contents
        assert ("--disable-setuid-sandbox" in cmd_contents) is not enabled, cmd_contents
    finally:
        if chrome_launch_process is not None:
            kill_chromium_session(chrome_launch_process, chrome_dir)


def test_chrome_launch_configures_downloads_via_cdp_not_profile_prefs():
    """CHROME_DOWNLOADS_DIR should be applied via CDP after launch, not by prewriting profile prefs."""
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        chrome_dir = crawl_dir / "chrome"
        downloads_dir = Path(tmpdir) / "chrome_downloads"
        chrome_dir.mkdir(parents=True)
        downloads_dir.mkdir(parents=True)

        env = _isolated_test_env(
            tmpdir,
            CHROME_HEADLESS="true",
            CHROME_DOWNLOADS_DIR=str(downloads_dir),
            CHROME_ARGS_EXTRA='["--disable-features=Translate,MediaRouter"]',
        )
        user_data_dir = Path(env["PERSONAS_DIR"]) / "Default" / "chrome_profile"

        chrome_launch_process, _cdp_url = launch_chromium_session(
            env,
            chrome_dir,
            "test-downloads-via-cdp",
        )
        try:
            command = (chrome_dir / "cmd.sh").read_text()
            assert command.count("--disable-features=") == 1, command
            assert "HttpsFirstBalancedModeAutoEnable" in command, command
            for feature in (
                "NetworkTimeServiceQuerying",
                "AimEnabled",
                "AutofillServerCommunication",
            ):
                assert command.count(feature) == 1, command
            assert "Translate,MediaRouter" in command, command
            assert "--enable-features=ThrottleMainFrameTo60Hz" in command, command
            assert "--disable-frame-rate-limit" not in command, command
            chrome_launch_process._stderr_handle.flush()
            stderr = chrome_launch_process._stderr_log.read_text(
                encoding="utf-8",
                errors="replace",
            )
            assert "Configured Chrome download directory via CDP" in stderr, stderr
            assert "Set Chrome download directory:" not in stderr, stderr

            prefs_path = user_data_dir / "Default" / "Preferences"
            if prefs_path.exists():
                prefs = json.loads(prefs_path.read_text())
                assert prefs.get("download", {}).get("default_directory") != str(
                    downloads_dir,
                ), prefs
        finally:
            kill_chromium_session(chrome_launch_process, chrome_dir)


def test_crawl_daemon_reports_lost_browser(tmp_path):
    env = _isolated_test_env(tmp_path, CHROME_ISOLATION="crawl", CHROME_HEADLESS="true")
    chrome_dir = Path(env["CRAWL_DIR"]) / "chrome"
    launch, cdp_url = launch_chromium_session(env, chrome_dir, "lost-browser")
    try:
        # Lose the real browser after readiness, while the hook is still
        # responsible for keeping the shared session alive for future tabs.
        assert _probe_browser_page_via_cdp(cdp_url, env)["targetId"]
        assert launch._chrome_pid and launch._chrome_pid > 0
        os.kill(launch._chrome_pid, signal.SIGKILL)
        assert launch.wait(timeout=15) == 1
        assert "SIGKILL" in launch._stderr_log.read_text()
        assert not (chrome_dir / "cdp_url.txt").exists()
    finally:
        kill_chromium_session(launch, chrome_dir)


def test_chrome_launch_and_tab_creation(chrome_test_url):
    """Integration test: Launch Chrome at crawl level and create tab at snapshot level."""
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir()
        chrome_dir = crawl_dir / "chrome"
        chrome_dir.mkdir()

        # Get test environment with NODE_MODULES_DIR set
        env = _isolated_test_env(
            tmpdir,
            CHROME_HEADLESS="true",
            CRAWL_DIR=str(crawl_dir),
        )

        chrome_launch_process, cdp_url = launch_chromium_session(
            env,
            chrome_dir,
            "test-crawl-123",
            timeout=45,
        )

        assert (chrome_dir / "cdp_url.txt").exists(), "cdp_url.txt should exist"
        assert (chrome_runtime_dir(chrome_dir) / "chrome.pid").exists(), (
            "chrome.pid should exist"
        )

        chrome_pid = int(
            (chrome_runtime_dir(chrome_dir) / "chrome.pid").read_text().strip(),
        )

        assert cdp_url.startswith("ws://"), (
            f"CDP URL should be WebSocket URL: {cdp_url}"
        )
        assert chrome_pid > 0, "Chrome PID should be valid"

        page_probe = _probe_browser_page_via_cdp(cdp_url, env)
        assert page_probe["url"] == "about:blank", page_probe
        assert page_probe["targetId"], page_probe

        # Verify Chrome process is running
        try:
            os.kill(chrome_pid, 0)
        except OSError:
            raise AssertionError(f"Chrome process {chrome_pid} is not running")

        # Create snapshot directory and tab
        snapshot_dir = Path(tmpdir) / "snapshot1"
        snapshot_dir.mkdir()
        snapshot_chrome_dir = snapshot_dir / "chrome"
        snapshot_chrome_dir.mkdir()

        # Launch tab at snapshot level
        env["CRAWL_DIR"] = str(crawl_dir)
        env["SNAP_DIR"] = str(snapshot_dir)
        tab_process = launch_snapshot_tab(
            snapshot_chrome_dir=snapshot_chrome_dir,
            tab_env=env,
            test_url=chrome_test_url,
            snapshot_id="snap-123",
            crawl_id="test-crawl-123",
        )

        # Verify tab creation outputs
        assert (snapshot_chrome_dir / "cdp_url.txt").exists(), (
            "Snapshot cdp_url.txt should exist"
        )
        assert (snapshot_chrome_dir / "target_id.txt").exists(), (
            "target_id.txt should exist"
        )
        assert (snapshot_chrome_dir / "url.txt").exists(), "url.txt should exist"

        target_id = (snapshot_chrome_dir / "target_id.txt").read_text().strip()
        assert len(target_id) > 0, "Target ID should not be empty"

        # Cleanup: Kill Chrome and launch process
        tab_process.send_signal(signal.SIGTERM)
        tab_process.wait(timeout=10)
        _cleanup_launch_process(chrome_launch_process, chrome_dir)


def test_browser_observer_keeps_live_state_in_tmp_dir_not_crawl_dir(httpserver):
    """ArchiveBox's browser observer rewrites tabs.json on every title, focus
    and navigation event, and frame mailboxes up to 10x/second per viewed tab.
    Archive dirs may be slow remote storage (e.g. FUSE with symlinks
    stored as files), where every rewrite costs FUSE lookups/creates/renames,
    so this live state must live under local TMP_DIR, not the crawl dir."""
    httpserver.expect_request("/clock").respond_with_data(
        "<title>t0</title><body><h1 id='clock'></h1><script>let n=0;"
        "setInterval(()=>{document.title='t'+(++n);"
        "clock.textContent=Date.now()},50)</script></body>",
        content_type="text/html",
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_dir = Path(tmpdir).resolve() / "runtime-tmp"
        with chrome_session(
            Path(tmpdir),
            crawl_id="observer-crawl",
            snapshot_id="observer-snap",
            test_url=httpserver.url_for("/clock"),
            env_overrides={"ABX_RUNTIME": "archivebox", "TMP_DIR": str(tmp_dir)},
        ) as (_launch, _pid, snapshot_chrome_dir, _env):
            crawl_chrome_dir = (
                Path(tmpdir).resolve() / "crawl" / "observer-crawl" / "chrome"
            )
            runtime = chrome_runtime_dir(crawl_chrome_dir, _env)
            assert int((runtime / "chrome.pid").read_text()) == _pid
            assert (runtime / "persona_state.json").is_file()
            for directory in (crawl_chrome_dir, snapshot_chrome_dir):
                assert not (directory / "chrome.pid").exists()
                assert not (directory / "persona_state.json").exists()
            cdp_url = (crawl_chrome_dir / "cdp_url.txt").read_text().strip()
            target_id = (snapshot_chrome_dir / "target_id.txt").read_text().strip()
            live_dir = (
                tmp_dir
                / "chrome_browser"
                / hashlib.sha256(cdp_url.encode()).hexdigest()
            )

            # The observer publishes a tab as soon as it sees the target, with
            # an empty title until CDP reports the document's title, so wait
            # for a published state that has caught up to the page's title.
            deadline = time.monotonic() + 15
            state: dict = {}
            tab = None
            while time.monotonic() < deadline and (
                tab is None or not tab["title"].startswith("t")
            ):
                try:
                    state = json.loads((live_dir / "tabs.json").read_text())
                    tab = next(
                        (
                            item
                            for item in state["tabs"]
                            if item["target_id"] == target_id
                            and item["url"].endswith("/clock")
                        ),
                        None,
                    )
                except (OSError, ValueError):
                    pass
                time.sleep(0.1)
            assert tab is not None, sorted(map(str, tmp_dir.rglob("*")))
            assert state["cdp_url"] == cdp_url and state["connected"] is True
            assert is_pid_alive(state["owner_pid"])
            assert tab["available"] is True and tab["title"].startswith("t")

            # Viewer demand and the frame mailbox use the same local live dir.
            viewer = live_dir / "viewers" / "test-viewer.json"
            viewer.write_text(json.dumps({"cdp_url": cdp_url, "target_id": target_id}))
            frame_path = live_dir / "frames" / f"{target_id}.json"
            deadline = time.monotonic() + 15
            frame = None
            while time.monotonic() < deadline and frame is None:
                try:
                    frame = json.loads(frame_path.read_text())
                except (OSError, ValueError):
                    time.sleep(0.05)
            assert frame is not None and frame["type"] == "frame"
            assert frame["document_id"] == tab["document_id"] and frame["data"]
            viewer.unlink()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and frame_path.exists():
                time.sleep(0.05)
            assert not frame_path.exists()

            # Old session-dir paths stay readable via one-time symlinks into
            # the live dir, so the hot writes never land on archive storage.
            for name in ("tabs.json", "viewers", "frames"):
                legacy = crawl_chrome_dir / name
                assert legacy.is_symlink(), name
                assert os.readlink(legacy) == str(live_dir / name), name
            legacy_state = json.loads((crawl_chrome_dir / "tabs.json").read_text())
            assert legacy_state["cdp_url"] == cdp_url
            assert any(item["target_id"] == target_id for item in legacy_state["tabs"])
            assert not [
                path.name
                for path in crawl_chrome_dir.iterdir()
                if path.name.startswith(".tabs.json")
            ]

        assert not runtime.exists()
        assert not chrome_runtime_dir(snapshot_chrome_dir, _env).exists()


def test_tab_hook_emits_single_success_result_and_stays_alive(chrome_test_url):
    """chrome_tab should emit one succeeded ArchiveResult and remain alive after startup."""
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir()
        chrome_dir = crawl_dir / "chrome"
        chrome_dir.mkdir()

        env = _isolated_test_env(
            tmpdir,
            CHROME_HEADLESS="true",
            CRAWL_DIR=str(crawl_dir),
        )

        chrome_launch_process, _cdp_url = launch_chromium_session(
            env,
            chrome_dir,
            "test-tab-single-result",
            timeout=45,
        )

        snapshot_dir = Path(tmpdir) / "snapshot1"
        snapshot_dir.mkdir()
        snapshot_chrome_dir = snapshot_dir / "chrome"
        snapshot_chrome_dir.mkdir()

        env["CRAWL_DIR"] = str(crawl_dir)
        env["SNAP_DIR"] = str(snapshot_dir)
        tab_process = None
        try:
            startup_deadline = time.monotonic() + 60
            tab_process = launch_snapshot_tab(
                snapshot_chrome_dir=snapshot_chrome_dir,
                tab_env=env,
                test_url=chrome_test_url,
                snapshot_id="snap-single-result",
                crawl_id="test-tab-single-result",
            )

            stdout_log = snapshot_chrome_dir / "chrome_tab.stdout.log"
            assert tab_process.poll() is None
            # Session markers precede the asynchronous target monitor and JSONL
            # result. Wait for the result itself within the same startup budget.
            archive_results = []
            while time.monotonic() < startup_deadline:
                archive_results = [
                    record
                    for record in parse_jsonl_records(
                        stdout_log.read_text(encoding="utf-8", errors="replace"),
                    )
                    if record.get("type") == "ArchiveResult"
                ]
                if archive_results or tab_process.poll() is not None:
                    break
                time.sleep(0.05)

            assert len(archive_results) == 1, (
                f"chrome_tab should emit exactly one ArchiveResult on successful startup, got {archive_results}\n"
                f"Stdout log:\n{stdout_log.read_text(encoding='utf-8', errors='replace')}"
            )
            assert archive_results[0]["status"] == "succeeded", archive_results[0]
            target_id = (snapshot_chrome_dir / "target_id.txt").read_text().strip()
            assert archive_results[0]["output_str"] == (
                f"target={target_id} port={port_from_cdp_url(_cdp_url)}"
            )
            assert tab_process.poll() is None
        finally:
            if tab_process is not None:
                tab_process.send_signal(signal.SIGTERM)
                tab_process.wait(timeout=10)
            _cleanup_launch_process(chrome_launch_process, chrome_dir)


def test_chrome_can_adopt_existing_cdp_url_without_local_pid(chrome_test_url):
    """CHROME_CDP_URL + CHROME_IS_LOCAL=false should reuse a browser without writing chrome.pid."""
    with tempfile.TemporaryDirectory() as tmpdir:
        provider_crawl_dir = Path(tmpdir) / "provider-crawl"
        provider_crawl_dir.mkdir()
        provider_chrome_dir = provider_crawl_dir / "chrome"
        provider_chrome_dir.mkdir()

        provider_env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(provider_crawl_dir),
            CHROME_HEADLESS="true",
        )
        provider_process = subprocess.Popen(
            [str(CHROME_LAUNCH_HOOK), "--crawl-id=provider-crawl"],
            cwd=str(provider_chrome_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=provider_env,
        )

        try:
            provider_state = wait_for_chrome_session_state(
                provider_chrome_dir,
                env=provider_env,
                timeout_seconds=45,
                require_browser_ready=True,
            )
            assert provider_process.poll() is None
            provider_cdp_url = str(provider_state["cdpUrl"])
            provider_pid = int(provider_state["pid"])
            os.kill(provider_pid, 0)

            crawl_dir = Path(tmpdir) / "adopted-crawl"
            crawl_dir.mkdir()
            chrome_dir = crawl_dir / "chrome"
            chrome_dir.mkdir()

            adopt_env = _isolated_test_env(
                tmpdir,
                CRAWL_DIR=str(crawl_dir),
                CHROME_HEADLESS="true",
                CHROME_CDP_URL=provider_cdp_url,
                CHROME_IS_LOCAL="false",
                CHROME_KEEPALIVE="true",
            )

            launch = _run_keepalive_launch(
                [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-adopted-crawl"],
                cwd=str(chrome_dir),
                capture_output=True,
                text=True,
                timeout=60,
                env=adopt_env,
            )
            assert launch.returncode == 0, (
                f"Chrome adoption should succeed:\nStdout: {launch.stdout}\nStderr: {launch.stderr}"
            )
            assert (chrome_dir / "cdp_url.txt").exists(), (
                "cdp_url.txt should be published"
            )
            assert not (chrome_runtime_dir(chrome_dir) / "chrome.pid").exists(), (
                "chrome.pid should not be written for CHROME_IS_LOCAL=false"
            )
            assert (chrome_dir / "cdp_url.txt").read_text().strip() == provider_cdp_url

            wait_result = subprocess.run(
                [
                    str(CHROME_CRAWL_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=test-adopted-snapshot",
                ],
                cwd=str(chrome_dir),
                capture_output=True,
                text=True,
                timeout=60,
                env=adopt_env,
            )
            assert wait_result.returncode == 0, (
                f"crawl wait should accept adopted session without pid:\nStdout: {wait_result.stdout}\nStderr: {wait_result.stderr}"
            )

            snapshot_dir = Path(tmpdir) / "snapshot-adopted"
            snapshot_dir.mkdir()
            snapshot_chrome_dir = snapshot_dir / "chrome"
            snapshot_chrome_dir.mkdir()

            tab_env = adopt_env | {
                "SNAP_DIR": str(snapshot_dir),
            }
            tab_process = launch_snapshot_tab(
                snapshot_chrome_dir=snapshot_chrome_dir,
                tab_env=tab_env,
                test_url=chrome_test_url,
                snapshot_id="snap-adopted-123",
                crawl_id="test-adopted-crawl",
                require_pid=False,
            )
            try:
                assert (snapshot_chrome_dir / "cdp_url.txt").exists()
                assert (snapshot_chrome_dir / "target_id.txt").exists()
                assert not (
                    chrome_runtime_dir(snapshot_chrome_dir) / "chrome.pid"
                ).exists(), (
                    "snapshot chrome.pid should not be written for CHROME_IS_LOCAL=false"
                )

                wait_env = tab_env
                wait_result = subprocess.run(
                    [
                        str(CHROME_WAIT_HOOK),
                        f"--url={chrome_test_url}",
                        "--snapshot-id=snap-adopted-123",
                    ],
                    cwd=str(snapshot_chrome_dir),
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env=wait_env,
                )
                assert wait_result.returncode == 0, (
                    f"snapshot wait should succeed for adopted session:\nStdout: {wait_result.stdout}\nStderr: {wait_result.stderr}"
                )
            finally:
                tab_process.send_signal(signal.SIGTERM)
                tab_process.wait(timeout=20)
        finally:
            provider_process.send_signal(signal.SIGTERM)
            provider_process.wait(timeout=20)


def test_crawl_isolation_external_cdp_keepalive_true_reinvocation_reuses_same_browser_without_closing_it(
    chrome_test_url,
):
    """crawl isolation + external CDP + keepalive=true should not close the same adopted browser on re-invocation in the same crawl dir."""
    with tempfile.TemporaryDirectory() as tmpdir:
        (
            _provider_dir,
            provider_chrome_dir,
            _provider_env,
            provider_cdp_url,
            provider_pid,
        ) = _launch_keepalive_local_provider_browser(
            tmpdir,
            crawl_dir_name="provider-crawl-reinvoke",
        )

        adopted_dir = Path(tmpdir) / "adopted-crawl-reinvoke"
        adopted_dir.mkdir()
        adopted_chrome_dir = adopted_dir / "chrome"
        adopted_chrome_dir.mkdir()

        adopt_env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(adopted_dir),
            CHROME_HEADLESS="true",
            CHROME_CDP_URL=provider_cdp_url,
            CHROME_IS_LOCAL="false",
            CHROME_KEEPALIVE="true",
        )
        try:
            first_launch = _run_keepalive_launch(
                [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-external-reinvoke"],
                cwd=str(adopted_chrome_dir),
                capture_output=True,
                text=True,
                timeout=60,
                env=adopt_env,
            )
            assert (
                json.loads((adopted_chrome_dir / "browser.json").read_text())[
                    "random_seed"
                ]
                is None
            )
            assert first_launch.returncode == 0, (
                f"first adopted launch should succeed:\nStdout: {first_launch.stdout}\nStderr: {first_launch.stderr}"
            )
            assert (
                adopted_chrome_dir / "cdp_url.txt"
            ).read_text().strip() == provider_cdp_url
            assert not (chrome_runtime_dir(adopted_chrome_dir) / "chrome.pid").exists()
            assert is_pid_alive(provider_pid), (
                "provider browser should still be alive after first adopted launch"
            )

            second_launch = _run_keepalive_launch(
                [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-external-reinvoke"],
                cwd=str(adopted_chrome_dir),
                capture_output=True,
                text=True,
                timeout=60,
                env=adopt_env,
            )
            assert second_launch.returncode == 0, (
                f"second adopted launch in same crawl dir should succeed without closing the provider browser:\n"
                f"Stdout: {second_launch.stdout}\nStderr: {second_launch.stderr}"
            )
            assert (
                adopted_chrome_dir / "cdp_url.txt"
            ).read_text().strip() == provider_cdp_url
            assert not (chrome_runtime_dir(adopted_chrome_dir) / "chrome.pid").exists()
            assert is_pid_alive(provider_pid), (
                "provider browser should remain alive after re-invoking adopted keepalive launch in the same crawl dir"
            )

            crawl_wait = subprocess.run(
                [
                    str(CHROME_CRAWL_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-external-reinvoke",
                ],
                cwd=str(adopted_chrome_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=adopt_env,
            )
            assert crawl_wait.returncode == 0, (
                f"crawl wait should still succeed after re-invocation:\nStdout: {crawl_wait.stdout}\nStderr: {crawl_wait.stderr}"
            )
        finally:
            if is_pid_alive(provider_pid):
                assert kill_chrome(provider_pid, str(provider_chrome_dir))
                assert not is_pid_alive(provider_pid), (
                    "manual cleanup should terminate adopted provider browser"
                )


def test_external_browser_keeps_extension_with_different_runtime_id(tmp_path):
    env = _isolated_test_env(tmp_path)
    cached = _install_test_extension(Path(get_extensions_dir(env=env)), env)
    _, provider_dir, _, ws, pid = _launch_keepalive_local_provider_browser(
        tmp_path,
        crawl_dir_name="provider",
    )
    try:
        [original] = json.loads((provider_dir / "browser.json").read_text())[
            "extensions"
        ]
        assert original["id"] != cached["webstore_id"]
        # The adopter has neither the provider's profile key nor its cached
        # package path. Both still refer to the same real Web Store package.
        other = tmp_path / "adopter"
        env = _isolated_test_env(other, CHROME_CDP_URL=ws, CHROME_KEEPALIVE="true")
        _install_test_extension(Path(get_extensions_dir(env=env)), env)
        directory = Path(env["CRAWL_DIR"]) / "chrome"
        directory.mkdir()
        launch = _run_keepalive_launch(
            [str(CHROME_LAUNCH_HOOK), "--crawl-id=adopter"],
            cwd=str(directory),
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        assert launch.returncode == 0, launch.stderr
        [adopted] = json.loads((directory / "browser.json").read_text())["extensions"]
        assert adopted["id"] == original["id"]
        assert adopted["unpacked_path"] == original["unpacked_path"]
        assert is_pid_alive(pid)
    finally:
        if is_pid_alive(pid):
            assert kill_chrome(pid, str(provider_dir))


@pytest.mark.parametrize("endpoint", ["http", "ws"])
def test_external_keepalive_extensions_survive_crawl_cleanup(tmp_path, endpoint):
    """The browser outlives each crawl's disposable copy of the persona."""
    _, provider_dir, _, ws, pid = _launch_keepalive_local_provider_browser(
        tmp_path,
        crawl_dir_name="provider",
    )
    try:
        url = ws if endpoint == "ws" else f"http://{urlsplit(ws).netloc}"
        env = _isolated_test_env(
            tmp_path,
            CHROME_CDP_URL=url,
            CHROME_KEEPALIVE="true",
            TMP_DIR=str(tmp_path / "tmp"),
        )
        _install_test_extension(Path(get_extensions_dir(env=env)), env)
        installed = []
        for name in ("first", "second"):
            crawl = tmp_path / name
            directory = crawl / "chrome"
            directory.mkdir(parents=True)
            with tempfile.TemporaryDirectory(dir=crawl) as personas:
                launch = _run_keepalive_launch(
                    [str(CHROME_LAUNCH_HOOK), f"--crawl-id={name}"],
                    cwd=str(directory),
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env=env | {"CRAWL_DIR": str(crawl), "PERSONAS_DIR": personas},
                )
                assert launch.returncode == 0, launch.stderr
                metadata = json.loads((directory / "browser.json").read_text())
                extension = next(
                    e
                    for e in metadata["extensions"]
                    if e["name"] == TEST_EXTENSION_NAME
                )
                installed.append((extension["id"], Path(extension["unpacked_path"])))
            # Chromium reads files lazily, including after worker suspension.
            # A surviving PID alone doesn't mean extensions can still run.
            assert is_pid_alive(pid)
            assert (installed[-1][1] / "manifest.json").is_file()
        assert installed[0] == installed[1]
    finally:
        if is_pid_alive(pid):
            assert kill_chrome(pid, str(provider_dir))


def test_snapshot_isolation_launches_and_cleans_up_local_browser(chrome_test_url):
    """CHROME_ISOLATION=snapshot should launch from the snapshot launch hook and close on teardown."""
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir()
        snapshot_dir = Path(tmpdir) / "snapshot"
        snapshot_dir.mkdir()
        snapshot_chrome_dir = snapshot_dir / "chrome"
        snapshot_chrome_dir.mkdir()

        tab_env = _isolated_test_env(tmpdir) | {
            "CRAWL_DIR": str(crawl_dir),
            "SNAP_DIR": str(snapshot_dir),
            "CHROME_HEADLESS": "true",
            "CHROME_ISOLATION": "snapshot",
        }
        extensions_dir = Path(get_extensions_dir(env=tab_env))
        cached_ext = _install_test_extension(extensions_dir, tab_env)

        launch_process = subprocess.Popen(
            [
                str(CHROME_SNAPSHOT_LAUNCH_HOOK),
                f"--url={chrome_test_url}",
                "--snapshot-id=snap-isolated-123",
                "--crawl-id=test-snapshot-isolation",
            ],
            cwd=str(snapshot_chrome_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=tab_env,
        )

        wait_for_chrome_session_state(
            snapshot_chrome_dir,
            env=tab_env,
            timeout_seconds=60,
            require_browser_ready=True,
        )
        assert launch_process.poll() is None

        browser_file = snapshot_chrome_dir / "browser.json"
        assert browser_file.exists(), (
            "snapshot launch should publish browser metadata before tab setup"
        )
        browser_metadata = json.loads(browser_file.read_text())
        extension_entry = next(
            (
                entry
                for entry in browser_metadata.get("extensions", [])
                if entry.get("name") == TEST_EXTENSION_NAME
            ),
            None,
        )
        assert extension_entry is not None, browser_metadata
        assert extension_entry.get("id"), extension_entry
        assert extension_entry.get("id") != cached_ext["id"], extension_entry
        assert extension_entry.get("manifest_version") == 3, extension_entry
        assert "load_path" not in extension_entry, extension_entry
        assert "load_error" not in extension_entry, extension_entry
        assert "target" not in extension_entry, extension_entry
        assert "target_type" not in extension_entry, extension_entry
        assert "target_url" not in extension_entry, extension_entry
        assert "target_error" not in extension_entry, extension_entry
        assert extension_entry["source_unpacked_path"] == cached_ext["unpacked_path"]
        assert extension_entry["unpacked_path"] != cached_ext["unpacked_path"]
        assert Path(extension_entry["unpacked_path"]).is_dir(), extension_entry
        assert (Path(extension_entry["unpacked_path"]) / "manifest.json").is_file()

        tab_process = launch_snapshot_tab(
            snapshot_chrome_dir=snapshot_chrome_dir,
            tab_env=tab_env,
            test_url=chrome_test_url,
            snapshot_id="snap-isolated-123",
            crawl_id="test-snapshot-isolation",
            require_pid=True,
        )

        wait_result = subprocess.run(
            [
                str(CHROME_WAIT_HOOK),
                f"--url={chrome_test_url}",
                "--snapshot-id=snap-isolated-123",
            ],
            cwd=str(snapshot_chrome_dir),
            capture_output=True,
            text=True,
            timeout=60,
            env=tab_env,
        )
        assert wait_result.returncode == 0, (
            f"snapshot wait should succeed in snapshot isolation mode:\nStdout: {wait_result.stdout}\nStderr: {wait_result.stderr}"
        )

        navigate_result = subprocess.run(
            [
                str(CHROME_NAVIGATE_HOOK),
                f"--url={chrome_test_url}",
                "--snapshot-id=snap-isolated-123",
            ],
            cwd=str(snapshot_chrome_dir),
            capture_output=True,
            text=True,
            timeout=120,
            env=tab_env,
        )
        assert navigate_result.returncode == 0, (
            f"navigation should succeed in snapshot isolation mode:\nStdout: {navigate_result.stdout}\nStderr: {navigate_result.stderr}"
        )

        chrome_pid = int(
            (chrome_runtime_dir(snapshot_chrome_dir) / "chrome.pid")
            .read_text()
            .strip(),
        )
        os.kill(chrome_pid, 0)
        assert (snapshot_chrome_dir / "navigation.json").exists()

        try:
            tab_process.send_signal(signal.SIGTERM)
            tab_process.wait(timeout=20)
            assert browser_file.exists(), (
                "tab cleanup must leave browser metadata for snapshot launch cleanup"
            )
        finally:
            launch_process.send_signal(signal.SIGTERM)
            launch_process.wait(timeout=20)

        with pytest.raises(OSError):
            os.kill(chrome_pid, 0)
        _assert_snapshot_chrome_state_cleared(snapshot_chrome_dir)


def test_concurrent_snapshot_isolation_loads_shared_extension_cache(chrome_test_url):
    """Concurrent browsers must fork the shared extension cache before loading it."""
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir()
        base_env = _isolated_test_env(tmpdir) | {
            "CRAWL_DIR": str(crawl_dir),
            "CHROME_HEADLESS": "true",
            "CHROME_ISOLATION": "snapshot",
        }
        extensions_dir = Path(get_extensions_dir(env=base_env))
        cached_ext = _install_test_extension(extensions_dir, base_env)
        for plugin_name in CHROME_EXTENSION_PLUGIN_NAMES:
            loaded = install_required_binary_from_config(
                CHROME_UTILS.parent.parent / plugin_name,
                plugin_name,
                env=base_env,
            )
            assert loaded.loaded_abspath is not None

        sessions: list[_ConcurrentChromeSession] = []
        runtime_paths = []
        first_rules_dir = None
        first_rules_before = None

        def rules_fingerprint(directory):
            # Reindexing can produce identical bytes. Inodes and mtimes expose
            # replacement by a competing browser without relying on the narrow
            # timing window that makes Chrome reject a recreated _metadata dir.
            return {
                str(file.relative_to(directory)): (
                    file.stat().st_ino,
                    file.stat().st_mtime_ns,
                    hashlib.sha256(file.read_bytes()).hexdigest(),
                )
                for file in directory.rglob("*")
                if file.is_file()
            }

        try:
            for index in range(3):
                snapshot_dir = Path(tmpdir) / f"snapshot-{index}"
                chrome_dir = snapshot_dir / "chrome"
                chrome_dir.mkdir(parents=True)
                snapshot_id = f"snap-concurrent-isolated-{index}"
                env = base_env | {
                    "SNAP_DIR": str(snapshot_dir),
                    "PERSONAS_DIR": str(snapshot_dir / ".persona"),
                }
                stdout_handle = (chrome_dir / "snapshot_launch.stdout.log").open(
                    "w+",
                    encoding="utf-8",
                )
                stderr_handle = (chrome_dir / "snapshot_launch.stderr.log").open(
                    "w+",
                    encoding="utf-8",
                )
                launch_process = LoggedPopen(
                    [
                        str(CHROME_SNAPSHOT_LAUNCH_HOOK),
                        f"--url={chrome_test_url}",
                        f"--snapshot-id={snapshot_id}",
                        "--crawl-id=test-concurrent-snapshot-isolation",
                    ],
                    cwd=str(chrome_dir),
                    stdout=stdout_handle,
                    stderr=stderr_handle,
                    text=True,
                    env=env,
                )
                launch_process._stdout_handle = stdout_handle
                launch_process._stderr_handle = stderr_handle
                tab_stdout_handle = (chrome_dir / "chrome_tab.stdout.log").open(
                    "w+",
                    encoding="utf-8",
                )
                tab_stderr_handle = (chrome_dir / "chrome_tab.stderr.log").open(
                    "w+",
                    encoding="utf-8",
                )
                tab_process = LoggedPopen(
                    [
                        str(CHROME_TAB_HOOK),
                        f"--url={chrome_test_url}",
                        f"--snapshot-id={snapshot_id}",
                        "--crawl-id=test-concurrent-snapshot-isolation",
                    ],
                    cwd=str(chrome_dir),
                    stdout=tab_stdout_handle,
                    stderr=tab_stderr_handle,
                    text=True,
                    env=env,
                )
                tab_process._stdout_handle = tab_stdout_handle
                tab_process._stderr_handle = tab_stderr_handle
                sessions.append(
                    _ConcurrentChromeSession(
                        snapshot_id=snapshot_id,
                        chrome_dir=chrome_dir,
                        env=env,
                        launch_process=launch_process,
                        tab_process=tab_process,
                    ),
                )
                if index == 0:
                    wait_for_chrome_session_state(
                        chrome_dir,
                        env=env,
                        timeout_seconds=60,
                        require_browser_ready=True,
                        require_target_id=True,
                        require_connectable=True,
                    )
                    metadata = json.loads((chrome_dir / "browser.json").read_text())
                    first_extension = next(
                        entry
                        for entry in metadata["extensions"]
                        if entry["name"] == TEST_EXTENSION_NAME
                    )
                    first_rules_dir = (
                        Path(first_extension["unpacked_path"])
                        / "_metadata"
                        / "generated_indexed_rulesets"
                    )
                    first_rules_before = rules_fingerprint(first_rules_dir)
                    assert first_rules_before, (
                        "Chrome must generate real uBlock rules indexes"
                    )

            for session in sessions:
                wait_for_chrome_session_state(
                    session.chrome_dir,
                    env=session.env,
                    timeout_seconds=60,
                    require_browser_ready=True,
                    require_target_id=True,
                    require_connectable=True,
                )
            assert rules_fingerprint(first_rules_dir) == first_rules_before, (
                "Launching another browser overwrote the first live browser's "
                "generated extension metadata"
            )
            for session in sessions:
                assert session.launch_process.poll() is None
                assert session.tab_process is not None
                assert session.tab_process.poll() is None
                browser_metadata = json.loads(
                    (session.chrome_dir / "browser.json").read_text(),
                )
                assert browser_metadata["random_seed"] is None
                assert not (crawl_dir / "chrome" / "crawl_seed.txt").exists()
                assert (
                    json.loads((session.chrome_dir / "random_seed.json").read_text())[
                        "random_seed"
                    ]
                    == browser_metadata["random_seed"]
                )
                extension_entry = next(
                    (
                        entry
                        for entry in browser_metadata.get("extensions", [])
                        if entry.get("name") == TEST_EXTENSION_NAME
                    ),
                    None,
                )
                assert extension_entry is not None, browser_metadata
                runtime_path = Path(extension_entry["unpacked_path"])
                runtime_paths.append(runtime_path)
                cached_path = Path(cached_ext["unpacked_path"])
                assert runtime_path != cached_path
                assert runtime_path.is_relative_to(Path(session.env["PERSONAS_DIR"]))
                source_manifest = json.loads(
                    (cached_path / "manifest.json").read_text(),
                )
                runtime_manifest = json.loads(
                    (runtime_path / "manifest.json").read_text(),
                )
                if "key" not in source_manifest:
                    assert runtime_manifest.pop("key")
                assert runtime_manifest == source_manifest
                assert not (runtime_path / "manifest.json").samefile(
                    cached_path / "manifest.json",
                )
                assert not (cached_path / "_metadata").exists()
                assert extension_entry.get("id")
                endpoint = (session.chrome_dir / "cdp_url.txt").read_text().strip()
                # An idle MV3 worker can disappear from the target list while
                # Chrome still has the extension enabled at its isolated path.
                with connect(endpoint, open_timeout=10, proxy=None) as cdp:
                    cdp.send(
                        json.dumps({"id": 1, "method": "Extensions.getExtensions"}),
                    )
                    response = json.loads(cdp.recv(timeout=10))
                assert "result" in response, response
                installed = {
                    item["id"]: item for item in response["result"]["extensions"]
                }
                assert extension_entry["id"] in installed, installed
                extension = installed[extension_entry["id"]]
                assert extension["enabled"] is True, extension
                assert Path(extension["path"]).resolve() == runtime_path.resolve()
                assert "load_error" not in extension_entry, extension_entry
                session.chrome_pid = int(
                    (chrome_runtime_dir(session.chrome_dir) / "chrome.pid")
                    .read_text()
                    .strip(),
                )

            archivewebpage_processes = []
            for session in sessions:
                wait_result = subprocess.run(
                    [
                        str(CHROME_WAIT_HOOK),
                        f"--url={chrome_test_url}",
                        f"--snapshot-id={session.snapshot_id}",
                    ],
                    cwd=str(session.chrome_dir),
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env=session.env,
                )
                assert wait_result.returncode == 0, (
                    f"snapshot wait failed for {session.snapshot_id}:\n"
                    f"Stdout: {wait_result.stdout}\nStderr: {wait_result.stderr}"
                )
                archivewebpage_dir = session.chrome_dir.parent / "archivewebpage"
                archivewebpage_dir.mkdir()
                archivewebpage_processes.append(
                    (
                        session,
                        archivewebpage_dir,
                        subprocess.Popen(
                            [
                                str(ARCHIVEWEBPAGE_START_HOOK),
                                f"--url={chrome_test_url}",
                                f"--snapshot-id={session.snapshot_id}",
                                "--crawl-id=test-concurrent-snapshot-isolation",
                            ],
                            cwd=str(archivewebpage_dir),
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            env=session.env,
                        ),
                    ),
                )

            for session, archivewebpage_dir, process in archivewebpage_processes:
                stdout, stderr = process.communicate(timeout=60)
                assert process.returncode == 0, (
                    f"ArchiveWeb.page start failed for {session.snapshot_id}:\n"
                    f"Stdout: {stdout}\nStderr: {stderr}"
                )
                assert (archivewebpage_dir / "recording.json").is_file()
        finally:
            for session in sessions:
                tab_process = session.tab_process
                if tab_process is None:
                    continue
                try:
                    if tab_process.poll() is None:
                        tab_process.send_signal(signal.SIGTERM)
                        tab_process.wait(timeout=20)
                finally:
                    for attr in ("_stdout_handle", "_stderr_handle"):
                        handle = getattr(tab_process, attr, None)
                        if handle:
                            handle.close()
            for session in sessions:
                launch_process = session.launch_process
                try:
                    if launch_process.poll() is None:
                        launch_process.send_signal(signal.SIGTERM)
                        launch_process.wait(timeout=20)
                finally:
                    for attr in ("_stdout_handle", "_stderr_handle"):
                        handle = getattr(launch_process, attr, None)
                        if handle:
                            handle.close()

        for session in sessions:
            chrome_pid = session.chrome_pid
            assert chrome_pid is not None
            assert not is_pid_alive(chrome_pid)
            _assert_snapshot_chrome_state_cleared(session.chrome_dir)
        assert all(not runtime_path.exists() for runtime_path in runtime_paths)


def test_crawl_isolation_local_keepalive_true_keeps_browser_running_after_hook_exit(
    chrome_test_url,
):
    """crawl isolation + local browser + keepalive=true should leave Chrome running after the launch hook exits."""
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir()
        chrome_dir = crawl_dir / "chrome"
        chrome_dir.mkdir()

        env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            CHROME_HEADLESS="true",
            CHROME_KEEPALIVE="true",
        )

        _install_test_extension(Path(get_extensions_dir(env=env)), env)

        launch = _run_keepalive_launch(
            [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-crawl-keepalive-true"],
            cwd=str(chrome_dir),
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        assert launch.returncode == 0, (
            f"crawl launch should succeed with keepalive=true:\nStdout: {launch.stdout}\nStderr: {launch.stderr}"
        )
        chrome_pid = int(
            (chrome_runtime_dir(chrome_dir) / "chrome.pid").read_text().strip(),
        )
        assert is_pid_alive(chrome_pid), (
            "Chrome should still be running after launch hook exits"
        )

        browser_metadata = json.loads((chrome_dir / "browser.json").read_text())
        extension = next(
            entry
            for entry in browser_metadata["extensions"]
            if entry["name"] == TEST_EXTENSION_NAME
        )
        runtime_extension_dir = Path(extension["unpacked_path"])
        assert (runtime_extension_dir / "manifest.json").is_file()

        crawl_wait = subprocess.run(
            [
                str(CHROME_CRAWL_WAIT_HOOK),
                f"--url={chrome_test_url}",
                "--snapshot-id=snap-crawl-keepalive-true",
            ],
            cwd=str(chrome_dir),
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        assert crawl_wait.returncode == 0, (
            f"crawl wait should still succeed after keepalive launch exits:\nStdout: {crawl_wait.stdout}\nStderr: {crawl_wait.stderr}"
        )

        snapshot_dir = Path(tmpdir) / "snapshot"
        snapshot_dir.mkdir()
        snapshot_chrome_dir = snapshot_dir / "chrome"
        snapshot_chrome_dir.mkdir()
        tab_env = env | {"SNAP_DIR": str(snapshot_dir)}
        tab_process = launch_snapshot_tab(
            snapshot_chrome_dir=snapshot_chrome_dir,
            tab_env=tab_env,
            test_url=chrome_test_url,
            snapshot_id="snap-crawl-keepalive-true",
            crawl_id="test-crawl-keepalive-true",
        )
        try:
            snapshot_wait = subprocess.run(
                [
                    str(CHROME_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-crawl-keepalive-true",
                ],
                cwd=str(snapshot_chrome_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=tab_env,
            )
            assert snapshot_wait.returncode == 0, (
                f"snapshot wait should succeed after keepalive crawl launch exits:\nStdout: {snapshot_wait.stdout}\nStderr: {snapshot_wait.stderr}"
            )
        finally:
            tab_process.send_signal(signal.SIGTERM)
            tab_process.wait(timeout=20)

        assert is_pid_alive(chrome_pid), (
            "Chrome should remain alive after snapshot tab cleanup when crawl keepalive=true"
        )
        assert (runtime_extension_dir / "manifest.json").is_file()
        assert kill_chrome(chrome_pid, str(chrome_dir))
        assert not is_pid_alive(chrome_pid), (
            "manual cleanup should terminate keepalive browser"
        )


def test_snapshot_isolation_local_keepalive_true_keeps_browser_running_after_hook_exit(
    chrome_test_url,
):
    """snapshot isolation + local browser + keepalive=true should leave Chrome running after the launch hook exits."""
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir()
        snapshot_dir = Path(tmpdir) / "snapshot"
        snapshot_dir.mkdir()
        snapshot_chrome_dir = snapshot_dir / "chrome"
        snapshot_chrome_dir.mkdir()

        env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            SNAP_DIR=str(snapshot_dir),
            CHROME_HEADLESS="true",
            CHROME_ISOLATION="snapshot",
            CHROME_KEEPALIVE="true",
        )

        launch = _run_keepalive_launch(
            [
                str(CHROME_SNAPSHOT_LAUNCH_HOOK),
                f"--url={chrome_test_url}",
                "--snapshot-id=snap-local-keepalive-true",
                "--crawl-id=test-snapshot-keepalive-true",
            ],
            cwd=str(snapshot_chrome_dir),
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        assert launch.returncode == 0, (
            f"snapshot launch should succeed with keepalive=true:\nStdout: {launch.stdout}\nStderr: {launch.stderr}"
        )
        chrome_pid = int(
            (chrome_runtime_dir(snapshot_chrome_dir) / "chrome.pid")
            .read_text()
            .strip(),
        )
        assert is_pid_alive(chrome_pid), (
            "Chrome should still be running after snapshot launch exits"
        )

        tab_process = launch_snapshot_tab(
            snapshot_chrome_dir=snapshot_chrome_dir,
            tab_env=env,
            test_url=chrome_test_url,
            snapshot_id="snap-local-keepalive-true",
            crawl_id="test-snapshot-keepalive-true",
        )
        try:
            snapshot_wait = subprocess.run(
                [
                    str(CHROME_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-local-keepalive-true",
                ],
                cwd=str(snapshot_chrome_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            assert snapshot_wait.returncode == 0, (
                f"snapshot wait should succeed for keepalive=true snapshot browser:\nStdout: {snapshot_wait.stdout}\nStderr: {snapshot_wait.stderr}"
            )
        finally:
            tab_process.send_signal(signal.SIGTERM)
            tab_process.wait(timeout=20)

        assert is_pid_alive(chrome_pid), (
            "Chrome should remain alive after snapshot tab cleanup when snapshot keepalive=true"
        )
        assert kill_chrome(chrome_pid, str(snapshot_chrome_dir))
        assert not is_pid_alive(chrome_pid), (
            "manual cleanup should terminate keepalive browser"
        )


def test_external_cdp_persona_hydration_uses_own_browser_connection(tmp_path):
    """Persona startup must not attach to another CDP client's browser target."""
    _, provider_chrome_dir, _, cdp_url, pid = _launch_keepalive_local_provider_browser(
        tmp_path,
        crawl_dir_name="provider",
    )
    try:
        adopted_dir = tmp_path / "adopted"
        chrome_dir = adopted_dir / "chrome"
        chrome_dir.mkdir(parents=True)
        env = _isolated_test_env(
            tmp_path,
            CRAWL_DIR=str(adopted_dir),
            CHROME_CDP_URL=cdp_url,
            CHROME_KEEPALIVE="true",
            NODE_DEBUG="puppeteer:protocol:*",
        )
        result = _run_keepalive_launch(
            [str(CHROME_LAUNCH_HOOK), "--crawl-id=adopted"],
            cwd=str(chrome_dir),
            env=env,
            timeout=60,
            capture_output=True,
            text=True,
        )
        messages = [
            json.loads(line[line.index("{") :])
            for line in result.stderr.splitlines()
            if "PUPPETEER:PROTOCOL:" in line and "{" in line
        ]
        browser_targets = {
            message["params"]["targetInfo"]["targetId"]
            for message in messages
            if message.get("method") == "Target.targetCreated"
            and message["params"]["targetInfo"]["type"] == "browser"
        }
        assert browser_targets, result.stderr
        # No-argument getTargetInfo identifies the target owned by the calling
        # connection. Discovered targets may instead belong to other clients.
        own_targets = {
            message["result"]["targetInfo"]["targetId"]
            for message in messages
            if message.get("result", {}).get("targetInfo", {}).get("type") == "browser"
        }
        attached_targets = {
            message["params"]["targetId"]
            for message in messages
            if message.get("method") == "Target.attachToTarget"
            and message["params"]["targetId"] in browser_targets
        }
        assert own_targets, result.stderr
        assert attached_targets and attached_targets <= own_targets, result.stderr
        assert is_pid_alive(pid)
    finally:
        kill_chrome(pid, str(provider_chrome_dir))


def test_crawl_isolation_external_cdp_keepalive_false_closes_adopted_browser_on_cleanup(
    chrome_test_url,
):
    """crawl isolation + external CDP + keepalive=false should close the adopted browser on hook cleanup."""
    with tempfile.TemporaryDirectory() as tmpdir:
        (
            _provider_dir,
            provider_chrome_dir,
            _provider_env,
            provider_cdp_url,
            provider_pid,
        ) = _launch_keepalive_local_provider_browser(
            tmpdir,
            crawl_dir_name="provider-crawl-keepalive",
        )

        adopted_dir = Path(tmpdir) / "adopted-crawl"
        adopted_dir.mkdir()
        adopted_chrome_dir = adopted_dir / "chrome"
        adopted_chrome_dir.mkdir()

        adopt_env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(adopted_dir),
            CHROME_HEADLESS="true",
            CHROME_CDP_URL=provider_cdp_url,
            CHROME_IS_LOCAL="false",
            CHROME_KEEPALIVE="false",
        )
        _install_test_extension(Path(get_extensions_dir(env=adopt_env)), adopt_env)

        adopt_process = subprocess.Popen(
            [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-external-crawl-close"],
            cwd=str(adopted_chrome_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=adopt_env,
        )
        try:
            try:
                wait_for_chrome_session_state(
                    adopted_chrome_dir,
                    env=adopt_env,
                    require_browser_ready=True,
                )
            except AssertionError as error:
                adopt_process.send_signal(signal.SIGTERM)
                stdout, stderr = adopt_process.communicate(timeout=20)
                raise AssertionError(
                    f"{error}\nAdopt hook stdout:\n{stdout}\nAdopt hook stderr:\n{stderr}",
                ) from error
            assert adopt_process.poll() is None, "adopted crawl launch exited early"

            assert (
                adopted_chrome_dir / "cdp_url.txt"
            ).read_text().strip() == provider_cdp_url
            assert not (chrome_runtime_dir(adopted_chrome_dir) / "chrome.pid").exists()
            assert is_pid_alive(provider_pid), (
                "provider browser should be alive before adopted cleanup"
            )

            crawl_wait = subprocess.run(
                [
                    str(CHROME_CRAWL_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-external-crawl-close",
                ],
                cwd=str(adopted_chrome_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=adopt_env,
            )
            assert crawl_wait.returncode == 0, (
                f"crawl wait should succeed for adopted external browser:\nStdout: {crawl_wait.stdout}\nStderr: {crawl_wait.stderr}"
            )

            metadata = json.loads((adopted_chrome_dir / "browser.json").read_text())
            extension = next(
                e for e in metadata["extensions"] if e["name"] == TEST_EXTENSION_NAME
            )
            runtime = Path(extension["unpacked_path"])
            assert (runtime / "manifest.json").is_file()
            adopt_process.send_signal(signal.SIGTERM)
            adopt_process.wait(timeout=20)
            assert adopt_process.returncode == 0
            assert not runtime.exists()
            assert Path(extension["source_unpacked_path"]).is_dir()
            assert not is_pid_alive(provider_pid), (
                "adopted external browser should be closed when crawl keepalive=false hook shuts down"
            )
            assert not (adopted_chrome_dir / "cdp_url.txt").exists(), (
                "cdp_url.txt should be removed from crawl-owned chrome dir on teardown"
            )
            assert not (adopted_chrome_dir / "browser.json").exists(), (
                "browser.json should be removed from crawl-owned chrome dir on teardown"
            )
        finally:
            adopt_process.send_signal(signal.SIGTERM)
            adopt_process.wait(timeout=20)
            if is_pid_alive(provider_pid):
                kill_chrome(provider_pid, str(provider_chrome_dir))


def test_snapshot_isolation_external_cdp_keepalive_true_ignores_is_local_true_and_keeps_browser_running(
    chrome_test_url,
):
    """snapshot isolation + external CDP + keepalive=true should keep the adopted browser alive and treat CHROME_CDP_URL as external even if CHROME_IS_LOCAL=true."""
    with tempfile.TemporaryDirectory() as tmpdir:
        (
            _provider_dir,
            provider_chrome_dir,
            _provider_env,
            provider_cdp_url,
            provider_pid,
        ) = _launch_keepalive_local_provider_browser(
            tmpdir,
            crawl_dir_name="provider-snapshot-keepalive",
        )

        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir(exist_ok=True)
        snapshot_dir = Path(tmpdir) / "snapshot"
        snapshot_dir.mkdir(exist_ok=True)
        snapshot_chrome_dir = snapshot_dir / "chrome"
        snapshot_chrome_dir.mkdir()

        env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            SNAP_DIR=str(snapshot_dir),
            CHROME_HEADLESS="true",
            CHROME_ISOLATION="snapshot",
            CHROME_CDP_URL=provider_cdp_url,
            CHROME_IS_LOCAL="true",
            CHROME_KEEPALIVE="true",
        )

        launch = _run_keepalive_launch(
            [
                str(CHROME_SNAPSHOT_LAUNCH_HOOK),
                f"--url={chrome_test_url}",
                "--snapshot-id=snap-external-keepalive-true",
                "--crawl-id=test-external-snapshot-keepalive-true",
            ],
            cwd=str(snapshot_chrome_dir),
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        assert launch.returncode == 0, (
            f"snapshot launch should succeed for external keepalive browser:\nStdout: {launch.stdout}\nStderr: {launch.stderr}"
        )
        assert (
            snapshot_chrome_dir / "cdp_url.txt"
        ).read_text().strip() == provider_cdp_url
        assert not (chrome_runtime_dir(snapshot_chrome_dir) / "chrome.pid").exists(), (
            "CHROME_CDP_URL should force external behavior even when CHROME_IS_LOCAL=true"
        )
        assert is_pid_alive(provider_pid), (
            "provider browser should still be alive after keepalive launch exits"
        )

        tab_process = _launch_snapshot_tab_allowing_optional_pid(
            snapshot_chrome_dir=snapshot_chrome_dir,
            tab_env=env,
            test_url=chrome_test_url,
            snapshot_id="snap-external-keepalive-true",
            crawl_id="test-external-snapshot-keepalive-true",
            require_pid=False,
        )
        try:
            snapshot_wait = subprocess.run(
                [
                    str(CHROME_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-external-keepalive-true",
                ],
                cwd=str(snapshot_chrome_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            assert snapshot_wait.returncode == 0, (
                f"snapshot wait should succeed for external keepalive snapshot browser:\nStdout: {snapshot_wait.stdout}\nStderr: {snapshot_wait.stderr}"
            )
        finally:
            tab_process.send_signal(signal.SIGTERM)
            tab_process.wait(timeout=20)

        assert is_pid_alive(provider_pid), (
            "external provider browser should remain alive after snapshot tab cleanup when keepalive=true"
        )
        assert kill_chrome(provider_pid, str(provider_chrome_dir))
        assert not is_pid_alive(provider_pid), (
            "manual cleanup should terminate adopted provider browser"
        )


@pytest.mark.parametrize("columns", ["80", "240"])
def test_snapshot_isolation_external_cdp_keepalive_false_closes_adopted_browser_on_cleanup(
    chrome_test_url,
    columns,
):
    """snapshot isolation + external CDP + keepalive=false should close the adopted browser on hook cleanup."""
    with tempfile.TemporaryDirectory() as tmpdir:
        (
            _provider_dir,
            provider_chrome_dir,
            _provider_env,
            provider_cdp_url,
            provider_pid,
        ) = _launch_keepalive_local_provider_browser(
            tmpdir,
            crawl_dir_name="provider-snapshot-close",
        )

        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir(exist_ok=True)
        snapshot_dir = Path(tmpdir) / "snapshot"
        snapshot_dir.mkdir(exist_ok=True)
        snapshot_chrome_dir = snapshot_dir / "chrome"
        snapshot_chrome_dir.mkdir()

        env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            SNAP_DIR=str(snapshot_dir),
            CHROME_HEADLESS="true",
            CHROME_ISOLATION="snapshot",
            CHROME_CDP_URL=provider_cdp_url,
            CHROME_IS_LOCAL="false",
            CHROME_KEEPALIVE="false",
            COLUMNS=columns,
        )

        launch_process = subprocess.Popen(
            [
                str(CHROME_SNAPSHOT_LAUNCH_HOOK),
                f"--url={chrome_test_url}",
                "--snapshot-id=snap-external-keepalive-false",
                "--crawl-id=test-external-snapshot-keepalive-false",
            ],
            cwd=str(snapshot_chrome_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        tab_process = None
        try:
            wait_for_chrome_session_state(
                snapshot_chrome_dir,
                env=env,
                require_browser_ready=True,
            )
            assert launch_process.poll() is None, "snapshot launch exited early"

            assert (
                snapshot_chrome_dir / "cdp_url.txt"
            ).read_text().strip() == provider_cdp_url
            assert not (chrome_runtime_dir(snapshot_chrome_dir) / "chrome.pid").exists()
            assert is_pid_alive(provider_pid), (
                "provider browser should be alive before snapshot cleanup"
            )

            tab_process = _launch_snapshot_tab_allowing_optional_pid(
                snapshot_chrome_dir=snapshot_chrome_dir,
                tab_env=env,
                test_url=chrome_test_url,
                snapshot_id="snap-external-keepalive-false",
                crawl_id="test-external-snapshot-keepalive-false",
                require_pid=False,
            )
            snapshot_wait = subprocess.run(
                [
                    str(CHROME_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-external-keepalive-false",
                ],
                cwd=str(snapshot_chrome_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            assert snapshot_wait.returncode == 0, (
                f"snapshot wait should succeed for external browser before cleanup:\nStdout: {snapshot_wait.stdout}\nStderr: {snapshot_wait.stderr}"
            )

            tab_process.send_signal(signal.SIGTERM)
            tab_process.wait(timeout=20)
            tab_process = None
            _assert_snapshot_page_state_cleared(snapshot_chrome_dir)
            assert (
                snapshot_chrome_dir / "cdp_url.txt"
            ).read_text().strip() == provider_cdp_url
            browser_metadata = json.loads(
                (snapshot_chrome_dir / "browser.json").read_text(),
            )
            assert browser_metadata.get("ready") is True, (
                "tab teardown must leave browser metadata for the owning snapshot launch hook"
            )
            assert isinstance(browser_metadata.get("extensions"), list), (
                browser_metadata
            )
            assert not (chrome_runtime_dir(snapshot_chrome_dir) / "chrome.pid").exists()

            launch_process.send_signal(signal.SIGTERM)
            launch_process.wait(timeout=20)
            assert not is_pid_alive(provider_pid), (
                "adopted external browser should be closed when snapshot keepalive=false hook shuts down"
            )
            _assert_snapshot_chrome_state_cleared(snapshot_chrome_dir)
        finally:
            if tab_process is not None:
                tab_process.send_signal(signal.SIGTERM)
                tab_process.wait(timeout=20)
            launch_process.send_signal(signal.SIGTERM)
            launch_process.wait(timeout=20)
            if is_pid_alive(provider_pid):
                kill_chrome(provider_pid, str(provider_chrome_dir))


def test_chrome_is_local_false_requires_cdp_url_for_launch():
    """CHROME_IS_LOCAL=false without CHROME_CDP_URL should fail fast during launch."""
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir()
        chrome_dir = crawl_dir / "chrome"
        chrome_dir.mkdir()

        env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            CHROME_HEADLESS="true",
            CHROME_IS_LOCAL="false",
        )
        launch = subprocess.run(
            [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-local-false-without-cdp-url"],
            cwd=str(chrome_dir),
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )

        assert launch.returncode != 0
        assert "CHROME_IS_LOCAL=false requires CHROME_CDP_URL" in launch.stderr


def test_cdp_url_is_published_before_extensions_metadata():
    """cdp_url.txt should appear as soon as Chrome is connectable, before extension readiness."""
    with tempfile.TemporaryDirectory() as tmpdir:
        shared_dir = Path(tmpdir) / "shared"
        shared_dir.mkdir()
        chrome_dir = shared_dir / "chrome"
        chrome_dir.mkdir()

        install_env = _isolated_test_env(tmpdir)
        extensions_dir = Path(get_extensions_dir(env=install_env))
        _install_test_extension(extensions_dir, install_env)

        env = install_env | {
            "CRAWL_DIR": str(shared_dir),
            "SNAP_DIR": str(shared_dir),
            "CHROME_HEADLESS": "true",
        }
        browser_file = chrome_dir / "browser.json"
        cdp_file = chrome_dir / "cdp_url.txt"
        chrome_launch_process = subprocess.Popen(
            [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-cdp-before-exts"],
            cwd=str(chrome_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

        try:
            wait_for_chrome_session_state(
                chrome_dir,
                env=env,
                require_browser_ready=True,
            )
            assert chrome_launch_process.poll() is None, "Chrome launch exited early"
            assert cdp_file.stat().st_mtime_ns <= browser_file.stat().st_mtime_ns, (
                "chrome launch should publish cdp_url.txt before browser.json"
            )
            metadata = wait_for_extensions_metadata(chrome_dir, timeout_seconds=10)
            assert any(entry["name"] == TEST_EXTENSION_NAME for entry in metadata), (
                metadata
            )
        finally:
            _cleanup_launch_process(chrome_launch_process, chrome_dir)


def test_crawl_wait_accepts_http_cdp_url_for_external_browser(chrome_test_url):
    """crawl wait should accept an adopted HTTP CDP endpoint when CHROME_IS_LOCAL=false."""
    with tempfile.TemporaryDirectory() as tmpdir:
        provider_dir = Path(tmpdir) / "provider"
        provider_dir.mkdir()
        provider_chrome_dir = provider_dir / "chrome"
        provider_chrome_dir.mkdir()

        provider_env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(provider_dir),
            CHROME_HEADLESS="true",
        )
        provider_process = subprocess.Popen(
            [str(CHROME_LAUNCH_HOOK), "--crawl-id=provider-http-adopt"],
            cwd=str(provider_chrome_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=provider_env,
        )

        try:
            wait_for_chrome_session_state(
                provider_chrome_dir,
                env=provider_env,
                require_browser_ready=True,
            )
            assert provider_process.poll() is None, "provider launch exited early"

            provider_cdp_url = (provider_chrome_dir / "cdp_url.txt").read_text().strip()
            provider_http_url = (
                f"http://127.0.0.1:{port_from_cdp_url(provider_cdp_url)}"
            )

            adopted_dir = Path(tmpdir) / "adopted"
            adopted_dir.mkdir()
            adopted_chrome_dir = adopted_dir / "chrome"
            adopted_chrome_dir.mkdir()

            adopted_env = _isolated_test_env(
                tmpdir,
                CRAWL_DIR=str(adopted_dir),
                CHROME_HEADLESS="true",
                CHROME_CDP_URL=provider_http_url,
                CHROME_IS_LOCAL="false",
                CHROME_KEEPALIVE="true",
            )

            adopted_launch = _run_keepalive_launch(
                [str(CHROME_LAUNCH_HOOK), "--crawl-id=adopt-http-crawl"],
                cwd=str(adopted_chrome_dir),
                capture_output=True,
                text=True,
                timeout=60,
                env=adopted_env,
            )
            assert adopted_launch.returncode == 0, (
                f"adopted launch should succeed with HTTP endpoint:\n"
                f"Stdout: {adopted_launch.stdout}\nStderr: {adopted_launch.stderr}"
            )
            assert (
                adopted_chrome_dir / "cdp_url.txt"
            ).read_text().strip() == provider_http_url
            assert not (chrome_runtime_dir(adopted_chrome_dir) / "chrome.pid").exists()

            crawl_wait = subprocess.run(
                [
                    str(CHROME_CRAWL_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-http-adopt",
                ],
                cwd=str(adopted_chrome_dir),
                capture_output=True,
                text=True,
                timeout=60,
                env=adopted_env,
            )
            assert crawl_wait.returncode == 0, (
                f"crawl wait should succeed for adopted HTTP endpoint:\n"
                f"Stdout: {crawl_wait.stdout}\nStderr: {crawl_wait.stderr}"
            )
            assert "pid=external" in crawl_wait.stderr
            assert provider_http_url in crawl_wait.stderr
        finally:
            _cleanup_launch_process(provider_process, provider_chrome_dir)


def test_missing_netscape_cookies_does_not_abort_launch(tmp_path):
    env = _isolated_test_env(
        tmp_path,
        COOKIES_FILE=str(tmp_path / "missing-cookies.txt"),
    )
    chrome_dir = Path(env["CRAWL_DIR"]) / "chrome"
    process, cdp_url = launch_chromium_session(env, chrome_dir, "missing-cookies")
    try:
        assert process.poll() is None
        assert get_cookies_via_cdp(port_from_cdp_url(cdp_url), env) == []
        assert (
            "continuing without cookie import"
            in (chrome_dir / "chrome_launch.stderr.log").read_text()
        )
    finally:
        _cleanup_launch_process(process, chrome_dir)


@pytest.mark.parametrize("contents", [None, "", "not JSON"])
def test_missing_or_invalid_auth_export_fails_launch(tmp_path, contents):
    auth_file = tmp_path / "auth.json"
    if contents is not None:
        auth_file.write_text(contents)
    env = _isolated_test_env(
        tmp_path,
        AUTH_STORAGE_FILE=str(auth_file),
        CHROME_KEEPALIVE="true",
    )
    chrome_dir = Path(env["CRAWL_DIR"]) / "chrome"
    chrome_dir.mkdir()
    result = subprocess.run(
        [str(CHROME_LAUNCH_HOOK), "--crawl-id=invalid-auth"],
        cwd=chrome_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "ERROR:" in result.stderr
    assert "session started" not in result.stdout
    assert not (chrome_dir / "cdp_url.txt").exists()
    prefix = "ERROR: chrome startup "
    diagnostic = json.loads(
        next(
            line.removeprefix(prefix)
            for line in result.stderr.splitlines()
            if line.startswith(prefix)
        ),
    )
    expected_reason = (
        "missing_auth_file"
        if contents is None
        else "invalid_auth_json"
        if contents
        else "empty_auth_json"
    )
    assert diagnostic["reason"] == expected_reason
    assert str(auth_file) not in json.dumps(diagnostic)
    assert "not JSON" not in json.dumps(diagnostic)
    if contents is None:
        assert "Cookies file not found" in result.stderr
    else:
        assert "Invalid JSON cookie export" in result.stderr


def test_cookies_imported_on_launch():
    """Integration test: COOKIES_FILE is imported at crawl start."""
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir()
        chrome_dir = crawl_dir / "chrome"
        chrome_dir.mkdir()

        cookies_file = Path(tmpdir) / "cookies.txt"
        cookies_file.write_text(
            "\n".join(
                [
                    "# Netscape HTTP Cookie File",
                    "# https://curl.se/docs/http-cookies.html",
                    "# This file was generated by a test",
                    "",
                    "example.com\tTRUE\t/\tFALSE\t2147483647\tabx_test_cookie\thello",
                    "",
                ],
            ),
        )

        env = _isolated_test_env(tmpdir)
        env.update(
            {
                "CHROME_HEADLESS": "true",
                "COOKIES_FILE": str(cookies_file),
                "CRAWL_DIR": str(crawl_dir),
            },
        )

        chrome_launch_process = subprocess.Popen(
            [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-crawl-cookies"],
            cwd=str(chrome_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

        wait_for_chrome_session_state(
            chrome_dir,
            env=env,
            require_browser_ready=True,
        )
        assert chrome_launch_process.poll() is None, "Chrome launch exited early"

        assert (chrome_dir / "cdp_url.txt").exists(), "cdp_url.txt should exist"
        int((chrome_runtime_dir(chrome_dir) / "chrome.pid").read_text().strip())
        port = port_from_cdp_url((chrome_dir / "cdp_url.txt").read_text().strip())

        cookies = get_cookies_via_cdp(port, env)
        cookie_found = any(
            c.get("name") == "abx_test_cookie" and c.get("value") == "hello"
            for c in cookies
        )

        assert cookie_found, "Imported cookie should be present in Chrome session"

        # Cleanup
        _cleanup_launch_process(chrome_launch_process, chrome_dir)


def test_chrome_navigation(chrome_test_url):
    """Integration test: Navigate to a URL."""
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir()
        chrome_dir = crawl_dir / "chrome"
        chrome_dir.mkdir()

        launch_env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            CHROME_HEADLESS="true",
        )
        chrome_launch_process, _cdp_url = launch_chromium_session(
            launch_env,
            chrome_dir,
            "test-crawl-nav",
        )

        # Create snapshot and tab
        snapshot_dir = Path(tmpdir) / "snapshot1"
        snapshot_dir.mkdir()
        snapshot_chrome_dir = snapshot_dir / "chrome"
        snapshot_chrome_dir.mkdir()

        tab_env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            SNAP_DIR=str(snapshot_dir),
            CHROME_HEADLESS="true",
        )
        tab_process = launch_snapshot_tab(
            snapshot_chrome_dir=snapshot_chrome_dir,
            tab_env=tab_env,
            test_url=chrome_test_url,
            snapshot_id="snap-nav-123",
            crawl_id="test-crawl-nav",
        )

        # Navigate to URL
        nav_env = _isolated_test_env(
            tmpdir,
            SNAP_DIR=str(snapshot_dir),
            CHROME_PAGELOAD_TIMEOUT="30",
            CHROME_WAIT_FOR="load",
        )
        result = subprocess.run(
            [
                str(CHROME_NAVIGATE_HOOK),
                f"--url={chrome_test_url}",
                "--snapshot-id=snap-nav-123",
            ],
            cwd=str(snapshot_chrome_dir),
            capture_output=True,
            text=True,
            timeout=120,
            env=nav_env,
        )

        assert result.returncode == 0, (
            f"Navigation failed: {result.stderr}\nStdout: {result.stdout}"
        )

        # Verify navigation outputs
        assert (snapshot_chrome_dir / "navigation.json").exists(), (
            "navigation.json should exist"
        )

        nav_data = json.loads((snapshot_chrome_dir / "navigation.json").read_text())
        assert nav_data.get("status") in [200, 301, 302], (
            f"Should get valid HTTP status: {nav_data}"
        )
        assert nav_data.get("finalUrl"), "Should have final URL"
        record = json.loads(result.stdout)
        assert record["output_json"]["final_url"] == nav_data["finalUrl"]
        assert record["output_json"]["status"] == nav_data["status"]

        # Cleanup
        tab_process.send_signal(signal.SIGTERM)
        tab_process.wait(timeout=10)
        _cleanup_launch_process(chrome_launch_process, chrome_dir)


def test_shared_dir_crawl_snapshot_file_order_and_gating(chrome_test_url):
    """Shared SNAP_DIR/CRAWL_DIR should preserve crawl-vs-snapshot file boundaries in order."""
    with tempfile.TemporaryDirectory() as tmpdir:
        shared_dir = Path(tmpdir) / "shared"
        shared_dir.mkdir()
        chrome_dir = shared_dir / "chrome"
        chrome_dir.mkdir()

        env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(shared_dir),
            SNAP_DIR=str(shared_dir),
            CHROME_HEADLESS="true",
        )

        shared_files = {
            "cdp_url": chrome_dir / "cdp_url.txt",
            "chrome_pid": chrome_runtime_dir(chrome_dir) / "chrome.pid",
        }
        browser_file = chrome_dir / "browser.json"
        snapshot_files = {
            "target": chrome_dir / "target_id.txt",
            "url": chrome_dir / "url.txt",
            "navigation": chrome_dir / "navigation.json",
        }
        chrome_launch_process = None
        crawl_screencast_process = None
        tab_process = None
        try:
            chrome_launch_process = subprocess.Popen(
                [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-shared-order"],
                cwd=str(chrome_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )

            crawl_screencast_hook = (
                CHROME_UTILS.parent.parent
                / "chrome_screencast"
                / "on_CrawlSetup__90_chrome_screencast.daemon.bg.js"
            )
            crawl_screencast_process = subprocess.Popen(
                [str(crawl_screencast_hook), f"--url={chrome_test_url}"],
                cwd=str(shared_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            assert crawl_screencast_process.stdout is not None
            screencast_start = crawl_screencast_process.stdout.readline()
            assert json.loads(screencast_start) == {
                "type": "Process",
                "status": "ready",
                "output_str": "chrome screencast ready",
            }

            wait_for_chrome_session_state(
                chrome_dir,
                env=env,
                require_browser_ready=True,
            )
            assert chrome_launch_process.poll() is None, "Chrome launch exited early"

            assert all(path.exists() for path in shared_files.values()), (
                f"Crawl-scoped files should exist after launch: {shared_files}"
            )
            assert not any(path.exists() for path in snapshot_files.values()), (
                "Launch hook should not create snapshot-scoped files in shared chrome dir"
            )

            cdp_url_before = shared_files["cdp_url"].read_text().strip()
            chrome_pid_before = shared_files["chrome_pid"].read_text().strip()
            browser_before = browser_file.read_text() if browser_file.exists() else None
            assert cdp_url_before.startswith(("ws://127.0.0.1:", "ws://localhost:")), (
                cdp_url_before
            )
            port_before = str(port_from_cdp_url(cdp_url_before))
            os.kill(int(chrome_pid_before), 0)
            assert fetch_devtools_targets(cdp_url_before), (
                "crawl launch should expose a live DevTools target list"
            )

            screencast_stdout, screencast_stderr = crawl_screencast_process.communicate(
                timeout=30,
            )
            assert crawl_screencast_process.returncode == 0, (
                "crawl screencast should publish startup and exit:\n"
                f"Stdout: {screencast_start}{screencast_stdout}\n"
                f"Stderr: {screencast_stderr}"
            )
            assert "chrome screencast starting" in screencast_stderr
            # readline() consumed the required Process record above. Setup
            # must exit without publishing any further records or diagnostics.
            assert screencast_stdout == ""
            assert not (shared_dir / "chrome_screencast" / "latest.jpg").exists(), (
                "crawl setup should not publish a blank bootstrap frame"
            )
            assert not any(path.exists() for path in snapshot_files.values()), (
                "crawl screencast must not synthesize snapshot-scoped files"
            )

            crawl_wait = subprocess.run(
                [
                    str(CHROME_CRAWL_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-shared-order",
                ],
                cwd=str(chrome_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            assert crawl_wait.returncode == 0, (
                f"crawl wait should succeed before snapshot setup:\n"
                f"Stdout: {crawl_wait.stdout}\nStderr: {crawl_wait.stderr}"
            )
            assert f"pid={chrome_pid_before}" in crawl_wait.stderr
            assert f":{port_before}" in crawl_wait.stderr
            assert not any(path.exists() for path in snapshot_files.values()), (
                "crawl wait should not create snapshot-scoped files"
            )

            snapshot_wait_before_tab = subprocess.run(
                [
                    str(CHROME_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-shared-order",
                ],
                cwd=str(chrome_dir),
                capture_output=True,
                text=True,
                timeout=15,
                env=env | {"CHROME_TIMEOUT": "1"},
            )
            assert snapshot_wait_before_tab.returncode != 0, (
                "snapshot wait should fail before snapshot tab creates target_id.txt"
            )
            assert not snapshot_files["target"].exists(), (
                "snapshot wait must not synthesize target_id.txt before chrome_tab runs"
            )

            delayed_snapshot_wait = subprocess.Popen(
                [
                    str(CHROME_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-shared-order-delayed",
                ],
                cwd=str(chrome_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env | {"CHROME_TIMEOUT": "5"},
            )
            assert delayed_snapshot_wait.poll() is None, (
                "snapshot wait must remain blocked before tab readiness is published"
            )

            tab_process = launch_snapshot_tab(
                snapshot_chrome_dir=chrome_dir,
                tab_env=env,
                test_url=chrome_test_url,
                snapshot_id="snap-shared-order",
                crawl_id="test-shared-order",
            )
            delayed_wait_stdout, delayed_wait_stderr = (
                delayed_snapshot_wait.communicate(timeout=15)
            )
            assert delayed_snapshot_wait.returncode == 0, (
                "snapshot wait should block until tab markers appear, not fail immediately when it starts before chrome_tab:\n"
                f"Stdout: {delayed_wait_stdout}\nStderr: {delayed_wait_stderr}"
            )

            target_id_before_wait = snapshot_files["target"].read_text().strip()
            url_before_wait = snapshot_files["url"].read_text().strip()
            assert url_before_wait == chrome_test_url
            if browser_before is None:
                assert browser_file.exists(), (
                    "chrome_tab should wait for crawl launch to publish browser.json"
                )
                copied_browser = json.loads(browser_file.read_text())
                assert copied_browser.get("ready") is True, copied_browser
            else:
                assert browser_file.read_text() == browser_before
            assert not snapshot_files["navigation"].exists(), (
                "chrome_tab should not create navigation.json before navigate"
            )
            assert shared_files["cdp_url"].read_text().strip() == cdp_url_before
            assert shared_files["chrome_pid"].read_text().strip() == chrome_pid_before

            tab_targets = fetch_devtools_targets(cdp_url_before)
            tab_target = next(
                (
                    target
                    for target in tab_targets
                    if target.get("id") == target_id_before_wait
                ),
                None,
            )
            assert tab_target is not None, "chrome_tab should create a live page target"
            assert tab_target.get("type") == "page"
            assert tab_target.get("url") == "about:blank"

            snapshot_wait = subprocess.run(
                [
                    str(CHROME_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-shared-order",
                ],
                cwd=str(chrome_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            assert snapshot_wait.returncode == 0, (
                f"snapshot wait should succeed after chrome_tab:\n"
                f"Stdout: {snapshot_wait.stdout}\nStderr: {snapshot_wait.stderr}"
            )
            assert f"target={target_id_before_wait}" in snapshot_wait.stdout
            assert f"port={port_before}" in snapshot_wait.stdout
            assert snapshot_files["target"].read_text().strip() == target_id_before_wait
            assert snapshot_files["url"].read_text().strip() == chrome_test_url

            navigate = subprocess.run(
                [
                    str(CHROME_NAVIGATE_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-shared-order",
                ],
                cwd=str(chrome_dir),
                capture_output=True,
                text=True,
                timeout=60,
                env=env | {"CHROME_PAGELOAD_TIMEOUT": "30", "CHROME_WAIT_FOR": "load"},
            )
            assert navigate.returncode == 0, (
                f"navigate should succeed after snapshot wait:\n"
                f"Stdout: {navigate.stdout}\nStderr: {navigate.stderr}"
            )
            nav_data = json.loads(snapshot_files["navigation"].read_text())
            assert nav_data["url"] == chrome_test_url
            final_url = nav_data["finalUrl"]
            assert nav_data["status"] == 200
            assert final_url.rstrip("/") == chrome_test_url.rstrip("/")
            assert shared_files["cdp_url"].read_text().strip() == cdp_url_before
            assert shared_files["chrome_pid"].read_text().strip() == chrome_pid_before
            if browser_before is not None:
                assert browser_file.read_text() == browser_before
            assert snapshot_files["target"].read_text().strip() == target_id_before_wait

            navigated_targets = fetch_devtools_targets(cdp_url_before)
            navigated_target = next(
                (
                    target
                    for target in navigated_targets
                    if target.get("id") == target_id_before_wait
                ),
                None,
            )
            assert navigated_target is not None, (
                "navigation should keep the same target alive"
            )
            assert navigated_target.get("url", "").rstrip(
                "/",
            ) == chrome_test_url.rstrip("/")
        finally:
            if (
                crawl_screencast_process is not None
                and crawl_screencast_process.poll() is None
            ):
                crawl_screencast_process.send_signal(signal.SIGTERM)
                crawl_screencast_process.wait(timeout=10)
            if tab_process is not None:
                tab_process.send_signal(signal.SIGTERM)
                tab_process.wait(timeout=10)
            assert not snapshot_files["target"].exists(), (
                "target_id.txt should be removed after snapshot tab teardown"
            )
            if chrome_launch_process is not None:
                chrome_launch_process.send_signal(signal.SIGTERM)
                chrome_launch_process.wait(timeout=10)
            assert not shared_files["chrome_pid"].exists(), (
                "chrome.pid should be removed after crawl teardown"
            )


def test_shared_dir_extensions_metadata_created_and_preserved_when_enabled(
    chrome_test_url,
):
    """Shared crawl/snapshot setup should create correct browser.json when extensions are enabled."""
    with tempfile.TemporaryDirectory() as tmpdir:
        shared_dir = Path(tmpdir) / "shared"
        shared_dir.mkdir()
        chrome_dir = shared_dir / "chrome"
        chrome_dir.mkdir()

        install_env = _isolated_test_env(tmpdir)
        extensions_dir = Path(get_extensions_dir(env=install_env))
        cached_ext = _install_test_extension(extensions_dir, install_env)
        extension_cache = extensions_dir / f"{TEST_EXTENSION_NAME}.extension.json"
        assert extension_cache.exists(), "test extension cache should exist"

        env = install_env | {
            "CRAWL_DIR": str(shared_dir),
            "SNAP_DIR": str(shared_dir),
            "CHROME_HEADLESS": "true",
        }
        browser_file = chrome_dir / "browser.json"
        chrome_launch_process = None
        tab_process = None
        try:
            chrome_launch_process = subprocess.Popen(
                [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-shared-exts"],
                cwd=str(chrome_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            wait_for_chrome_session_state(
                chrome_dir,
                env=env,
                require_browser_ready=True,
            )
            assert chrome_launch_process.poll() is None, "Chrome launch exited early"

            assert browser_file.exists(), (
                "chrome launch should create browser.json when extensions are enabled"
            )
            crawl_browser_text = browser_file.read_text()
            crawl_browser = json.loads(crawl_browser_text)
            assert crawl_browser.get("ready") is True, crawl_browser
            crawl_extensions = crawl_browser.get("extensions")
            assert isinstance(crawl_extensions, list), crawl_browser
            extension_entry = next(
                (
                    entry
                    for entry in crawl_extensions
                    if entry.get("name") == TEST_EXTENSION_NAME
                ),
                None,
            )
            assert extension_entry is not None, crawl_extensions
            assert extension_entry.get("webstore_id") == cached_ext["webstore_id"]
            assert (
                extension_entry["source_unpacked_path"] == cached_ext["unpacked_path"]
            )
            assert extension_entry["unpacked_path"] != cached_ext["unpacked_path"]
            assert extension_entry.get("id"), extension_entry
            assert extension_entry.get("id") != cached_ext["id"], extension_entry
            assert extension_entry.get("manifest_version") == 3, extension_entry
            assert "load_error" not in extension_entry, extension_entry
            assert "load_path" not in extension_entry, extension_entry
            assert "target" not in extension_entry, extension_entry
            assert "target_type" not in extension_entry, extension_entry
            assert "target_url" not in extension_entry, extension_entry
            assert "target_error" not in extension_entry, extension_entry
            assert Path(extension_entry["unpacked_path"]).is_dir(), extension_entry
            assert (Path(extension_entry["unpacked_path"]) / "manifest.json").is_file()
            assert (
                wait_for_extensions_metadata(chrome_dir, timeout_seconds=10)
                == crawl_extensions
            )

            tab_process = launch_snapshot_tab(
                snapshot_chrome_dir=chrome_dir,
                tab_env=env,
                test_url=chrome_test_url,
                snapshot_id="snap-shared-exts",
                crawl_id="test-shared-exts",
            )
            assert json.loads(browser_file.read_text()) == crawl_browser
            assert browser_file.read_text() == crawl_browser_text

            snapshot_wait = subprocess.run(
                [
                    str(CHROME_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-shared-exts",
                ],
                cwd=str(chrome_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            assert snapshot_wait.returncode == 0, (
                f"snapshot wait should succeed with extensions enabled:\n"
                f"Stdout: {snapshot_wait.stdout}\nStderr: {snapshot_wait.stderr}"
            )
            assert json.loads(browser_file.read_text()) == crawl_browser
            assert browser_file.read_text() == crawl_browser_text
        finally:
            if tab_process is not None:
                tab_process.send_signal(signal.SIGTERM)
                tab_process.wait(timeout=10)
            if chrome_launch_process is not None:
                chrome_launch_process.send_signal(signal.SIGTERM)
                chrome_launch_process.wait(timeout=10)


def test_http_only_navigation_does_not_require_https_first_dialog(
    tmp_path,
    chrome_test_url,
):
    """Explicit HTTP captures must work when the origin cannot serve HTTPS."""
    # Chromium exempts localhost and nondefault ports from HTTPS-First warnings.
    # Route a normal HTTP origin to the existing real server using Chrome DNS.
    url = "http://archivebox-http.example.com/"
    fixture_address = urlsplit(chrome_test_url).netloc
    with chrome_session(
        tmp_path,
        test_url=url,
        env_overrides={
            "CHROME_ARGS_EXTRA": json.dumps(
                [
                    # The local server is reachable only through Chrome's resolver rule.
                    "--no-proxy-server",
                    f"--host-resolver-rules=MAP archivebox-http.example.com {fixture_address}",
                ],
            ),
        },
    ) as (_process, _pid, chrome_dir, env):
        navigation = json.loads((chrome_dir / "navigation.json").read_text())
        assert navigation["status"] == 200
        assert navigation["finalUrl"] == url
        page = _probe_current_snapshot_page(chrome_dir, env)
        assert page["url"] == url
        assert page["title"] == "Example Domain"
        assert "Deterministic Local Fixture" in page["bodyText"]


def test_navigation_follows_immediate_meta_refresh(tmp_path, httpserver):
    # A real resource can keep load pending after DOMContentLoaded. Chrome
    # schedules zero-delay refreshes only when the first document finishes.
    httpserver.expect_request("/old").respond_with_data(
        '<meta http-equiv="REFRESH" content="0;url=/new">'
        '<iframe src="/embedded"></iframe>',
        content_type="text/html",
    )
    httpserver.expect_request("/embedded").respond_with_data(
        "<p>Embedded</p>",
        content_type="text/html",
    )
    httpserver.expect_request("/new").respond_with_data(
        "<title>Moved article</title><p>The current article.</p>",
        content_type="text/html",
    )
    with chrome_session(tmp_path, test_url=httpserver.url_for("/old")) as (
        _,
        _,
        chrome,
        env,
    ):
        navigation = json.loads((chrome / "navigation.json").read_text())
        assert navigation["status"] == 200, navigation
        assert navigation["finalUrl"] == httpserver.url_for("/new"), navigation
        assert _probe_current_snapshot_page(chrome, env)["title"] == "Moved article"


def test_late_unreachable_document_cannot_be_captured(
    tmp_path,
    chrome_test_url,
    free_tcp_port,
):
    # The original navigation really completed. A later page redirect can
    # replace that tab before the independent capture hooks connect.
    with chrome_session(tmp_path, test_url=chrome_test_url) as (_, _, chrome, env):
        script = """
const utils = require(process.argv[1]);
(async () => {
  const {browser, page, cdpSession} = await utils.connectToPage({chromeSessionDir: process.argv[2]});
  const result = await cdpSession.send('Page.navigate', {url: process.argv[3]});
  await page.waitForFunction(() => location.protocol === 'chrome-error:');
  console.log(result.errorText, page.url());
  await browser.disconnect();
})().catch(error => { console.error(error); process.exit(1); });
"""
        target = f"http://127.0.0.1:{free_tcp_port}/"
        changed = subprocess.run(
            [env["NODE_BINARY"], "-e", script, str(CHROME_UTILS), str(chrome), target],
            env=env,
            text=True,
            capture_output=True,
            timeout=20,
        )
        assert changed.returncode == 0, changed.stderr
        assert "net::ERR_CONNECTION_REFUSED" in changed.stdout
        for plugin, hook, filename in (
            ("screenshot", "on_Snapshot__51_screenshot.js", "screenshot.png"),
            ("chrome_mhtml", "on_Snapshot__54_chrome_mhtml.js", "snapshot.mhtml"),
        ):
            result = subprocess.run(
                [
                    str(CHROME_UTILS.parent.parent / plugin / hook),
                    f"--url={chrome_test_url}",
                ],
                cwd=chrome.parent,
                # Both hooks must reach the error-page check even when disabled by default.
                env=env | {f"{plugin.upper()}_ENABLED": "true"},
                capture_output=True,
                text=True,
                timeout=20,
            )
            assert result.returncode == 1, result.stdout + result.stderr
            assert "unreachable error page" in result.stdout
            assert not (chrome.parent / plugin / filename).exists()


def test_navigation_detects_history_back_to_blank(tmp_path, httpserver):
    """A committed history entry has no pending HTTP response to wait for."""
    httpserver.expect_request("/return.html").respond_with_data(
        '<body onload="history.back()">Article</body>',
        content_type="text/html",
    )
    url = httpserver.url_for("/return.html")
    with chrome_session(tmp_path, test_url=url, navigate=False) as (_, _, chrome, env):
        result = subprocess.run(
            [str(CHROME_NAVIGATE_HOOK), f"--url={url}"],
            cwd=chrome,
            env=env | {"CHROME_DELAY_AFTER_LOAD": "1", "CHROME_TIMEOUT": "10"},
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 1, result.stdout + result.stderr
        navigation = json.loads((chrome / "navigation.json").read_text())
        assert navigation["pageUrl"] == "about:blank", navigation
        assert "returned to about:blank" in navigation["error"]
        assert navigation["status"] == 200
        assert navigation["attempts"] == 1


@pytest.mark.parametrize("redirect", ["script", "refresh"])
def test_navigation_rejects_unreachable_client_side_replacement(
    tmp_path,
    free_tcp_port,
    redirect,
):
    target = f"http://127.0.0.1:{free_tcp_port}/"
    (tmp_path / "redirect.html").write_text(
        f"<script>location.replace({json.dumps(target)})</script>"
        if redirect == "script"
        else f'<meta http-equiv="refresh" content="0; url={target}">',
    )
    handler = partial(SimpleHTTPRequestHandler, directory=str(tmp_path))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/redirect.html"
            with chrome_session(tmp_path, test_url=url, navigate=False) as (
                _,
                _,
                chrome,
                env,
            ):
                result = subprocess.run(
                    [str(CHROME_NAVIGATE_HOOK), f"--url={url}"],
                    cwd=chrome,
                    env=env | {"CHROME_PAGELOAD_TIMEOUT": "5"},
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                assert result.returncode == 1, result.stdout + result.stderr
                navigation = json.loads((chrome / "navigation.json").read_text())
                assert "unreachable error page" in navigation["error"]
                assert navigation["status"] is None
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize("wait_until", ["domcontentloaded", "load"])
def test_navigation_domcontentloaded_does_not_wait_for_unfinished_iframe(
    tmp_path,
    httpserver,
    wait_until,
):
    embedded_dir = tmp_path / "embedded"
    embedded_dir.mkdir()
    (embedded_dir / "index.html").write_text(
        "<html><body>embedded document</body></html>",
    )
    (embedded_dir / "held.html").write_text(
        "<html><body>unfinished embed</body></html>",
    )
    article_dir = embedded_dir / "article"
    article_dir.mkdir()
    (article_dir / "index.html").write_text(
        "<!doctype html><title>Cached article</title>",
    )
    # Require revalidation instead of depending on Chrome's heuristic freshness
    # for http.server's Last-Modified response. The real static-file handler
    # still evaluates If-Modified-Since and serves the file/304 itself.
    server_script = """
import faulthandler
import signal

# Preserve the child stack if startup stalls and the parent terminates it.
faulthandler.register(signal.SIGTERM, all_threads=True, chain=True)

import http.server
import socketserver
import functools
import sys

class LoopbackHTTPServer(http.server.ThreadingHTTPServer):
    def server_bind(self):
        # Numeric loopback needs no reverse DNS before the readiness banner.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

class RevalidatedFiles(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header('Cache-Control', 'no-cache')
        super().end_headers()

http.server.test(HandlerClass=functools.partial(RevalidatedFiles, directory=sys.argv[1]), ServerClass=LoopbackHTTPServer, port=0, bind='127.0.0.1')
"""
    server = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-c",
            server_script,
            str(embedded_dir),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        assert server.stdout is not None
        assert select.select([server.stdout], [], [], 10)[0], (
            "HTTP server did not start"
        )
        # Avoid TextIO read-ahead hiding child stderr from communicate().
        announcement = os.read(server.stdout.fileno(), 4096).decode()
        assert " port " in announcement, announcement
        port = int(announcement.split(" port ", 1)[1].split(" ", 1)[0])
        iframe_url = f"http://127.0.0.1:{port}/"
        with urlopen(iframe_url, timeout=5) as response:
            assert response.read() == b"<html><body>embedded document</body></html>"
        httpserver.expect_request("/main").respond_with_data(
            "<!doctype html><title>Main document ready</title>"
            f'<p>The main document is available.</p><iframe src="{iframe_url}held.html"></iframe>',
            content_type="text/html",
        )
        url = httpserver.url_for("/main")
        with chrome_session(
            tmp_path,
            test_url=url,
            navigate=False,
            env_overrides={"CHROME_WAIT_FOR": wait_until},
        ) as (_process, _pid, chrome_dir, env):
            # Exercise the directory redirect, then navigate to the current
            # canonical URL so Chrome revalidates it instead of using a fresh
            # cache entry while following the redirect again.
            for article_path in ("article", "article/"):
                cached = subprocess.run(
                    [str(CHROME_NAVIGATE_HOOK), f"--url={iframe_url}{article_path}"],
                    cwd=chrome_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                assert cached.returncode == 0, cached.stdout + cached.stderr
                saved = json.loads((chrome_dir / "navigation.json").read_text())
                assert saved["status"] == 200
                assert saved["finalUrl"] == f"{iframe_url}article/"
            # Pause a real origin after readiness; its new iframe response cannot finish.
            os.killpg(server.pid, signal.SIGSTOP)

            result = subprocess.run(
                [str(CHROME_NAVIGATE_HOOK), f"--url={url}"],
                cwd=chrome_dir,
                env=env
                | {
                    "CHROME_PAGELOAD_TIMEOUT": "5",
                    "NODE_DEBUG": "puppeteer:protocol:SEND*",
                },
                capture_output=True,
                text=True,
                timeout=15,
            )
            navigation = json.loads((chrome_dir / "navigation.json").read_text())
            if wait_until == "load":
                assert result.returncode == 1
                assert "Navigation timeout" in navigation["error"]
                assert navigation["waitUntil"] == "load"
                return
            assert result.returncode == 0, result.stdout + result.stderr
            # The main-document waiter needs one CDP network stream. A second
            # Puppeteer subscription duplicates every subresource on busy pages.
            assert result.stderr.count("Network.enable") == 1, result.stderr
            # Navigation consumes headers and status only. Chrome should not
            # retain a private copy of the bodies owned by responses.
            assert '"maxTotalBufferSize":0' in result.stderr, result.stderr
            assert '"maxResourceBufferSize":0' in result.stderr, result.stderr
            page = _probe_current_snapshot_page(chrome_dir, env)
            assert page["title"] == "Main document ready"
            assert "The main document is available." in page["bodyText"]
            assert navigation["status"] == 200
            assert navigation["finalUrl"] == url
            assert navigation["content_type"] == "text/html"
            title = subprocess.run(
                [
                    str(
                        CHROME_UTILS.parent.parent
                        / "title"
                        / "on_Snapshot__54_title.js",
                    ),
                    f"--url={url}",
                ],
                cwd=chrome_dir.parent,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            assert title.returncode == 0, title.stdout + title.stderr
            assert (
                chrome_dir.parent / "title" / "title.txt"
            ).read_text().strip() == "Main document ready"
    finally:
        failure = sys.exception()
        if server.poll() is None:
            try:
                os.killpg(server.pid, signal.SIGCONT)
                os.killpg(server.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        server_output, _ = server.communicate(timeout=10)
        if failure is not None:
            failure.add_note(f"HTTP server exit={server.returncode}:\n{server_output}")
        else:
            assert '"GET /article/ HTTP/1.1" 304' in server_output, server_output


def test_chrome_wait_rejects_stale_cdp_markers(chrome_test_url):
    """chrome_wait should not treat stale marker files as a live CDP session."""
    with tempfile.TemporaryDirectory() as tmpdir:
        with chrome_session(
            Path(tmpdir),
            snapshot_id="snap-wait-stale",
            test_url=chrome_test_url,
            navigate=True,
            timeout=45,
        ) as (_process, chrome_pid, snapshot_chrome_dir, wait_env):
            assert kill_chrome(chrome_pid)
            assert not is_pid_alive(chrome_pid)
            wait_env["CHROME_TIMEOUT"] = "1"
            result = subprocess.run(
                [
                    str(CHROME_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-wait-stale",
                ],
                cwd=str(snapshot_chrome_dir),
                capture_output=True,
                text=True,
                timeout=10,
                env=wait_env,
            )

        assert result.returncode == 1, (
            f"chrome_wait should fail for stale CDP markers: {result.stderr}\nStdout: {result.stdout}"
        )
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        assert payload["status"] == "failed"
        assert (
            payload["output_str"]
            == "No Chrome session found (chrome plugin must run first)"
        )


def test_crawl_wait_rechecks_connectability_with_and_without_file_changes(
    chrome_test_url,
):
    """crawl wait should revalidate changed and transiently busy endpoints."""
    with tempfile.TemporaryDirectory() as tmpdir:
        (
            _stale_provider_dir,
            _stale_provider_chrome_dir,
            stale_provider_env,
            stale_provider_cdp_url,
            stale_provider_pid,
        ) = _launch_keepalive_local_provider_browser(
            tmpdir,
            crawl_dir_name="stale-provider-crawl-wait-file-change",
        )
        (
            _provider_dir,
            provider_chrome_dir,
            provider_env,
            provider_cdp_url,
            provider_pid,
        ) = _launch_keepalive_local_provider_browser(
            tmpdir,
            crawl_dir_name="live-provider-crawl-wait-file-change",
        )
        assert kill_chrome(stale_provider_pid)
        assert not is_pid_alive(stale_provider_pid)
        wait_process = None
        try:
            adopted_dir = Path(tmpdir) / "adopted-crawl-wait-file-change"
            adopted_dir.mkdir()
            adopted_chrome_dir = adopted_dir / "chrome"
            adopted_chrome_dir.mkdir()
            adopted_chrome_dir.joinpath("cdp_url.txt").write_text(
                stale_provider_cdp_url,
            )
            write_browser_metadata(adopted_chrome_dir, env=stale_provider_env)

            adopted_env = _isolated_test_env(
                tmpdir,
                CRAWL_DIR=str(adopted_dir),
                CHROME_IS_LOCAL="false",
                CHROME_TIMEOUT="5",
            )

            wait_process = subprocess.Popen(
                [
                    str(CHROME_CRAWL_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-crawl-wait-file-change",
                ],
                cwd=str(adopted_chrome_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=adopted_env,
            )
            assert wait_process.stderr is not None
            startup_line = wait_process.stderr.readline()
            assert startup_line.startswith("waiting for "), startup_line
            assert wait_process.poll() is None, (
                "crawl wait should still be blocked on the unreachable endpoint"
            )

            adopted_chrome_dir.joinpath("cdp_url.txt").write_text(provider_cdp_url)

            stdout, stderr = wait_process.communicate(timeout=15)
            assert wait_process.returncode == 0, (
                "crawl wait should accept the newly published connectable endpoint:\n"
                f"Stdout: {stdout}\nStderr: {stderr}"
            )
            assert "ready pid=external" in stderr.lower(), stderr

            os.kill(provider_pid, signal.SIGSTOP)
            wait_process = subprocess.Popen(
                [
                    str(CHROME_CRAWL_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-crawl-wait-connectability",
                ],
                cwd=str(adopted_chrome_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=adopted_env,
            )
            assert wait_process.stderr is not None
            startup_line = wait_process.stderr.readline()
            assert startup_line.startswith("waiting for "), startup_line
            time.sleep(1.5)
            assert wait_process.poll() is None
            os.kill(provider_pid, signal.SIGCONT)

            stdout, stderr = wait_process.communicate(timeout=15)
            assert wait_process.returncode == 0, (
                "crawl wait should accept the same endpoint after it resumes:\n"
                f"Stdout: {stdout}\nStderr: {stderr}"
            )
            assert "ready pid=external" in stderr.lower(), stderr
        finally:
            try:
                os.kill(provider_pid, signal.SIGCONT)
            except OSError:
                pass
            if wait_process is not None and wait_process.poll() is None:
                wait_process.send_signal(signal.SIGTERM)
                wait_process.wait(timeout=15)
            assert kill_chrome(provider_pid, str(provider_chrome_dir))
            assert not is_pid_alive(provider_pid)


def test_cleanup_stale_chrome_session_artifacts_only_when_stale():
    """Stale chrome markers should be removed, but only when they are actually stale."""
    with tempfile.TemporaryDirectory() as tmpdir:
        _provider_dir, session_dir, env, _cdp_url, pid = (
            _launch_keepalive_local_provider_browser(
                tmpdir,
                crawl_dir_name="provider-stale-cleanup",
            )
        )
        assert kill_chrome(pid)
        assert not is_pid_alive(pid)
        result = _cleanup_session_artifacts(
            session_dir,
            env,
        )

        assert result["hasArtifacts"] is True
        assert result["stale"] is True
        assert "cdp_url.txt" in result["cleanedFiles"]
        assert not (session_dir / "cdp_url.txt").exists()


def test_cleanup_stale_chrome_session_artifacts_keeps_live_session():
    """Healthy Chrome sessions should not have their marker files removed."""
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir()
        chrome_dir = crawl_dir / "chrome"
        chrome_dir.mkdir()

        env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            CHROME_HEADLESS="true",
        )
        chrome_launch_process = subprocess.Popen(
            [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-stale-cleanup"],
            cwd=str(chrome_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

        try:
            wait_for_chrome_session_state(
                chrome_dir,
                env=env,
                require_browser_ready=True,
            )
            assert chrome_launch_process.poll() is None, "Chrome launch exited early"

            result = _cleanup_session_artifacts(chrome_dir, env)

            assert result["hasArtifacts"] is True
            assert result["stale"] is False
            assert result["cleanedFiles"] == []
            assert (chrome_dir / "cdp_url.txt").exists()
            assert (chrome_runtime_dir(chrome_dir) / "chrome.pid").exists()
        finally:
            _cleanup_launch_process(chrome_launch_process, chrome_dir)


def test_tab_cleanup_on_sigterm(chrome_test_url, tmp_path):
    """Integration test: Tab cleanup when receiving SIGTERM."""
    tmpdir = tmp_path
    crawl_dir = Path(tmpdir) / "crawl"
    chrome_dir = crawl_dir / "chrome"
    chrome_launch_process = None
    try:
        crawl_dir.mkdir()
        chrome_dir.mkdir()

        launch_env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            CHROME_HEADLESS="true",
        )
        chrome_launch_process, _cdp_url = launch_chromium_session(
            launch_env,
            chrome_dir,
            "test-cleanup",
        )
        chrome_pid = int(
            (chrome_runtime_dir(chrome_dir) / "chrome.pid").read_text().strip(),
        )

        # Create snapshot and tab - run in background
        snapshot_dir = Path(tmpdir) / "snapshot1"
        snapshot_dir.mkdir()
        snapshot_chrome_dir = snapshot_dir / "chrome"
        snapshot_chrome_dir.mkdir()

        tab_env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            SNAP_DIR=str(snapshot_dir),
            CHROME_HEADLESS="true",
        )
        tab_process = launch_snapshot_tab(
            snapshot_chrome_dir=snapshot_chrome_dir,
            tab_env=tab_env,
            test_url=chrome_test_url,
            snapshot_id="snap-cleanup",
            crawl_id="test-cleanup",
        )

        # Send SIGTERM to tab process
        tab_process.send_signal(signal.SIGTERM)
        tab_process.communicate(timeout=10)

        assert tab_process.returncode == 0, (
            "Tab process should exit cleanly: "
            + (snapshot_chrome_dir / "chrome_tab.stderr.log").read_text()
        )
        _assert_snapshot_page_state_cleared(snapshot_chrome_dir)
        assert (snapshot_chrome_dir / "cdp_url.txt").exists(), (
            "tab cleanup must leave the browser CDP marker for crawl-level browser ownership"
        )

        # Chrome should still be running
        try:
            os.kill(chrome_pid, 0)
        except OSError:
            raise AssertionError("Chrome should still be running after tab cleanup")

    finally:
        if chrome_launch_process is not None:
            _cleanup_launch_process(chrome_launch_process, chrome_dir)


@pytest.mark.parametrize("wait_until", ["domcontentloaded", "load"])
def test_tab_cleanup_on_sigterm_interrupts_inflight_navigation(httpserver, wait_until):
    """Tab cleanup must not wait for a separate navigation client's lifecycle."""
    navigation_started = threading.Event()
    navigation_release = threading.Event()

    def blocked_navigation(_request):
        navigation_started.set()
        if not navigation_release.wait(timeout=30):
            return Response("navigation release was not signaled", status=500)
        return Response("<html><body>navigation released</body></html>")

    httpserver.expect_oneshot_request("/tab-cleanup").respond_with_handler(
        blocked_navigation,
    )
    navigation_url = httpserver.url_for("/tab-cleanup")

    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir()
        crawl_chrome_dir = crawl_dir / "chrome"
        crawl_chrome_dir.mkdir()
        snapshot_dir = Path(tmpdir) / "snapshot"
        snapshot_dir.mkdir()
        snapshot_chrome_dir = snapshot_dir / "chrome"
        snapshot_chrome_dir.mkdir()

        env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            SNAP_DIR=str(snapshot_dir),
            CHROME_HEADLESS="true",
            CHROME_WAIT_FOR=wait_until,
        )
        chrome_launch_process, _cdp_url = launch_chromium_session(
            env,
            crawl_chrome_dir,
            "test-tab-cleanup-navigation",
        )
        chrome_pid = int(
            (chrome_runtime_dir(crawl_chrome_dir) / "chrome.pid").read_text().strip(),
        )
        tab_process = launch_snapshot_tab(
            snapshot_chrome_dir=snapshot_chrome_dir,
            tab_env=env,
            test_url=navigation_url,
            snapshot_id="snap-tab-cleanup-navigation",
            crawl_id="test-tab-cleanup-navigation",
        )
        navigate_process = subprocess.Popen(
            [
                str(CHROME_NAVIGATE_HOOK),
                f"--url={navigation_url}",
                "--snapshot-id=snap-tab-cleanup-navigation",
            ],
            cwd=str(snapshot_chrome_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env | {"CHROME_PAGELOAD_TIMEOUT": "30"},
        )

        try:
            assert navigation_started.wait(timeout=30), (
                "navigation hook did not request the blocking test page"
            )
            tab_process.send_signal(signal.SIGTERM)
            _tab_stdout, tab_stderr = tab_process.communicate(timeout=10)
            assert tab_process.returncode == 0, tab_stderr
            navigate_stdout, navigate_stderr = navigate_process.communicate(timeout=10)
            assert navigate_process.returncode != 0, (
                f"closing the tab should interrupt its active navigation:\n"
                f"Stdout: {navigate_stdout}\nStderr: {navigate_stderr}"
            )
            assert not (snapshot_chrome_dir / "target_id.txt").exists()
            assert not (snapshot_chrome_dir / "url.txt").exists()
            navigation_state = json.loads(
                (snapshot_chrome_dir / "navigation.json").read_text(),
            )
            assert (
                "Target" in navigation_state["error"]
                or "closed" in navigation_state["error"]
                or "detached" in navigation_state["error"]
            ), navigation_state
            assert is_pid_alive(chrome_pid), (
                "closing the snapshot tab must not close its crawl browser"
            )
        finally:
            navigation_release.set()
            if navigate_process.poll() is None:
                navigate_process.send_signal(signal.SIGTERM)
            navigate_process.communicate(timeout=10)
            if tab_process.poll() is None:
                tab_process.send_signal(signal.SIGTERM)
                tab_process.communicate(timeout=10)
            _cleanup_launch_process(chrome_launch_process, crawl_chrome_dir)


def test_snapshot_wait_survives_idle_delay_with_shared_dirs(chrome_test_url):
    """Snapshot tab should remain connectable even when SNAP_DIR and CRAWL_DIR are shared."""
    with tempfile.TemporaryDirectory() as tmpdir:
        shared_dir = Path(tmpdir) / "shared"
        shared_dir.mkdir()
        chrome_dir = shared_dir / "chrome"
        chrome_dir.mkdir()

        env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(shared_dir),
            SNAP_DIR=str(shared_dir),
            CHROME_HEADLESS="true",
        )

        chrome_launch_process = subprocess.Popen(
            [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-shared-dirs"],
            cwd=str(chrome_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

        wait_for_chrome_session_state(
            chrome_dir,
            env=env,
            require_browser_ready=True,
        )
        assert chrome_launch_process.poll() is None, "Chrome launch exited early"

        int((chrome_runtime_dir(chrome_dir) / "chrome.pid").read_text().strip())
        tab_process = launch_snapshot_tab(
            snapshot_chrome_dir=chrome_dir,
            tab_env=env,
            test_url=chrome_test_url,
            snapshot_id="snap-shared",
            crawl_id="test-shared-dirs",
        )

        assert not threading.Event().wait(timeout=8), (
            "idle interval event should remain unset"
        )

        result = subprocess.run(
            [
                str(CHROME_WAIT_HOOK),
                f"--url={chrome_test_url}",
                "--snapshot-id=snap-shared",
            ],
            cwd=str(chrome_dir),
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

        assert result.returncode == 0, (
            f"chrome_wait should reconnect after idle delay when dirs are shared:\n"
            f"Stdout: {result.stdout}\nStderr: {result.stderr}"
        )

        tab_process.send_signal(signal.SIGTERM)
        tab_process.wait(timeout=10)
        _cleanup_launch_process(chrome_launch_process, chrome_dir)


def test_concurrent_same_dir_reuses_one_browser_and_one_target(chrome_test_url):
    """Concurrent same-dir launch/tab calls should converge on one live browser and one canonical target."""
    with tempfile.TemporaryDirectory() as tmpdir:
        shared_dir = Path(tmpdir) / "shared"
        shared_dir.mkdir()
        chrome_dir = shared_dir / "chrome"
        chrome_dir.mkdir()
        env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(shared_dir),
            SNAP_DIR=str(shared_dir),
            CHROME_HEADLESS="true",
        )

        launch_a = launch_b = tab_a = tab_b = None
        try:
            launch_a = subprocess.Popen(
                [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-concurrent"],
                cwd=str(chrome_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            launch_b = subprocess.Popen(
                [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-concurrent"],
                cwd=str(chrome_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )

            wait_for_chrome_session_state(
                chrome_dir,
                env=env,
                require_browser_ready=True,
            )
            assert launch_a.poll() is None or launch_b.poll() is None, (
                "at least one concurrent launch hook must own the live browser"
            )

            cdp_url = (chrome_dir / "cdp_url.txt").read_text().strip()
            chrome_pid = int(
                (chrome_runtime_dir(chrome_dir) / "chrome.pid").read_text().strip(),
            )
            os.kill(chrome_pid, 0)
            page_targets_before = {
                target["id"]
                for target in fetch_devtools_targets(cdp_url)
                if target.get("type") == "page" and target.get("id")
            }

            tab_a = subprocess.Popen(
                [
                    str(CHROME_TAB_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-concurrent",
                    "--crawl-id=test-concurrent",
                ],
                cwd=str(chrome_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            tab_b = subprocess.Popen(
                [
                    str(CHROME_TAB_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-concurrent",
                    "--crawl-id=test-concurrent",
                ],
                cwd=str(chrome_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )

            wait_for_chrome_session_state(
                chrome_dir,
                env=env,
                require_target_id=True,
                require_browser_ready=True,
            )

            wait_result = subprocess.run(
                [
                    str(CHROME_WAIT_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-concurrent",
                ],
                cwd=str(chrome_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            assert wait_result.returncode == 0, (
                f"snapshot wait should succeed after concurrent tab setup:\n"
                f"Stdout: {wait_result.stdout}\nStderr: {wait_result.stderr}"
            )

            target_id = (chrome_dir / "target_id.txt").read_text().strip()
            page_targets_after = {
                target["id"]
                for target in fetch_devtools_targets(cdp_url)
                if target.get("type") == "page" and target.get("id")
            }
            assert target_id in page_targets_after
            assert len(page_targets_after - page_targets_before) == 1, (
                f"Concurrent same-dir tab setup should create exactly one new page target: before={page_targets_before} after={page_targets_after}"
            )
            assert any(proc.poll() is None for proc in (launch_a, launch_b))
            assert tab_a.poll() is None and tab_b.poll() is None
            # Both the creator and the reuser gate independently scheduled hooks.
            for tab in (tab_a, tab_b):
                assert tab.stdout and select.select([tab.stdout], [], [], 10)[0]
                ready = json.loads(tab.stdout.readline())
                assert (ready["type"], ready["status"]) == ("Process", "ready")
        finally:
            for proc in (tab_a, tab_b, launch_a, launch_b):
                if proc is None:
                    continue
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)


def test_tab_teardown_preserves_completed_navigation_result(chrome_test_url):
    with tempfile.TemporaryDirectory() as tmpdir:
        shared_dir = Path(tmpdir) / "shared"
        chrome_dir = shared_dir / "chrome"
        chrome_dir.mkdir(parents=True)
        env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(shared_dir),
            SNAP_DIR=str(shared_dir),
            CHROME_HEADLESS="true",
        )
        chrome_launch_process = None
        tab_process = None
        navigation_state = {
            "url": chrome_test_url,
            "finalUrl": chrome_test_url,
            "status": 200,
        }
        navigation_file = chrome_dir / "navigation.json"
        try:
            chrome_launch_process, _cdp_url = launch_chromium_session(
                env=env,
                chrome_dir=chrome_dir,
                crawl_id="test-navigation-ownership",
            )
            tab_process = launch_snapshot_tab(
                snapshot_chrome_dir=chrome_dir,
                tab_env=env,
                test_url=chrome_test_url,
                snapshot_id="snap-navigation-ownership",
                crawl_id="test-navigation-ownership",
            )
            navigation_file.write_text(json.dumps(navigation_state))

            tab_process.send_signal(signal.SIGTERM)
            tab_process.wait(timeout=10)
            tab_process = None

            assert json.loads(navigation_file.read_text()) == navigation_state
            assert not (chrome_dir / "target_id.txt").exists()
            assert not (chrome_dir / "url.txt").exists()
        finally:
            for proc in (tab_process, chrome_launch_process):
                if proc is None:
                    continue
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)


@pytest.mark.parametrize(
    "navigate",
    [False, True],
    ids=["before-navigation", "after-navigation"],
)
def test_renderer_crash_invalidates_owned_target_before_later_hooks(tmp_path, navigate):
    """A crashed renderer must not leave later hooks attaching to a dead page."""
    with chrome_session(
        tmp_path,
        test_url="https://archivebox.io/tests/",
        navigate=navigate,
    ) as (
        _,
        chrome_pid,
        chrome_dir,
        env,
    ):
        script = r"""
const fs = require('fs');
const path = require('path');
const assert = require('node:assert/strict');
const utils = require(process.argv[1]);
(async () => {
  const dir = process.argv[2];
  const navigationFile = path.join(dir, 'navigation.json');
  const navigationBefore = fs.existsSync(navigationFile) ? fs.readFileSync(navigationFile, 'utf8') : null;
  const {browser, page, targetId} = await utils.connectToPage({chromeSessionDir: dir});
  const other = await browser.newPage();
  const otherTargetId = utils.getTargetIdFromPage(other);
  try {
    const destroyed = new Promise(resolve => browser.on('targetdestroyed', target => {
      if (utils.getTargetIdFromTarget(target) === targetId) resolve();
    }));
    const crashed = new Promise(resolve => page.once('error', resolve));
    const session = await page.createCDPSession();
    session.send('Page.crash').catch(() => {});
    const error = await crashed;
    assert.match(error.message, /crash/i);
    const deadline = Date.now() + 5000;
    while (fs.existsSync(path.join(dir, 'target_id.txt')) && Date.now() < deadline)
      await new Promise(resolve => setTimeout(resolve, 50));
    assert.equal(fs.existsSync(path.join(dir, 'target_id.txt')), false, 'crashed target marker remains');
    assert.equal(fs.existsSync(path.join(dir, 'url.txt')), false);
    const started = Date.now();
    await assert.rejects(utils.connectToPage({chromeSessionDir: dir, timeoutMs: 60000}), /No target_id.txt/);
    assert.ok(Date.now() - started < 1000, 'missing target must fail before connecting');
    if (navigationBefore !== null) {
      assert.equal(fs.readFileSync(navigationFile, 'utf8'), navigationBefore, 'completed navigation changed');
    } else {
      const outcome = JSON.parse(fs.readFileSync(navigationFile, 'utf8'));
      assert.equal(outcome.targetId, targetId);
      assert.match(outcome.error, /renderer crashed/);
      const waiting = Date.now();
      await assert.rejects(utils.waitForNavigationComplete(dir, 60000), /renderer crashed/);
      assert.ok(Date.now() - waiting < 1000, 'navigation waiter ignored terminal crash');
    }
    await destroyed;
    const {targetInfos} = await utils.sendBrowserCommand(browser, 'Target.getTargets');
    assert.ok(targetInfos.some(target => target.targetId === otherTargetId), 'unrelated tab was closed');
    console.log('renderer crash invalidated only its owned target');
  } finally {
    await utils.sendBrowserCommand(browser, 'Target.closeTarget', {targetId}).catch(() => {});
    await other.close();
    await browser.disconnect();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
        result = subprocess.run(
            [env["NODE_BINARY"], "-e", script, str(CHROME_UTILS), str(chrome_dir)],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr
        assert "renderer crash invalidated only its owned target" in result.stdout
        assert is_pid_alive(chrome_pid), "renderer failure killed the shared browser"
        box_hook = CHROME_UTILS.parent.parent / "box" / "on_Snapshot__53_box.js"
        # A Box share URL keeps the provider from ruling itself out via
        # navigation.json, so it must attach to the crashed snapshot target.
        followup = subprocess.run(
            [str(box_hook), "--url=https://app.box.com/s/renderer-crash"],
            cwd=chrome_dir.parent,
            env={**env, "BOX_ENABLED": "true"},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert followup.returncode == 1, followup.stderr
        record = parse_jsonl_output(followup.stdout)
        assert record and record["status"] == "failed", followup.stdout
        assert "No target_id.txt" in record["output_str"]


@pytest.mark.parametrize("ending", ["crash", "closed", "cleanup"])
def test_snapshot_target_loss_preserves_failed_daemon_exit(tmp_path, ending):
    """Early readiness must not turn a subsequently lost target into success."""
    with chrome_session(
        tmp_path / "crawl-session",
        test_url="https://example.com/",
        navigate=False,
    ) as (
        _,
        chrome_pid,
        other_dir,
        env,
    ):
        other_target = (other_dir / "target_id.txt").read_text().strip()
        chrome_dir = tmp_path / "owned/chrome"
        chrome_dir.mkdir(parents=True)
        failure_dir = tmp_path / "failure"
        tab_env = env | {
            "SNAP_DIR": str(chrome_dir.parent),
            "SCREENSHOT_FAILURE_DIR": str(failure_dir),
        }
        daemon = launch_snapshot_tab(
            snapshot_chrome_dir=chrome_dir,
            tab_env=tab_env,
            test_url="https://example.com/",
            snapshot_id="owned-target",
            crawl_id="test-crawl",
        )
        try:
            stdout_path = chrome_dir / "chrome_tab.stdout.log"
            deadline = time.monotonic() + 5
            records = []
            while time.monotonic() < deadline:
                records = parse_jsonl_records(stdout_path.read_text())
                if len(records) >= 2:
                    break
                time.sleep(0.05)
            assert len(records) == 2
            assert records[0] == {
                "type": "Process",
                "status": "ready",
                "output_str": "[+] Chrome tab ready",
            }
            assert records[1]["type"] == "ArchiveResult"
            assert records[1]["status"] == "succeeded"
            initial_stdout = stdout_path.read_bytes()
            observed_after = time.monotonic_ns()
            result = None
            if ending != "cleanup":
                script = r"""
const fs = require('fs');
const path = require('path');
const assert = require('node:assert/strict');
const utils = require(process.argv[1]);
const started = performance.now();
const mark = (phase) => {
  if (process.argv[3] === 'crash')
    fs.writeSync(2, `chrome crash fixture: ${phase} ${Math.round(performance.now() - started)}ms\n`);
};
(async () => {
  mark('attaching_owned');
  const dir = process.argv[2];
  const {browser, page, targetId} = await utils.connectToPage({chromeSessionDir: dir});
  mark('attached_owned');
  try {
    if (process.argv[3] === 'crash') {
      // A separate context guarantees the unrelated crash has its own renderer.
      // Its event must not appear in the owned snapshot daemon's diagnostics.
      const context = await browser.createBrowserContext();
      mark('created_unrelated_context');
      const unrelated = await context.newPage();
      mark('created_unrelated_page');
      const unrelatedCrashed = new Promise(resolve => unrelated.once('error', error => {
        mark('unrelated_page_error');
        resolve(error);
      }));
      const unrelatedSession = await unrelated.createCDPSession();
      mark('sending_unrelated_crash');
      unrelatedSession.send('Page.crash').catch(() => {});
      assert.match((await unrelatedCrashed).message, /crash/i);
      await context.close();
      mark('closed_unrelated_context');
      assert.equal(page.isClosed(), false);
      const nativeCrash = new Promise(resolve => {
        utils.getBrowserConnection(browser).on('Target.targetCrashed', event => {
          if (event.targetId !== targetId) return;
          mark('owned_native_crash');
          resolve({status: event.status, errorCode: event.errorCode});
        });
      });
      const crashed = new Promise(resolve => page.once('error', error => {
        mark('owned_page_error');
        resolve(error);
      }));
      const session = await page.createCDPSession();
      mark('sending_owned_crash');
      session.send('Page.crash').catch(() => {});
      assert.match((await crashed).message, /crash/i);
      console.log(JSON.stringify(await nativeCrash));
    } else {
      await utils.sendBrowserCommand(browser, 'Target.closeTarget', {targetId});
    }
    mark('waiting_for_owned_marker');
    const deadline = Date.now() + 5000;
    while (fs.existsSync(path.join(dir, 'target_id.txt')) && Date.now() < deadline)
      await new Promise(resolve => setTimeout(resolve, 50));
    assert.equal(fs.existsSync(path.join(dir, 'target_id.txt')), false);
    mark('owned_marker_removed');
  } finally {
    mark('disconnecting');
    await browser.disconnect();
  }
  mark('disconnected');
})().catch(error => {console.error(error); process.exitCode = 1;});
"""
                try:
                    result = subprocess.run(
                        [
                            env["NODE_BINARY"],
                            "-e",
                            script,
                            str(CHROME_UTILS),
                            str(chrome_dir),
                            ending,
                        ],
                        env=tab_env,
                        capture_output=True,
                        text=True,
                        timeout=20,
                    )
                except subprocess.TimeoutExpired as error:
                    # subprocess captures timeout stderr as bytes even with text=True.
                    phases = [
                        line
                        for line in (error.stderr or b"")
                        .decode("utf-8", "replace")
                        .splitlines()
                        if re.fullmatch(
                            r"chrome crash fixture: [a-z_]{1,32} [0-9]{1,6}ms",
                            line,
                        )
                    ]
                    if phases:
                        error.add_note("\n".join(phases[-16:]))
                    raise
                assert result.returncode == 0, result.stderr
            daemon.send_signal(signal.SIGTERM)
            daemon.communicate(timeout=10)
            stderr = (chrome_dir / "chrome_tab.stderr.log").read_text()
            observed_before = time.monotonic_ns()
            timeline = re.findall(
                r"^\[timeline\] event=(chrome_target_crash|chrome_target_marker_removed) monotonic_ns=(\d+)$",
                stderr,
                re.MULTILINE,
            )
            if ending == "crash" and sys.platform == "linux":
                assert sorted(event for event, _ in timeline) == [
                    "chrome_target_crash",
                    "chrome_target_marker_removed",
                ], stderr
                # These markers are sampled by separate CDP callbacks. Retain
                # the daemon's observed order without assuming Chrome delivers
                # Target.targetCrashed before the page error on every session.
                stamps = [int(stamp) for _, stamp in timeline]
                assert stamps == sorted(stamps), stderr
                assert all(
                    observed_after <= stamp <= observed_before for stamp in stamps
                ), stderr
            else:
                assert not timeline, stderr
            assert not failure_dir.exists()
            assert str(failure_dir) not in stderr
            crash_diagnostics = [
                line
                for line in stderr.splitlines()
                if line.startswith("[chrome] target_crash ")
            ]
            if ending == "crash":
                assert "crashed" in stderr
                assert len(crash_diagnostics) == 1, stderr
                assert re.fullmatch(
                    r"\[chrome\] target_crash status=[a-z_-]+ error_code=-?\d+",
                    crash_diagnostics[0],
                )
                assert "http" not in crash_diagnostics[0]
                assert result is not None
                native = json.loads(result.stdout)
                assert native["status"] == "crashed"
                assert isinstance(native["errorCode"], int)
                assert (
                    crash_diagnostics[0]
                    == f"[chrome] target_crash status=crashed error_code={native['errorCode']}"
                )
            else:
                assert not crash_diagnostics, stderr
            if ending == "closed":
                assert "closed unexpectedly" in stderr
            elif ending == "cleanup":
                assert "crashed" not in stderr and "closed unexpectedly" not in stderr
            assert daemon.returncode == (0 if ending == "cleanup" else 1), stderr
            assert stdout_path.read_bytes() == initial_stdout, (
                "readiness protocol changed"
            )
            assert not (chrome_dir / "target_id.txt").exists()
            assert not (chrome_dir / "url.txt").exists()
            assert is_pid_alive(chrome_pid)
            cdp_url = (other_dir / "cdp_url.txt").read_text().strip()
            assert other_target in {
                target["id"] for target in fetch_devtools_targets(cdp_url)
            }
        finally:
            if daemon.poll() is None:
                daemon.send_signal(signal.SIGTERM)
                daemon.wait(timeout=10)
            for attr in ("_stdout_handle", "_stderr_handle"):
                getattr(daemon, attr).close()


def test_target_crash_mid_navigation_recovers_with_fresh_tab(
    chrome_test_urls,
    httpserver,
):
    """If the canonical target disappears mid-run, navigation should fail clearly and the next tab setup should recreate it."""
    navigation_started = threading.Event()
    navigation_release = threading.Event()

    def blocked_navigation(_request):
        navigation_started.set()
        if not navigation_release.wait(timeout=30):
            return Response("navigation release was not signaled", status=500)
        return Response("<html><body>target crash</body></html>")

    httpserver.expect_oneshot_request("/target-crash").respond_with_handler(
        blocked_navigation,
    )
    crash_url = httpserver.url_for("/target-crash")

    with tempfile.TemporaryDirectory() as tmpdir:
        shared_dir = Path(tmpdir) / "shared"
        shared_dir.mkdir()
        chrome_dir = shared_dir / "chrome"
        chrome_dir.mkdir()
        env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(shared_dir),
            SNAP_DIR=str(shared_dir),
            CHROME_HEADLESS="true",
            CHROME_WAIT_FOR="load",
        )

        chrome_launch_process = None
        tab_process = None
        replacement_tab_process = None
        navigate_process = None
        try:
            chrome_launch_process, cdp_url = launch_chromium_session(
                env=env,
                chrome_dir=chrome_dir,
                crawl_id="test-target-crash",
            )
            tab_process = launch_snapshot_tab(
                snapshot_chrome_dir=chrome_dir,
                tab_env=env,
                test_url=crash_url,
                snapshot_id="snap-target-crash",
                crawl_id="test-target-crash",
            )
            target_before = (chrome_dir / "target_id.txt").read_text().strip()

            navigate_process = subprocess.Popen(
                [
                    str(CHROME_NAVIGATE_HOOK),
                    f"--url={crash_url}",
                    "--snapshot-id=snap-target-crash",
                ],
                cwd=str(chrome_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env | {"CHROME_PAGELOAD_TIMEOUT": "15"},
            )
            assert navigation_started.wait(timeout=30), (
                "navigation hook did not request the blocking test page"
            )
            try:
                close_target_and_wait_destroyed(cdp_url, target_before, env)
            finally:
                navigation_release.set()
            remaining_targets = {
                target["id"]
                for target in fetch_devtools_targets(cdp_url)
                if target.get("type") == "page" and target.get("id")
            }
            assert target_before not in remaining_targets
            stdout, stderr = navigate_process.communicate(timeout=30)
            assert navigate_process.returncode != 0, (
                "navigate should fail if the canonical target is closed mid-run"
            )
            nav_data = json.loads((chrome_dir / "navigation.json").read_text())
            assert "error" in nav_data, nav_data
            assert (
                "Target" in nav_data["error"]
                or "closed" in nav_data["error"]
                or "detached" in nav_data["error"]
            ), nav_data
            assert not nav_data.get("finalUrl")

            replacement_url = chrome_test_urls["base_url"]
            replacement_tab_process = launch_snapshot_tab(
                snapshot_chrome_dir=chrome_dir,
                tab_env=env,
                test_url=replacement_url,
                snapshot_id="snap-target-crash",
                crawl_id="test-target-crash",
            )
            replacement_target = (chrome_dir / "target_id.txt").read_text().strip()
            assert replacement_target != target_before

            tab_process.send_signal(signal.SIGTERM)
            tab_process.wait(timeout=10)
            tab_process = None
            assert (
                chrome_dir / "target_id.txt"
            ).read_text().strip() == replacement_target
            assert replacement_target in {
                target["id"]
                for target in fetch_devtools_targets(cdp_url)
                if target.get("type") == "page" and target.get("id")
            }

            wait_result = subprocess.run(
                [
                    str(CHROME_WAIT_HOOK),
                    f"--url={replacement_url}",
                    "--snapshot-id=snap-target-crash",
                ],
                cwd=str(chrome_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            assert wait_result.returncode == 0, (
                f"snapshot wait should recover after replacing dead target:\n"
                f"Stdout: {wait_result.stdout}\nStderr: {wait_result.stderr}"
            )
        finally:
            navigation_release.set()
            for proc in (
                navigate_process,
                replacement_tab_process,
                tab_process,
                chrome_launch_process,
            ):
                if proc is None:
                    continue
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)


def test_published_target_is_resolvable_from_fresh_cdp_connections(chrome_test_url):
    """Fresh CDP clients must resolve and capture the published target before navigation."""
    with tempfile.TemporaryDirectory() as tmpdir:
        shared_dir = Path(tmpdir) / "shared"
        shared_dir.mkdir()
        chrome_dir = shared_dir / "chrome"
        chrome_dir.mkdir()
        env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(shared_dir),
            SNAP_DIR=str(shared_dir),
            TMP_DIR=str(Path(tmpdir) / "runtime"),
            CHROME_HEADLESS="true",
        )

        chrome_launch_process = None
        tab_process = None
        screencast_process = None
        try:
            chrome_launch_process, cdp_url = launch_chromium_session(
                env=env,
                chrome_dir=chrome_dir,
                crawl_id="test-fresh-target-resolve",
                timeout=60,
            )
            crawl_screencast_hook = (
                CHROME_UTILS.parent.parent
                / "chrome_screencast"
                / "on_CrawlSetup__90_chrome_screencast.daemon.bg.js"
            )
            crawl_screencast_result = subprocess.run(
                [str(crawl_screencast_hook), f"--url={chrome_test_url}"],
                cwd=str(shared_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            assert crawl_screencast_result.returncode == 0, (
                crawl_screencast_result.stderr
            )
            # WHY: mutable live frames stay off archive storage; only retained
            # frames become durable outputs when the hook stops.
            latest_frame = (
                Path(env["TMP_DIR"])
                / "chrome_screencast"
                / hashlib.sha256(env["SNAP_DIR"].encode()).hexdigest()
                / "latest.jpg"
            )
            assert not latest_frame.exists()

            tab_process = launch_snapshot_tab(
                snapshot_chrome_dir=chrome_dir,
                tab_env=env,
                test_url=chrome_test_url,
                snapshot_id="snap-fresh-target-resolve",
                crawl_id="test-fresh-target-resolve",
            )
            target_id = (chrome_dir / "target_id.txt").read_text().strip()
            raw_targets = fetch_devtools_targets(cdp_url)
            assert any(target.get("id") == target_id for target in raw_targets)

            screencast_hook = (
                CHROME_UTILS.parent.parent
                / "chrome_screencast"
                / "on_Snapshot__02_chrome_screencast.daemon.bg.js"
            )
            screencast_process = subprocess.Popen(
                [str(screencast_hook), f"--url={chrome_test_url}"],
                cwd=str(shared_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env | {"CHROME_SCREENCAST_KEEP": "1"},
            )
            screencast_start = time.monotonic()
            assert screencast_process.stdout is not None
            assert json.loads(screencast_process.stdout.readline()) == {
                "type": "Process",
                "status": "ready",
                "output_str": "chrome screencast attached",
            }
            assert time.monotonic() - screencast_start < 10
            assert screencast_process.stderr is not None
            frame_deadline = time.monotonic() + 10
            while time.monotonic() < frame_deadline and not latest_frame.is_file():
                assert screencast_process.poll() is None, (
                    "screencast exited before capturing the published target: "
                    f"{screencast_process.stderr.read()}"
                )
                time.sleep(0.1)
            assert latest_frame.is_file(), (
                "snapshot screencast did not capture its target"
            )
            assert not (shared_dir / "chrome_screencast" / "latest.jpg").exists()
            initial_frame = latest_frame.read_bytes()
            assert initial_frame.startswith(b"\xff\xd8\xff")
            initial_frame_mtime = latest_frame.stat().st_mtime_ns

            navigate_result = subprocess.run(
                [
                    str(CHROME_NAVIGATE_HOOK),
                    f"--url={chrome_test_url}",
                    "--snapshot-id=snap-fresh-target-resolve",
                ],
                cwd=str(chrome_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            assert navigate_result.returncode == 0, (
                "published target navigation failed:\n"
                f"Stdout: {navigate_result.stdout}\nStderr: {navigate_result.stderr}"
            )

            next_frame_deadline = time.monotonic() + 10
            while time.monotonic() < next_frame_deadline and (
                latest_frame.stat().st_mtime_ns <= initial_frame_mtime
                or latest_frame.read_bytes() == initial_frame
            ):
                time.sleep(0.1)
            assert latest_frame.stat().st_mtime_ns > initial_frame_mtime, (
                "screencast stopped updating after target navigation"
            )
            assert latest_frame.read_bytes() != initial_frame, (
                "screencast rewrote the initial frame without publishing the navigated page"
            )

            script = f"""
const chromeUtils = require({json.dumps(str(CHROME_UTILS))});
const chromeSessionDir = process.argv[1];
const expectedTargetId = process.argv[2];

(async () => {{
  const puppeteer = chromeUtils.resolvePuppeteerModule();
  const results = await Promise.all(Array.from({{ length: 4 }}, async () => {{
    const connection = await chromeUtils.connectToPage({{
      chromeSessionDir,
      timeoutMs: 5000,
      requireTargetId: true,
      puppeteer,
    }});
    try {{
      const actualTargetId = chromeUtils.getTargetIdFromPage(connection.page);
      await connection.page.title();
      return actualTargetId;
    }} finally {{
      connection.browser.disconnect();
    }}
  }}));
  if (!results.every((targetId) => targetId === expectedTargetId)) {{
    throw new Error(`resolved unexpected targets: ${{JSON.stringify(results)}} expected=${{expectedTargetId}}`);
  }}
  console.log(JSON.stringify(results));
}})().catch((error) => {{
  console.error(error && error.stack || error);
  process.exit(1);
}});
"""
            result = subprocess.run(
                [env["NODE_BINARY"], "-e", script, str(chrome_dir), target_id],
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            assert result.returncode == 0, (
                f"fresh CDP clients should resolve the published target:\n"
                f"Stdout: {result.stdout}\nStderr: {result.stderr}"
            )
        finally:
            for proc in (screencast_process, tab_process, chrome_launch_process):
                if proc is None:
                    continue
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)


def test_popup_focus_theft_keeps_followup_hooks_on_canonical_target(chrome_test_urls):
    """Popup windows stealing focus must not move follow-up hooks off the canonical snapshot target."""
    with tempfile.TemporaryDirectory() as tmpdir:
        shared_dir = Path(tmpdir) / "shared"
        shared_dir.mkdir()
        chrome_dir = shared_dir / "chrome"
        chrome_dir.mkdir()
        env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(shared_dir),
            SNAP_DIR=str(shared_dir),
            CHROME_HEADLESS="true",
            CHROME_WAIT_FOR="load",
        )

        chrome_launch_process = None
        tab_process = None
        try:
            chrome_launch_process = subprocess.Popen(
                [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-popup-focus"],
                cwd=str(chrome_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            wait_for_chrome_session_state(
                chrome_dir,
                env=env,
                require_browser_ready=True,
            )
            assert chrome_launch_process.poll() is None, "Chrome launch exited early"

            cdp_url = (chrome_dir / "cdp_url.txt").read_text().strip()
            tab_process = launch_snapshot_tab(
                snapshot_chrome_dir=chrome_dir,
                tab_env=env,
                test_url=chrome_test_urls["popup_parent_url"],
                snapshot_id="snap-popup-focus",
                crawl_id="test-popup-focus",
            )
            navigate = subprocess.run(
                [
                    str(CHROME_NAVIGATE_HOOK),
                    f"--url={chrome_test_urls['popup_parent_url']}",
                    "--snapshot-id=snap-popup-focus",
                ],
                cwd=str(chrome_dir),
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
            assert navigate.returncode == 0, (
                f"navigate should succeed on popup page:\nStdout: {navigate.stdout}\nStderr: {navigate.stderr}"
            )
            popup_target_info = create_target_via_cdp(
                cdp_url,
                chrome_test_urls["popup_child_url"],
            )

            target_id = (chrome_dir / "target_id.txt").read_text().strip()
            targets = fetch_devtools_targets(cdp_url)
            canonical_target = next(
                (target for target in targets if target.get("id") == target_id),
                None,
            )
            popup_target = next(
                (
                    target
                    for target in targets
                    if target.get("id") == popup_target_info.get("id")
                ),
                None,
            )
            assert canonical_target is not None, targets
            assert canonical_target.get("url", "").rstrip("/") == chrome_test_urls[
                "popup_parent_url"
            ].rstrip("/")
            assert popup_target is not None, targets

            probed_page = _probe_current_snapshot_page(chrome_dir, env)
            assert probed_page["title"] == "Popup Parent", probed_page
            assert probed_page["url"].rstrip("/") == chrome_test_urls[
                "popup_parent_url"
            ].rstrip("/"), probed_page
        finally:
            for proc in (tab_process, chrome_launch_process):
                if proc is None:
                    continue
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=10)


def test_multiple_snapshots_share_chrome(chrome_test_urls):
    """Integration test: Multiple snapshots share one Chrome instance."""
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir()
        chrome_dir = crawl_dir / "chrome"
        chrome_dir.mkdir()

        launch_env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            CHROME_HEADLESS="true",
        )
        chrome_launch_process = None
        try:
            chrome_launch_process, crawl_cdp_url = launch_chromium_session(
                launch_env,
                chrome_dir,
                "test-multi-crawl",
            )
            chrome_pid = int(
                (chrome_runtime_dir(chrome_dir) / "chrome.pid").read_text().strip(),
            )

            # Create multiple snapshots that share this Chrome
            snapshot_dirs = []
            target_ids = []

            for snap_num in range(3):
                snapshot_dir = Path(tmpdir) / f"snapshot{snap_num}"
                snapshot_dir.mkdir()
                snapshot_chrome_dir = snapshot_dir / "chrome"
                snapshot_chrome_dir.mkdir()
                snapshot_dirs.append(snapshot_chrome_dir)

                # Create tab for this snapshot
                tab_url = f"{chrome_test_urls['origin']}/snapshot-{snap_num}"
                tab_env = _isolated_test_env(
                    tmpdir,
                    CRAWL_DIR=str(crawl_dir),
                    SNAP_DIR=str(snapshot_dir),
                    CHROME_HEADLESS="true",
                )
                tab_process = launch_snapshot_tab(
                    snapshot_chrome_dir=snapshot_chrome_dir,
                    tab_env=tab_env,
                    test_url=tab_url,
                    snapshot_id=f"snap-{snap_num}",
                    crawl_id="test-multi-crawl",
                )

                # Verify each snapshot has its own target_id but same Chrome PID
                assert (snapshot_chrome_dir / "target_id.txt").exists()
                assert (snapshot_chrome_dir / "cdp_url.txt").exists()
                assert (chrome_runtime_dir(snapshot_chrome_dir) / "chrome.pid").exists()

                target_id = (snapshot_chrome_dir / "target_id.txt").read_text().strip()
                snapshot_cdp_url = (
                    (snapshot_chrome_dir / "cdp_url.txt").read_text().strip()
                )
                snapshot_pid = int(
                    (chrome_runtime_dir(snapshot_chrome_dir) / "chrome.pid")
                    .read_text()
                    .strip(),
                )

                target_ids.append(target_id)

                # All snapshots should share same Chrome
                assert snapshot_pid == chrome_pid, (
                    f"Snapshot {snap_num} should use crawl Chrome PID"
                )
                assert snapshot_cdp_url == crawl_cdp_url, (
                    f"Snapshot {snap_num} should use crawl CDP URL"
                )
                tab_process.send_signal(signal.SIGTERM)
                tab_process.wait(timeout=10)

            # All target IDs should be unique (different tabs)
            assert len(set(target_ids)) == 3, (
                f"All snapshots should have unique tabs: {target_ids}"
            )

            # Chrome should still be running with all 3 tabs
            try:
                os.kill(chrome_pid, 0)
            except OSError:
                raise AssertionError(
                    "Chrome should still be running after creating 3 tabs",
                )
        finally:
            if chrome_launch_process is not None:
                _cleanup_launch_process(chrome_launch_process, chrome_dir)


def test_chrome_cleanup_on_crawl_end():
    """Integration test: Chrome cleanup at end of crawl."""
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir()
        chrome_dir = crawl_dir / "chrome"
        chrome_dir.mkdir()

        launch_env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            CHROME_HEADLESS="true",
        )
        # Launch Chrome in background
        chrome_launch_process = subprocess.Popen(
            [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-crawl-end"],
            cwd=str(chrome_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=launch_env,
        )

        wait_for_chrome_session_state(
            chrome_dir,
            env=launch_env,
            require_browser_ready=True,
        )
        assert chrome_launch_process.poll() is None, "Chrome launch exited early"

        # Verify Chrome is running
        assert (chrome_runtime_dir(chrome_dir) / "chrome.pid").exists(), (
            "Chrome PID file should exist"
        )
        chrome_pid = int(
            (chrome_runtime_dir(chrome_dir) / "chrome.pid").read_text().strip(),
        )

        try:
            os.kill(chrome_pid, 0)
        except OSError:
            raise AssertionError("Chrome should be running")

        # Send SIGTERM to chrome launch process
        chrome_launch_process.send_signal(signal.SIGTERM)
        stdout, stderr = chrome_launch_process.communicate(timeout=15)

        assert chrome_launch_process.returncode == 0, stderr
        # Crawl setup emits only readiness on stdout. Cleanup reports its
        # outcome on stderr so the runner never sees a second hook record.
        [ready] = parse_jsonl_records(stdout)
        assert (ready["type"], ready["status"]) == ("Process", "ready")
        assert ready["output_str"].endswith(" session started")
        assert "exited successfully" in stderr
        assert not is_pid_alive(chrome_pid), "Chrome should be killed after SIGTERM"

        assert not (chrome_runtime_dir(chrome_dir) / "chrome.pid").exists(), (
            "chrome.pid should be removed during Chrome cleanup"
        )
        assert not (chrome_dir / "cdp_url.txt").exists(), (
            "cdp_url.txt should be removed during Chrome cleanup"
        )


@pytest.mark.parametrize(
    ("isolation", "launch_hook"),
    [
        pytest.param("crawl", CHROME_LAUNCH_HOOK, id="crawl"),
        pytest.param("snapshot", CHROME_SNAPSHOT_LAUNCH_HOOK, id="snapshot"),
    ],
)
def test_chrome_cleanup_during_launch_uses_persisted_session_state(
    chrome_test_url,
    isolation,
    launch_hook,
):
    """SIGTERM after chrome.pid publication must stop the in-progress browser.

    WHY: daemon stdout is the executor's readiness boundary. Publishing it at
    process spawn lets the executor start consumers or request cleanup while
    extension loading is still using CDP, which closes their targets mid-setup.
    An interrupted launch may persist enough private state to clean itself up,
    but it must never advertise that incomplete session as ready.
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        snapshot_dir = Path(tmpdir) / "snapshot"
        chrome_dir = (
            crawl_dir / "chrome" if isolation == "crawl" else snapshot_dir / "chrome"
        )
        chrome_dir.mkdir(parents=True)
        launch_env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            SNAP_DIR=str(snapshot_dir),
            CHROME_HEADLESS="true",
            CHROME_ISOLATION=isolation,
        )
        extensions_dir = Path(get_extensions_dir(env=launch_env))
        _install_test_extension(extensions_dir, launch_env)
        launch_env["CHROMEWEBSTORE_EXTENSIONS_DIR"] = str(extensions_dir)

        stdout_handle = (chrome_dir / "early_cleanup.stdout.log").open(
            "w+",
            encoding="utf-8",
        )
        launch_process = subprocess.Popen(
            [
                str(launch_hook),
                f"--url={chrome_test_url}",
                "--snapshot-id=snap-early-cleanup",
                "--crawl-id=test-early-cleanup",
            ],
            cwd=str(chrome_dir),
            stdout=stdout_handle,
            stderr=subprocess.PIPE,
            text=True,
            env=launch_env,
        )
        stderr_stream = launch_process.stderr
        assert stderr_stream is not None
        launch_boundary = threading.Event()
        stderr_lines: list[str] = []

        def collect_stderr() -> None:
            try:
                for line in stderr_stream:
                    stderr_lines.append(line)
                    if "[*] Waiting for debug port " in line:
                        launch_boundary.set()
            finally:
                launch_boundary.set()

        stderr_thread = threading.Thread(target=collect_stderr, daemon=True)
        stderr_thread.start()
        chrome_pid = None
        try:
            assert launch_boundary.wait(timeout=30), (
                "Chrome launch did not reach its post-spawn debug-port boundary"
            )
            stderr = "".join(stderr_lines)
            assert "[*] Waiting for debug port " in stderr, stderr
            chrome_pid = int(
                (chrome_runtime_dir(chrome_dir) / "chrome.pid").read_text().strip(),
            )
            assert is_pid_alive(chrome_pid)

            launch_process.send_signal(signal.SIGTERM)
            launch_process.wait(timeout=15)
            stderr_thread.join(timeout=5)
            assert not stderr_thread.is_alive()
            stdout_handle.flush()
            stdout = (chrome_dir / "early_cleanup.stdout.log").read_text()
            stderr = "".join(stderr_lines)

            assert launch_process.returncode == 0, (
                f"early cleanup failed:\nstdout:\n{stdout}\nstderr:\n{stderr}"
            )
            assert "Cleaning up in-progress local Chrome from persisted state" in stderr
            assert "session started" not in stdout
            if isolation == "snapshot":
                assert '"status":"succeeded"' not in stdout
            assert not is_pid_alive(chrome_pid)
            _assert_snapshot_browser_state_cleared(chrome_dir)
        finally:
            if launch_process.poll() is None:
                launch_process.send_signal(signal.SIGTERM)
                launch_process.wait(timeout=15)
            if chrome_pid is not None and is_pid_alive(chrome_pid):
                assert kill_chrome(chrome_pid, str(chrome_dir))
            stderr_stream.close()
            stderr_thread.join(timeout=5)
            stdout_handle.close()


def test_cleanup_recognizes_exited_unreaped_process():
    """An exited child retains a PID until its parent reaps it, but is not alive."""
    env = {**os.environ, **get_test_env()}
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert is_pid_alive(child.pid)
        assert child.stdin is not None
        child.stdin.close()
        # Wait without reaping the child; waitid(WNOWAIT) is unavailable on macOS.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = subprocess.check_output(
                ["ps", "-o", "stat=", "-p", str(child.pid)],
                text=True,
            ).strip()
            if state.startswith("Z"):
                break
            time.sleep(0.01)
        state = subprocess.check_output(
            ["ps", "-o", "stat=", "-p", str(child.pid)],
            text=True,
        ).strip()
        assert state.startswith("Z"), state
        os.kill(child.pid, 0)
        assert not is_pid_alive(child.pid), state
        result = subprocess.run(
            [
                env["NODE_BINARY"],
                "-e",
                "require(process.argv[1]).killChrome(Number(process.argv[2])).then(closed => {console.log(JSON.stringify(closed)); process.exit(closed ? 0 : 1);})",
                str(CHROME_UTILS),
                str(child.pid),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert json.loads(result.stdout) is True
        assert "Sending SIGTERM" not in result.stderr
        assert "SIGKILL" not in result.stderr
    finally:
        if child.stdin and not child.stdin.closed:
            child.stdin.close()
        assert child.wait(timeout=5) == 0


def test_zombie_prevention_hook_killed():
    """Integration test: Chrome is killed even if hook process is SIGKILL'd."""
    with tempfile.TemporaryDirectory() as tmpdir:
        crawl_dir = Path(tmpdir) / "crawl"
        crawl_dir.mkdir()
        chrome_dir = crawl_dir / "chrome"
        chrome_dir.mkdir()

        launch_env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            CHROME_HEADLESS="true",
        )
        # Launch Chrome
        chrome_launch_process = subprocess.Popen(
            [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-zombie"],
            cwd=str(chrome_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=launch_env,
        )

        wait_for_chrome_session_state(
            chrome_dir,
            env=launch_env,
            require_browser_ready=True,
        )
        assert chrome_launch_process.poll() is None, "Chrome launch exited early"

        assert (chrome_runtime_dir(chrome_dir) / "chrome.pid").exists(), (
            "Chrome PID file should exist"
        )

        chrome_pid = int(
            (chrome_runtime_dir(chrome_dir) / "chrome.pid").read_text().strip(),
        )
        hook_pid = (
            chrome_launch_process.pid
        )  # Use the Popen process PID instead of hook.pid file

        # Verify both Chrome and hook are running
        try:
            os.kill(chrome_pid, 0)
            os.kill(hook_pid, 0)
        except OSError:
            raise AssertionError("Both Chrome and hook should be running")

        chrome_children = psutil.Process(chrome_pid).children(recursive=True)

        # Simulate hook getting SIGKILL'd (can't cleanup)
        os.kill(hook_pid, signal.SIGKILL)
        chrome_launch_process.wait(timeout=10)

        # Chrome should still be running (orphaned)
        try:
            os.kill(chrome_pid, 0)
        except OSError:
            raise AssertionError("Chrome should still be running after hook SIGKILL")

        # Simulate Crawl.cleanup() using the shared Chrome cleanup logic.
        assert kill_chrome(chrome_pid, str(chrome_dir)), (
            "shared kill_chrome cleanup should terminate the orphaned browser"
        )

        # An orphan can retain its PID as a zombie until its new parent reaps
        # it. Check that neither the browser nor its descendants can run, rather
        # than depending on the host init process having reaped them already.
        assert not is_pid_alive(chrome_pid)
        assert all(not is_pid_alive(child.pid) for child in chrome_children)
        assert not (chrome_runtime_dir(chrome_dir) / "chrome.pid").exists()


@pytest.mark.parametrize("columns", ["80", "240"])
def test_kill_zombie_chrome_respects_live_crawl_hook_without_heartbeat(columns):
    """A live hook is the passive signal that its Chrome session is still owned."""
    with tempfile.TemporaryDirectory() as tmpdir:
        root_dir = Path(tmpdir)
        crawl_dir = root_dir / "crawl"
        crawl_dir.mkdir()
        chrome_dir = crawl_dir / "chrome"
        chrome_dir.mkdir()

        launch_env = _isolated_test_env(
            tmpdir,
            CRAWL_DIR=str(crawl_dir),
            CHROME_HEADLESS="true",
        )
        chrome_launch_process = subprocess.Popen(
            [str(CHROME_LAUNCH_HOOK), "--crawl-id=test-live-hook"],
            cwd=str(chrome_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=launch_env,
        )

        try:
            wait_for_chrome_session_state(
                chrome_dir,
                env=launch_env,
                require_browser_ready=True,
            )
            assert chrome_launch_process.poll() is None, "Chrome launch exited early"

            assert (chrome_runtime_dir(chrome_dir) / "chrome.pid").exists(), (
                "Chrome PID file should exist"
            )
            chrome_pid = int(
                (chrome_runtime_dir(chrome_dir) / "chrome.pid").read_text().strip(),
            )
            os.kill(chrome_pid, 0)

            returncode, stdout, stderr = _call_chrome_utils(
                "killZombieChrome",
                str(root_dir),
                env=get_test_env() | {"COLUMNS": columns},
            )
            assert returncode == 0, stderr
            assert stdout.strip() == "0", f"{stdout}\n{stderr}"
            os.kill(chrome_pid, 0)
        finally:
            _cleanup_launch_process(chrome_launch_process, chrome_dir)


def test_kill_zombie_chrome_does_not_kill_its_launcher(tmp_path):
    """The executable hook must preserve the abxpkg launcher in its own PID file."""
    crawl_dir = tmp_path / "crawl"
    chrome_dir = crawl_dir / "chrome"
    chrome_dir.mkdir(parents=True)
    hook_path = CHROME_UTILS.parent / "on_CrawlSetup__89_chrome_kill_zombies.js"
    env = _isolated_test_env(
        tmp_path,
        CRAWL_DIR=str(crawl_dir),
        SNAP_DIR=str(crawl_dir / "snapshot"),
        CHROME_USER_DATA_DIR=str(chrome_dir / "profile"),
    )
    process = subprocess.Popen(
        [str(hook_path)],
        cwd=str(chrome_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    pid_file = chrome_dir / (
        "on_CrawlSetup__89_chrome_kill_zombies.js.0123456789abcdef0123456789abcdef.pid"
    )
    pid_file.write_text(str(process.pid))

    stdout, stderr = process.communicate(timeout=30)

    assert process.returncode == 0, stderr
    assert "chrome zombies. cpu usage:" in stderr


def test_zombie_cleanup_does_not_walk_saved_plugin_outputs(tmp_path):
    """Archived files named like runtime PID files remain capture data."""
    env = _isolated_test_env(tmp_path)
    crawl_dir = Path(env["CRAWL_DIR"])
    snap_dir = Path(env["SNAP_DIR"])
    hook_path = CHROME_UTILS.parent / "on_CrawlSetup__89_chrome_kill_zombies.js"
    first = subprocess.Popen(
        [str(hook_path)],
        cwd=crawl_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    stdout, stderr = first.communicate(timeout=30)
    assert first.returncode == 0, stderr
    assert "0 chrome zombies." in stderr
    pid_filename = (
        "on_CrawlSetup__89_chrome_kill_zombies.js.0123456789abcdef0123456789abcdef.pid"
    )
    runtime_pid_file = crawl_dir / "chrome" / pid_filename
    runtime_pid_file.write_text(str(first.pid))
    saved_pid_files = []
    for root in (snap_dir, crawl_dir):
        saved_chrome_dir = root / "wget/example.org/source/chrome"
        saved_chrome_dir.mkdir(parents=True)
        (saved_chrome_dir / "index.html").write_text("<h1>Archived source tree</h1>")
        saved_pid_file = saved_chrome_dir / pid_filename
        saved_pid_file.write_text(str(first.pid))
        saved_pid_files.append(saved_pid_file)

    result = subprocess.run(
        [str(hook_path)],
        cwd=crawl_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "0 chrome zombies." in result.stderr
    assert not runtime_pid_file.exists(), (
        "The exited real hook's runtime PID file is still cleaned"
    )
    for saved_pid_file in saved_pid_files:
        assert saved_pid_file.read_text() == str(first.pid)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def test_extension_cookie_sync_reconciles_removed_domains(tmp_path, chrome_test_url):
    """Real Chrome preserves other domains while synced cookies change and clear."""
    with chrome_session(tmp_path, test_url=chrome_test_url, navigate=False) as (
        _,
        _,
        chrome_dir,
        env,
    ):
        script = r"""
const fs = require('fs');
const assert = require('node:assert/strict');
const utils = require(process.argv[1]);
(async () => {
  const browser = await utils.resolvePuppeteerModule().connect({browserWSEndpoint: fs.readFileSync(process.argv[2], 'utf8').trim()});
  const authFile = process.argv[3];
  const userDataDir = process.argv[4];
  const expires = Math.floor(Date.now() / 1000) + 3600;
  const cookie = (domain, name, value, sameSite = 'lax') => ({domain, name, value, path: '/', expirationDate: expires, sameSite, secure: true, httpOnly: true});
  try {
    await browser.setCookie({domain: 'other.example', name: 'unrelated', value: 'keep', path: '/'});
    const sync = async (cookies) => {
      fs.writeFileSync(authFile, JSON.stringify({SOURCE: 'archivebox-browser-extension', cookies}));
      const session = await utils.ensureChromeSession({outputDir: process.argv[5], cookiesFile: authFile, CHROME_USER_DATA_DIR: userDataDir});
      assert.equal(session.reusedExisting, true);
      // Cookie reconciliation borrows the launch daemon's browser; it must not
      // acquire another persistent connection or take over download policy.
      assert.equal(session.stopPersonaHydration, null);
    };
    await sync([cookie('first.example', 'session', 'old'), cookie('removed.example', 'session', 'remove'), cookie('first.example', 'cross-site', 'allowed', 'no_restriction'), cookie('first.example', 'strict', 'strict', 'strict'), {...cookie('first.example', 'unspecified', 'default', 'unspecified'), expirationDate: null}]);
    let imported = await browser.cookies();
    assert.equal(imported.find(c => c.name === 'session' && c.domain === 'first.example').sameSite, 'Lax');
    assert.equal(imported.find(c => c.name === 'cross-site').sameSite, 'None');
    assert.equal(imported.find(c => c.name === 'strict').sameSite, 'Strict');
    assert.equal(imported.find(c => c.name === 'unspecified').sameSite, undefined);
    assert.equal(imported.find(c => c.name === 'unspecified').session, true);
    assert.equal(imported.find(c => c.name === 'cross-site').expires, expires);
    assert.equal(imported.find(c => c.name === 'cross-site').httpOnly, true);
    assert.equal(imported.find(c => c.name === 'cross-site').secure, true);
    await assert.rejects(sync([cookie('first.example', 'session', 'bad', 'invalid')]), /Invalid cookie sameSite/);
    assert.equal((await browser.cookies()).find(c => c.name === 'session' && c.domain === 'first.example').value, 'old');
    await assert.rejects(sync([{...cookie('first.example', 'session', 'bad'), partitionKey: {topLevelSite: 'https://example.com'}}]), /Partitioned extension cookies/);
    assert.equal((await browser.cookies()).find(c => c.name === 'session' && c.domain === 'first.example').value, 'old');
    await sync([cookie('first.example', 'session', 'new')]);
    let cookies = await browser.cookies();
    assert.equal(cookies.find(c => c.domain === 'first.example').value, 'new');
    assert.equal(cookies.some(c => c.domain === 'removed.example'), false);
    assert.equal(cookies.find(c => c.domain === 'other.example').value, 'keep');
    await sync([]);
    cookies = await browser.cookies();
    assert.equal(cookies.some(c => c.domain === 'first.example'), false);
    assert.equal(cookies.find(c => c.domain === 'other.example').value, 'keep');
    const page = await browser.newPage();
    try {
      const downloads = await utils.captureBrowserDownloads({
        browser, page,
        downloadPath: utils.resolveChromeLaunchOptions().CHROME_DOWNLOADS_DIR,
        timeoutMs: 10000,
        trigger: () => page.evaluate(() => {
          const link = document.createElement('a');
          link.href = URL.createObjectURL(new Blob(['download after cookie sync']));
          link.download = 'after-sync.txt';
          document.body.append(link);
          link.click();
        }),
      });
      assert.equal(downloads.length, 1);
      assert.equal(fs.readFileSync(downloads[0].filePath, 'utf8'), 'download after cookie sync');
    } finally { await page.close(); }
  } finally { browser.disconnect(); }
})().catch(error => { console.error(error); process.exit(1); });
"""
        result = subprocess.run(
            [
                env["NODE_BINARY"],
                "-e",
                script,
                str(CHROME_UTILS),
                str(chrome_dir / "cdp_url.txt"),
                str(tmp_path / "auth.json"),
                str(tmp_path / "personas" / "Default" / "chrome_profile"),
                str(Path(env["CRAWL_DIR"]) / "chrome"),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("color_scheme", ["dark", "light"])
def test_snapshot_uses_synced_color_scheme(tmp_path, color_scheme, chrome_test_url):
    with chrome_session(
        tmp_path,
        test_url=chrome_test_url,
        env_overrides={"BROWSER_COLOR_SCHEME": color_scheme},
    ) as (_, _, chrome_dir, env):
        script = r"""
const assert = require('node:assert/strict');
const utils = require(process.argv[1]);
(async () => {
  const {browser, page} = await utils.connectToPage({chromeSessionDir: process.argv[2], requireTargetId: true});
  try {
    const actual = await page.evaluate(() => matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
    assert.equal(actual, process.argv[3]);
  } finally { browser.disconnect(); }
})().catch(error => { console.error(error); process.exit(1); });
"""
        result = subprocess.run(
            [
                env["NODE_BINARY"],
                "-e",
                script,
                str(CHROME_UTILS),
                str(chrome_dir),
                color_scheme,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("isolation", ["crawl", "snapshot"])
@pytest.mark.parametrize("explicit_seed", [None, 0, 12345])
def test_random_seed_is_opt_in_and_hashed(
    tmp_path,
    httpserver,
    isolation,
    explicit_seed,
):
    """Native entropy keeps document IDs distinct; explicit replay remains available."""
    httpserver.expect_request("/random").respond_with_data(
        "<script>window.samples = Array.from({length: 8}, () => Math.random())</script>",
        content_type="text/html",
    )
    url = httpserver.url_for("/random")
    seeds, samples = [], []
    for index, crawl_name in enumerate(("first", "first")):
        snap_dir = tmp_path / f"snapshot-{index}"
        chrome_dir = snap_dir / "chrome"
        chrome_dir.mkdir(parents=True)
        crawl_dir = tmp_path / crawl_name
        crawl_chrome = crawl_dir / "chrome"
        crawl_chrome.mkdir(parents=True, exist_ok=True)
        env = _isolated_test_env(tmp_path / f"runtime-{index}") | {
            "CRAWL_DIR": str(crawl_dir),
            "SNAP_DIR": str(snap_dir),
            "CHROME_ISOLATION": isolation,
            "CHROME_HEADLESS": "true",
            # Merge unrelated V8 flags without imposing a shared random stream:
            # live pages can use Math.random to allocate server-side client IDs.
            # Explicit seeds obey V8's last-value precedence, including its alias.
            "CHROME_ARGS_EXTRA": json.dumps(
                [
                    "--js-flags=--expose-gc"
                    + (" --random_seed=17" if explicit_seed is not None else ""),
                    "--js-flags=--stack-trace-limit=23"
                    + (
                        f" --random-seed={explicit_seed}"
                        if explicit_seed is not None
                        else ""
                    ),
                ],
            ),
        }
        launch_dir = crawl_chrome if isolation == "crawl" else chrome_dir
        launch_hook = (
            CHROME_LAUNCH_HOOK if isolation == "crawl" else CHROME_SNAPSHOT_LAUNCH_HOOK
        )
        tab_process = None
        with (launch_dir / "launch.stderr.log").open("w+") as stderr:
            launch_process = subprocess.Popen(
                [str(launch_hook)],
                cwd=launch_dir,
                env=env,
                stdout=subprocess.PIPE,
                stderr=stderr,
                text=True,
            )
            try:
                wait_for_chrome_session_state(
                    launch_dir,
                    env=env,
                    timeout_seconds=60,
                    require_browser_ready=True,
                )
                tab_process = launch_snapshot_tab(
                    snapshot_chrome_dir=chrome_dir,
                    tab_env=env,
                    test_url=url,
                    snapshot_id=f"seed-{index}",
                    crawl_id=crawl_name,
                )
                evidence = json.loads((chrome_dir / "random_seed.json").read_text())
                seed = evidence["random_seed"]
                assert seed == explicit_seed
                assert not (crawl_chrome / "crawl_seed.txt").exists()
                assert (
                    json.loads((chrome_dir / "browser.json").read_text())["random_seed"]
                    == seed
                )
                command = (launch_dir / "cmd.sh").read_text()
                if explicit_seed is None:
                    assert "--random-seed" not in command
                else:
                    assert f"--random-seed={seed}" in command
                seeds.append(seed)
                navigation = subprocess.run(
                    [str(CHROME_NAVIGATE_HOOK), f"--url={url}"],
                    cwd=chrome_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                assert navigation.returncode == 0, navigation.stderr
                script = """
const utils = require(process.argv[1]);
(async () => {
  const {browser, page} = await utils.connectToPage({chromeSessionDir: process.argv[2]});
  try {
    console.log(JSON.stringify(await page.evaluate(() => ({
      samples: window.samples, gc: typeof gc, stackLimit: Error.stackTraceLimit,
    }))));
  } finally { await browser.disconnect(); }
})().catch(error => { console.error(error); process.exit(1); });
"""
                probe = subprocess.run(
                    [
                        env["NODE_BINARY"],
                        "-e",
                        script,
                        str(CHROME_UTILS),
                        str(chrome_dir),
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                assert probe.returncode == 0, probe.stderr
                page = json.loads(probe.stdout)
                assert page["gc"] == "function"
                assert page["stackLimit"] == 23
                assert len(page["samples"]) == 8
                samples.append(page["samples"])
                # A second live document is the important collision case: a
                # capture and its export popup must not share generated IDs.
                second_probe = subprocess.run(
                    [
                        env["NODE_BINARY"],
                        "-e",
                        """
const utils = require(process.argv[1]);
(async () => {
  const {browser, page} = await utils.connectToPage({chromeSessionDir: process.argv[2]});
  const second = await page.browserContext().newPage();
  try {
    await second.goto(process.argv[3]);
    console.log(JSON.stringify(await second.evaluate(() => window.samples)));
  } finally { await second.close(); await browser.disconnect(); }
})().catch(error => { console.error(error); process.exit(1); });
""",
                        str(CHROME_UTILS),
                        str(chrome_dir),
                        url,
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                assert second_probe.returncode == 0, second_probe.stderr
                second_samples = json.loads(second_probe.stdout)
                assert len(second_samples) == 8
                if explicit_seed:
                    assert second_samples == page["samples"]
                else:
                    assert second_samples != page["samples"]
            finally:
                if tab_process:
                    tab_process.send_signal(signal.SIGTERM)
                    tab_process.wait(timeout=20)
                kill_chromium_session(launch_process, launch_dir)
        # Hash after daemon cleanup: seed evidence must survive session removal.
        seed_file = chrome_dir / "random_seed.json"
        original = seed_file.read_bytes()
        hashes_hook = (
            CHROME_UTILS.parent.parent / "hashes" / "on_Snapshot__93_hashes.py"
        )
        roots = []
        for payload in (
            original,
            json.dumps({"random_seed": (seed or 0) + 1}).encode(),
        ):
            seed_file.write_bytes(payload)
            result = subprocess.run(
                [str(hashes_hook), f"--url={url}"],
                cwd=snap_dir,
                env=env | {"HASHES_ENABLED": "true"},
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
            manifest = json.loads((snap_dir / "hashes" / "hashes.json").read_text())
            entry = next(
                row
                for row in manifest["files"]
                if row["path"] == "chrome/random_seed.json"
            )
            assert entry["hash"] == hashlib.sha256(payload).hexdigest()
            assert any(
                row["path"].startswith("chrome/") and row != entry
                for row in manifest["files"]
            )
            for row in manifest["files"]:
                assert (
                    hashlib.sha256((snap_dir / row["path"]).read_bytes()).hexdigest()
                    == row["hash"]
                )
            roots.append(manifest["root_hash"])
        assert roots[0] != roots[1]
    assert seeds == [explicit_seed, explicit_seed]
    if explicit_seed:
        assert samples[0] == samples[1]
    else:
        assert samples[0] != samples[1]
