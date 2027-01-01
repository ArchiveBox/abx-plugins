"""
Tests for chrome_test_helpers.py functions.

These tests verify the Python helper functions used across Chrome plugin tests.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    get_plugin_dir,
    parse_jsonl_output,
    parse_jsonl_records,
)
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    chrome_runtime_dir,
    CHROME_UTILS,
    _call_chrome_utils,
    chrome_session,
    get_extensions_dir,
    get_lib_dir,
    get_machine_type,
    get_node_modules_dir,
    get_test_env,
    install_chromium_with_abxpkg,
    resolve_node_with_abxpkg,
    setup_test_env,
)

TEST_URL = "https://archivebox.io/tests/"


def _project_python_command() -> list[str]:
    return [sys.executable]


@pytest.fixture(scope="module")
def real_chromium_binary(ensure_chrome_test_prereqs) -> Path:
    path = Path(str(ensure_chrome_test_prereqs))
    assert path.exists()
    assert _is_supported_browser_path(path)
    return path


def _is_supported_browser_path(path: Path) -> bool:
    env = {**os.environ, **get_test_env()}
    returncode, stdout, _stderr = _call_chrome_utils(
        "isSupportedChromiumBinary",
        str(path),
        env=env,
    )
    return returncode == 0 and stdout.strip().lower() == "true"


def test_post_load_delay_is_shared_by_hooks(
    tmp_path,
    chrome_test_url,
    ensure_chrome_test_prereqs,
):
    with chrome_session(tmp_path, test_url=chrome_test_url, timeout=30) as (
        _,
        _,
        chrome,
        env,
    ):
        script = """
const {waitForNavigationComplete} = require(process.argv[1]);
const assert = require("node:assert/strict");
(async () => {
  const dir = process.argv[2];
  const marker = await waitForNavigationComplete(dir);
  const loaded = Date.parse(marker.timestamp);
  const delay = Date.now() - loaded + 100;
  await waitForNavigationComplete(dir, 30000, delay);
  assert.ok(Date.now() - loaded >= delay - 2, "first hook returned before settling");
  // Once settled, the next hook can consume the same marker without a timer.
  const second = await Promise.race([
    waitForNavigationComplete(dir, 30000, delay - 50),
    new Promise(resolve => setImmediate(() => resolve(null))),
  ]);
  assert.deepEqual(second, marker, "second hook repeated the post-load delay");
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
        result = subprocess.run(
            [env["NODE_BINARY"], "-e", script, str(CHROME_UTILS), str(chrome)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr


def test_get_machine_type():
    """Test get_machine_type() returns valid format."""
    machine_type = get_machine_type()
    assert isinstance(machine_type, str)
    assert "-" in machine_type, "Machine type should be in format: arch-os"
    # Should be one of the expected formats
    assert any(x in machine_type for x in ["arm64", "x86_64"]), (
        "Should contain valid architecture"
    )
    assert any(x in machine_type for x in ["darwin", "linux", "win32"]), (
        "Should contain valid OS"
    )


def test_get_lib_dir_with_env_var(tmp_path: Path):
    """Test get_lib_dir() respects ABXPKG_LIB_DIR env var."""
    custom_lib = tmp_path / "custom_lib"
    custom_lib.mkdir()
    env = os.environ.copy()
    # Only EnvProvider creates env/bin/node. On a clean runner the initial
    # install goes to node/bin, so put that real runtime on the child's PATH.
    node = Path(resolve_node_with_abxpkg(env))
    env["PATH"] = os.pathsep.join((str(node.parent), env["PATH"]))
    env["NODE_BINARY"] = "node"
    env["ABXPKG_LIB_DIR"] = str(custom_lib)
    result = subprocess.run(
        [
            *_project_python_command(),
            "-c",
            "from abx_plugins.plugins.chrome.tests.chrome_test_helpers import get_lib_dir; print(get_lib_dir())",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert Path(result.stdout.strip()) == custom_lib
    assert (custom_lib / "env" / "bin" / "node").is_symlink()
    assert (custom_lib / "env" / "bin" / "node").samefile(node)


def test_get_node_modules_dir_resolves_runtime_env(ensure_chrome_test_prereqs):
    """Test get_node_modules_dir() uses the provider-built Chrome hook env."""
    nm_dir = get_node_modules_dir()
    assert nm_dir.is_dir()
    assert nm_dir.name == "node_modules"

    returncode, stdout, stderr = _call_chrome_utils(
        "getNodeModulesDir",
        env=get_test_env(),
    )
    assert returncode == 0, stderr
    assert Path(stdout.strip()) == nm_dir


def test_get_extensions_dir_default():
    """Test get_extensions_dir() returns expected path format."""
    ext_dir = get_extensions_dir()
    assert isinstance(ext_dir, str)
    ext_path = Path(ext_dir)
    assert ext_path.is_absolute()
    assert ext_path.name == "extensions"
    assert ext_path.parent.name == "chromewebstore"


def test_get_extensions_dir_ignores_persona_by_default(tmp_path: Path):
    """Test get_extensions_dir() uses the provider-managed ABXPKG_LIB_DIR path by default."""
    personas_dir = tmp_path / "test-personas"
    env = os.environ.copy()
    env.update(
        {
            "ACTIVE_PERSONA": "TestPersona",
            "PERSONAS_DIR": str(personas_dir),
        },
    )
    result = subprocess.run(
        [
            *_project_python_command(),
            "-c",
            "from abx_plugins.plugins.chrome.tests.chrome_test_helpers import get_extensions_dir; print(get_extensions_dir())",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    ext_dir = result.stdout.strip()
    assert "TestPersona" not in ext_dir
    assert str(personas_dir) not in ext_dir
    assert Path(ext_dir).name == "extensions"
    assert Path(ext_dir).parent.name == "chromewebstore"


def test_chrome_extension_install_env_isolates_inherited_extensions_dir(
    tmp_path: Path,
):
    """An explicit install root must not reuse the process-wide extension cache."""
    inherited_extensions_dir = tmp_path / "global-lib" / "chromewebstore" / "extensions"
    child_env = os.environ.copy()
    child_env["CHROMEWEBSTORE_EXTENSIONS_DIR"] = str(inherited_extensions_dir)
    script = """
import json
import sys
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_extension_install_env
env, extensions_dir = chrome_extension_install_env(sys.argv[1])
print(json.dumps({'env': env, 'extensions_dir': str(extensions_dir)}))
"""
    result = subprocess.run(
        [*_project_python_command(), "-c", script, str(tmp_path / "isolated")],
        capture_output=True,
        text=True,
        timeout=30,
        env=child_env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    env = payload["env"]
    extensions_dir = Path(payload["extensions_dir"])

    expected = tmp_path / "isolated" / "lib" / "chromewebstore" / "extensions"
    assert extensions_dir == expected.resolve()
    assert "CHROMEWEBSTORE_EXTENSIONS_DIR" not in env


def test_call_chrome_utils_builds_chrome_required_binary_exec_env(
    ensure_chrome_test_prereqs,
    tmp_path: Path,
):
    """Direct chrome_utils.js test calls must get the same env Chrome hooks get."""
    env = os.environ.copy()
    env["ABXPKG_LIB_DIR"] = os.environ["ABXPKG_LIB_DIR"]
    env["SNAP_DIR"] = str(tmp_path / "snap")
    env["CRAWL_DIR"] = str(tmp_path / "crawl")
    env["PERSONAS_DIR"] = str(tmp_path / "personas")
    env["ACTIVE_PERSONA"] = "Default"
    for path_key in ("SNAP_DIR", "CRAWL_DIR", "PERSONAS_DIR"):
        Path(env[path_key]).mkdir(parents=True, exist_ok=True)
    for inherited_key in (
        "NODE_MODULES_DIR",
        "NODE_PATH",
        "PNPM_HOME",
        "PNPM_BIN_DIR",
        "NPM_BIN_DIR",
        "CHROMEWEBSTORE_EXTENSIONS_DIR",
    ):
        env.pop(inherited_key, None)

    returncode, stdout, stderr = _call_chrome_utils("getNodeModulesDir", env=env)

    assert returncode == 0, stderr
    assert Path(stdout.strip()).is_dir()
    assert Path(stdout.strip()).name == "node_modules"


def test_get_test_env_returns_dict():
    """Test get_test_env() returns properly formatted environment dict."""
    env = get_test_env()
    assert isinstance(env, dict)

    # Should include key paths
    assert "MACHINE_TYPE" in env
    assert "ABXPKG_LIB_DIR" in env
    assert "NODE_MODULES_DIR" in env
    assert "NODE_PATH" in env  # Critical for module resolution
    assert "NPM_BIN_DIR" in env
    assert "CHROMEWEBSTORE_EXTENSIONS_DIR" in env
    assert Path(env["CHROMEWEBSTORE_EXTENSIONS_DIR"]).is_absolute()

    # The provider-built NODE_PATH can include several real package roots
    # (chrome, playwright, abxbus, etc.). The important contract for test
    # subprocesses is that the chrome package root remains present so imports
    # resolve exactly as they do under the runtime hook/shebang path.
    assert env["NODE_MODULES_DIR"] in env["NODE_PATH"].split(os.pathsep)


def test_get_test_env_paths_are_absolute():
    """Test that get_test_env() returns absolute paths."""
    env = get_test_env()

    # All path-like values should be absolute
    assert Path(env["ABXPKG_LIB_DIR"]).is_absolute()
    assert Path(env["NODE_MODULES_DIR"]).is_absolute()
    assert Path(env["NODE_PATH"]).is_absolute()


def test_find_chromium_uses_abxpkg_resolved_browser(real_chromium_binary: Path):
    """findChromium() should return the exact path prepared by abxpkg."""
    env = {
        **os.environ,
        **get_test_env(),
        "CHROME_BINARY": str(real_chromium_binary),
    }

    returncode, stdout, stderr = _call_chrome_utils("findChromium", env=env)

    assert returncode == 0, stderr
    assert stdout.strip() == str(real_chromium_binary)
    resolved = Path(stdout.strip())
    assert resolved.samefile(real_chromium_binary)
    assert _is_supported_browser_path(resolved)


@pytest.mark.parametrize("download_behavior", ["allow", "deny"])
def test_native_browser_download_policy_downloads_file_with_live_page(
    ensure_chrome_test_prereqs,
    download_behavior,
):
    """Native CDP policy must complete allowed downloads and reject denied ones."""
    with (
        tempfile.TemporaryDirectory() as tmpdir,
        chrome_session(
            Path(tmpdir),
            crawl_id="test-download-config",
            snapshot_id="snap-download-config",
            test_url=TEST_URL,
            navigate=True,
            timeout=45,
        ) as (_chrome_proc, _chrome_pid, snapshot_chrome_dir, env),
    ):
        download_dir = snapshot_chrome_dir.parent / "download-test"
        download_dir.mkdir(parents=True, exist_ok=True)
        script = """
const fs = require('fs');
const path = require('path');
const chromeUtils = require(process.argv[1]);
const chromeSessionDir = process.argv[2];
const downloadDir = process.argv[3];
const filename = 'abx-download.txt';
const behavior = process.argv[4];
const expectedPath = path.join(downloadDir, filename);

(async () => {
  const { browser, page } = await chromeUtils.connectToPage({
    chromeSessionDir,
    timeoutMs: 30000,
  });
  const session = await browser.target().createCDPSession();
  try {
    await session.send('Browser.setDownloadBehavior', {
      behavior,
      downloadPath: downloadDir,
      eventsEnabled: true,
    });
    const downloadCompleted = chromeUtils.waitForBrowserDownload(
      session,
      filename,
      15000,
    ).then(() => ({completed: true}), error => ({error: error.message}));
    await page.bringToFront();
    await page.evaluate((name) => {
      const blob = new Blob(['archivebox-download-ok'], { type: 'text/plain' });
      const objectUrl = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = objectUrl;
      link.download = name;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
    }, filename);
    const outcome = await downloadCompleted;
    process.stdout.write(JSON.stringify({
      expectedPath,
      outcome,
      pageUrl: page.url(),
      content: fs.existsSync(expectedPath) ? fs.readFileSync(expectedPath, 'utf8') : null,
    }));
  } finally {
    await session.detach();
    await browser.disconnect();
  }
})().catch((error) => {
  console.error(error.stack || error.message);
  process.exit(1);
});
"""
        result = subprocess.run(
            [
                "node",
                "-e",
                script,
                str(CHROME_UTILS),
                str(snapshot_chrome_dir),
                str(download_dir),
                download_behavior,
            ],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload["pageUrl"].startswith(TEST_URL)
        if download_behavior == "allow":
            assert payload["outcome"] == {"completed": True}
            assert payload["content"] == "archivebox-download-ok"
            assert Path(payload["expectedPath"]).exists()
        else:
            assert payload["outcome"] == {
                "error": "Download abx-download.txt was canceled",
            }
            assert payload["content"] is None
            assert not Path(payload["expectedPath"]).exists()


def test_only_chrome_owner_configures_browser_downloads():
    """Finite hook connections must not reset another capture's download policy."""
    plugins_dir = CHROME_UTILS.parent.parent
    callers = [
        script.relative_to(plugins_dir)
        for script in plugins_dir.glob("*/*.js")
        if script != CHROME_UTILS
        and '"Browser.setDownloadBehavior"' in script.read_text()
    ]
    assert callers == []


def test_get_plugin_dir():
    """Test get_plugin_dir() finds correct plugin directory."""
    # Use this test file's path
    test_file = __file__
    plugin_dir = get_plugin_dir(test_file)

    assert plugin_dir.exists()
    assert plugin_dir.is_dir()
    # Should be the chrome plugin directory
    assert plugin_dir.name == "chrome"
    assert plugin_dir.parent.name == "plugins"


def test_get_hook_script_finds_existing_hook():
    """Test get_hook_script() can find an existing hook."""
    from abx_plugins.plugins.chrome.tests.chrome_test_helpers import CHROME_PLUGIN_DIR

    # Try to find the chrome launch hook
    hook = get_hook_script(CHROME_PLUGIN_DIR, "on_CrawlSetup__*_chrome_launch.*")

    if hook:  # May not exist in all test environments
        assert hook.exists()
        assert hook.is_file()
        assert "chrome_launch" in hook.name


def test_get_hook_script_returns_none_for_missing():
    """Test get_hook_script() returns None for non-existent hooks."""
    from abx_plugins.plugins.chrome.tests.chrome_test_helpers import CHROME_PLUGIN_DIR

    hook = get_hook_script(CHROME_PLUGIN_DIR, "nonexistent_hook_*_pattern.*")
    assert hook is None


def test_parse_jsonl_output_rejects_duplicate_results():
    """A stream can cover multiple hooks, but one hook cannot finish twice."""
    jsonl_output = """{"type": "ArchiveResult", "status": "succeeded", "output": "test1"}
{"type": "ArchiveResult", "status": "failed", "error": "test2"}
"""

    first, second = parse_jsonl_records(jsonl_output)
    assert first["type"] == "ArchiveResult"
    assert first["status"] == "succeeded"
    assert first["output"] == "test1"
    assert second["status"] == "failed"
    with pytest.raises(AssertionError, match="ArchiveResult"):
        parse_jsonl_output(jsonl_output)


def test_parse_jsonl_output_with_non_json_lines():
    """Diagnostics on stdout invalidate the stream even after the first match."""
    record = {"type": "ArchiveResult", "status": "succeeded"}
    output = json.dumps(record)
    assert parse_jsonl_output(output) == record
    for mixed_output in (f"Some non-JSON output\n{output}", f"{output}\nMore non-JSON"):
        with pytest.raises(json.JSONDecodeError):
            parse_jsonl_output(mixed_output)


def test_parse_jsonl_output_empty():
    """Test parse_jsonl_output() handles empty input."""
    result = parse_jsonl_output("")
    assert result is None


def test_parse_jsonl_output_filters_by_type():
    """Test parse_jsonl_output() can filter by record type."""
    jsonl_output = """{"type": "LogEntry", "data": "log1"}
{"type": "ArchiveResult", "data": "result1"}
"""

    result = parse_jsonl_output(jsonl_output, record_type="ArchiveResult")
    assert result is not None
    assert result["type"] == "ArchiveResult"
    assert result["data"] == "result1"


def test_parse_jsonl_output_filters_custom_type():
    """Test parse_jsonl_output() can filter by custom record type."""
    jsonl_output = """{"type": "ArchiveResult", "data": "result1"}
{"type": "LogEntry", "data": "log1"}
{"type": "ArchiveResult", "data": "result2"}
"""

    result = parse_jsonl_output(jsonl_output, record_type="LogEntry")
    assert result is not None
    assert result["type"] == "LogEntry"
    assert result["data"] == "log1"


def test_get_lib_dir_uses_platform_user_config_dir_by_default(
    tmp_path: Path,
):
    """Default ABXPKG_LIB_DIR should follow the platform user config root."""
    home_dir = tmp_path / "home"
    xdg_config_home = tmp_path / "xdg-config"
    home_dir.mkdir()
    xdg_config_home.mkdir()

    env = os.environ.copy()
    env.pop("ABXPKG_LIB_DIR", None)
    env.pop("NODE_MODULES_DIR", None)
    env["HOME"] = str(home_dir)
    env["XDG_CONFIG_HOME"] = str(xdg_config_home)
    result = subprocess.run(
        [
            *_project_python_command(),
            "-c",
            "from abx_plugins.plugins.chrome.tests.chrome_test_helpers import get_lib_dir; print(get_lib_dir())",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    if sys.platform == "darwin":
        expected = home_dir / "Library" / "Application Support" / "abx" / "lib"
    elif sys.platform == "win32":
        expected = home_dir / "AppData" / "Roaming" / "abx" / "lib"
    else:
        expected = xdg_config_home / "abx" / "lib"
    assert Path(result.stdout.strip()) == expected.resolve()


def test_install_chromium_with_abxpkg_links_existing_chrome_into_managed_env(
    tmp_path: Path,
    real_chromium_binary: Path,
):
    """abxpkg honors an explicit browser path without a provider setting."""
    env = get_test_env()
    env.pop("CHROME_BINPROVIDERS", None)
    env.update(
        {
            "CHROME_BINARY": str(real_chromium_binary),
            "ABXPKG_LIB_DIR": str(tmp_path / "lib"),
        },
    )
    resolved = install_chromium_with_abxpkg(env, timeout=120)

    managed_browser = Path(resolved)
    assert env["CHROME_BINARY"] == resolved
    assert managed_browser.parent == tmp_path / "lib" / "env" / "bin"
    assert managed_browser.is_symlink()
    assert managed_browser.samefile(real_chromium_binary)


def test_setup_test_env_uses_derived_runtime_dirs(tmp_path: Path):
    """Extension test env should let runtime config derive browser state dirs."""
    env = setup_test_env(tmp_path)

    extensions_dir = Path(get_extensions_dir(env=env))
    expected_user_data_dir = (
        Path(env["PERSONAS_DIR"]) / env["ACTIVE_PERSONA"] / "chrome_profile"
    )

    assert "CHROME_DOWNLOADS_DIR" not in env
    assert "CHROME_USER_DATA_DIR" not in env
    assert Path(env["CHROMEWEBSTORE_EXTENSIONS_DIR"]) == extensions_dir
    assert env["ACTIVE_PERSONA"] == "Default"
    assert Path(env["PERSONAS_DIR"]).is_dir()
    assert extensions_dir.is_dir()

    script = (
        f"const chromeUtils = require({json.dumps(str(CHROME_UTILS))});\n"
        "process.stdout.write(JSON.stringify(chromeUtils.resolveChromeLaunchOptions({})));\n"
    )
    result = subprocess.run(
        [env["NODE_BINARY"], "-e", script],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    resolved = json.loads(result.stdout)
    assert Path(resolved["CHROME_USER_DATA_DIR"]) == expected_user_data_dir
    assert Path(resolved["CHROME_DOWNLOADS_DIR"]) == (
        Path(env["PERSONAS_DIR"]) / env["ACTIVE_PERSONA"] / "chrome_downloads"
    )
    assert Path(resolved["CHROMEWEBSTORE_EXTENSIONS_DIR"]) == extensions_dir


def test_session_fixture_exports_abxpkg_resolved_chrome_binary(
    tmp_path: Path,
    real_chromium_binary: Path,
):
    """Session setup should export exactly the path returned by abxpkg."""
    env = os.environ.copy()
    env.update(
        {
            "CHROME_BINARY": str(real_chromium_binary),
            "ABXPKG_LIB_DIR": str(get_lib_dir()),
            "SNAP_DIR": str(tmp_path / "snap"),
            "PERSONAS_DIR": str(tmp_path / "personas"),
            "HOME": str(tmp_path / "home"),
        },
    )
    script = """
import json
import os
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import get_test_env, install_chromium_with_abxpkg
runtime = get_test_env()
resolved = install_chromium_with_abxpkg(runtime)
os.environ['CHROME_BINARY'] = resolved
print(json.dumps({'resolved': resolved, 'exported': os.environ['CHROME_BINARY']}))
"""
    result = subprocess.run(
        [*_project_python_command(), "-c", script],
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["exported"] == payload["resolved"]
    assert Path(payload["resolved"]).samefile(real_chromium_binary)


def test_download_policy_survives_observer_disconnect(
    tmp_path,
    ensure_chrome_test_prereqs,
):
    """Finite Page observers cannot reset the crawl owner's GUID download policy."""
    with chrome_session(
        tmp_path / "session",
        test_url="https://example.com",
        navigate=False,
    ) as (_, _, chrome_dir, env):
        download_dir = (
            Path(env["PERSONAS_DIR"]) / env["ACTIVE_PERSONA"] / "chrome_downloads"
        )
        script = r"""
const fs=require('fs'),path=require('path');
const u=require(process.argv[1]);
const {observePublishedFile}=require(process.argv[2]);
(async()=>{
 const clients=[],pages=[],observers=[];
 const directory=process.argv[4];
 try {
  for(let i=0;i<2;i++){
   const {browser}=await u.connectToPage({chromeSessionDir:process.argv[3]});clients.push(browser);
   const page=await browser.newPage();pages.push(page);
   const session=await page.createCDPSession();
   let begin;
   const started=new Promise(resolve=>{begin=resolve;});
   session.on('Page.downloadWillBegin',begin);
   await session.send('Page.enable');
   const completed=u.waitForBrowserDownload(session,'same-name.txt',10000,undefined,'Page');
   completed.catch(()=>{});
   observers.push({started,completed});
  }
  await Promise.all(pages.map((page,i)=>page.evaluate(i=>{
   const bytes=new Uint8Array(8*1024*1024);bytes.fill(65+i);
   const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([bytes]));a.download='same-name.txt';document.body.append(a);a.click();
  },i)));
  const started=await Promise.all(observers.map(observer=>observer.started));
  await clients[1].disconnect();
  await observers[0].completed;
  for(let i=0;i<2;i++){
   const filename=path.join(directory,started[i].guid);
   const publication=observePublishedFile(filename,10000);
   try {await publication.promise;} finally {publication.close();}
   if(!fs.readFileSync(filename).equals(Buffer.alloc(8*1024*1024,65+i)))throw new Error('Concurrent download bytes changed');
  }
  await clients[0].disconnect();
  const {browser}=await u.connectToPage({chromeSessionDir:process.argv[3]});clients.push(browser);
  const page=await browser.newPage();pages.push(page);
  const session=await page.createCDPSession();await session.send('Page.enable');
  const completed=u.waitForBrowserDownload(session,'after.txt',10000,undefined,'Page');
  await page.evaluate(()=>{const a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['after disconnect']));a.download='after.txt';document.body.append(a);a.click();});
  const final=await completed;
  const filename=path.join(directory,final.guid);
  const publication=observePublishedFile(filename,10000);
  try {await publication.promise;} finally {publication.close();}
  if(fs.readFileSync(filename,'utf8')!=='after disconnect')throw new Error('Persistent policy lost');
  console.log(JSON.stringify({distinct:started[0].guid!==started[1].guid,retained:true}));
 } finally {
  for(const page of pages)await page.close().catch(()=>{});
  for(const browser of clients)await browser.disconnect();
 }
})().catch(e=>{console.error(e.stack);process.exitCode=1;});
"""
        result = subprocess.run(
            [
                env["NODE_BINARY"],
                "-e",
                script,
                str(CHROME_UTILS),
                str(CHROME_UTILS.parent.parent / "archivewebpage/awp_internal.js"),
                str(chrome_dir),
                str(download_dir),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=40,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {"distinct": True, "retained": True}


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def test_chrome_session_prelaunch_and_postlaunch_order(
    tmp_path,
    ensure_chrome_test_prereqs,
    httpserver,
):
    observed = []
    httpserver.expect_request("/").respond_with_data(
        "<title>Preparation order</title>",
        content_type="text/html",
    )

    def before(env, chrome_dir):
        assert env["CHROME_HEADLESS"] == "true"
        assert Path(env["CRAWL_DIR"]) == chrome_dir.parent
        assert not (chrome_runtime_dir(chrome_dir) / "chrome.pid").exists()
        observed.append("before")

    def after(env, chrome_dir):
        assert (chrome_runtime_dir(chrome_dir) / "chrome.pid").is_file()
        assert (chrome_dir / "browser.json").is_file()
        assert observed == ["before"]
        observed.append("after")

    with chrome_session(
        tmp_path,
        test_url=httpserver.url_for("/"),
        env_overrides={"PLUGINS": "chrome"},
        prelaunch_setup=before,
        crawl_setup=after,
    ):
        assert observed == ["before", "after"]


def test_cdp_observer_receives_network_events_once(
    tmp_path,
    httpserver,
    ensure_chrome_test_prereqs,
):
    """A CDP listener needs the response but no duplicate Puppeteer events."""
    httpserver.expect_request("/").respond_with_data(
        "<title>ArchiveBox</title>",
        content_type="text/html",
    )
    httpserver.expect_request("/asset").respond_with_data("archive")
    with chrome_session(tmp_path, test_url=httpserver.url_for("/")) as (
        _,
        _,
        chrome,
        env,
    ):
        script = """
const {connectToPage} = require(process.argv[1]);
(async () => {
  const {browser, page, cdpSession} = await connectToPage({
    chromeSessionDir: process.argv[2], networkEnabled: false,
  });
  try {
    const events = [];
    page.on('response', r => { if (r.url().endsWith('/asset')) events.push('page'); });
    cdpSession.on('Network.responseReceived', ({response}) => {
      if (response.url.endsWith('/asset')) events.push(response.status);
    });
    await cdpSession.send('Network.enable');
    const body = await page.evaluate(async () => (await fetch('/asset')).text());
    await cdpSession.send('Page.getFrameTree');
    console.log(JSON.stringify({body, events}));
  } finally { await browser.disconnect(); }
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
        result = subprocess.run(
            [env["NODE_BINARY"], "-e", script, str(CHROME_UTILS), str(chrome)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {"body": "archive", "events": [200]}


def test_puppeteer_metadata_listener_leaves_bodies_to_the_recorder(
    tmp_path,
    httpserver,
    ensure_chrome_test_prereqs,
):
    httpserver.expect_request("/").respond_with_data(
        "<title>ArchiveBox</title>",
        content_type="text/html",
    )
    httpserver.expect_request("/asset").respond_with_data("archive")
    with chrome_session(tmp_path, test_url=httpserver.url_for("/")) as (
        _,
        _,
        chrome,
        env,
    ):
        script = """
const {connectToPage} = require(process.argv[1]);
const assert = require("node:assert/strict");
(async () => {
  const opts = {chromeSessionDir: process.argv[2]};
  const recorder = await connectToPage(opts);
  const observer = await connectToPage({...opts, captureResponseBodies: false});
  try {
    const match = response => response.url().endsWith("/asset");
    const [captured, metadata, body] = await Promise.all([
      recorder.page.waitForResponse(match),
      observer.page.waitForResponse(match),
      recorder.page.evaluate(async () => (await fetch("/asset")).text()),
    ]);
    assert.equal(body, "archive");
    assert.equal(await captured.text(), body);
    assert.equal(metadata.status(), 200);
    assert.deepEqual(metadata.headers(), captured.headers());
    await assert.rejects(metadata.text(), /evicted|No data found|No resource with given identifier/i);
  } finally {
    await observer.browser.disconnect();
    await recorder.browser.disconnect();
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
        result = subprocess.run(
            [env["NODE_BINARY"], "-e", script, str(CHROME_UTILS), str(chrome)],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
