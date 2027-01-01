"""HTTP hook identities follow actual saved Chrome metadata without live CDP."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from abx_plugins.plugins.base.utils import (
    load_config,
    resolve_user_agent,
)
from abx_plugins.plugins.staticfile.utils import read_snapshot_source_text
from abx_plugins.plugins.base.testing import parse_jsonl_output
from abx_plugins.plugins.favicon.tests.test_favicon import TEST_ICON_BYTES
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    chrome_session,
    resolve_node_with_abxpkg,
)

PLUGINS = Path(__file__).resolve().parents[2]


@pytest.mark.usefixtures("ensure_chrome_test_prereqs")
def test_shared_config_reuses_actual_browser_user_agent(tmp_path, httpserver):
    httpserver.expect_request("/").respond_with_data(
        "<!doctype html><h1>Shared browser identity</h1>",
        content_type="text/html",
    )
    httpserver.expect_request("/favicon.ico").respond_with_data(b"", status=204)
    with chrome_session(tmp_path, test_url=httpserver.url_for("/")) as (
        _process,
        _pid,
        chrome,
        chrome_env,
    ):
        metadata = (chrome / "browser.json").read_bytes()
        expected = json.loads(metadata)["userAgentOverride"]["userAgent"]
        assert "Chrome/" in expected and "HeadlessChrome/" not in expected
        env: dict[str, str] = {**chrome_env, "SNAP_DIR": str(chrome.parent)}
    # Resolve in ordinary hook code after the actual browser has closed.
    env.pop("USER_AGENT", None)
    env.pop("WGET_USER_AGENT", None)
    version_match = re.search(r"Chrome/([\d.]+)", expected)
    assert version_match
    current_version = version_match[1]
    cases = (
        ({}, expected, expected),
        (
            {
                "USER_AGENT": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 ArchiveBox/0.9.0rc260 (+https://github.com/ArchiveBox/ArchiveBox/)",
            },
            expected,
            expected,
        ),
        (
            {"USER_AGENT": "Mozilla/5.0 Chrome/131.0.0.0 Custom/1.0"},
            f"Mozilla/5.0 Chrome/{current_version} Custom/1.0",
            f"Mozilla/5.0 Chrome/{current_version} Custom/1.0",
        ),
        (
            {"USER_AGENT": "ExplicitGlobal/1.0"},
            "ExplicitGlobal/1.0",
            "ExplicitGlobal/1.0",
        ),
        ({"WGET_USER_AGENT": "ExplicitWget/1.0"}, expected, "ExplicitWget/1.0"),
        (
            {"USER_AGENT": "Mozilla/5.0 (compatible; ArchiveBox/1.0)"},
            expected,
            expected,
        ),
        (
            {
                "USER_AGENT": "Mozilla/5.0 (compatible; abx-dl/1.0; +https://github.com/ArchiveBox/abx-dl)",
            },
            expected,
            expected,
        ),
    )
    for overrides, global_ua, wget_ua in cases:
        assert_loaders({**env, **overrides}, chrome.parent, [global_ua, wget_ua])
    # A disabled provider must not hydrate another plugin's configuration,
    # even if a previous capture left perfectly usable state in place.
    assert_loaders({**env, "CHROME_ENABLED": "false"}, chrome.parent, ["", ""])
    assert_loaders(
        {
            **env,
            "CHROME_ENABLED": "false",
            "USER_AGENT": "ExplicitGlobal/1.0",
            "WGET_USER_AGENT": "",
        },
        chrome.parent,
        ["ExplicitGlobal/1.0"] * 2,
    )
    disabled = load_config(
        PLUGINS / "wget/config.json",
        global_config={"SNAP_DIR": str(chrome.parent), "CHROME_ENABLED": False},
        environ={},
        hydrate_binaries=False,
    )
    assert disabled.USER_AGENT == disabled.WGET_USER_AGENT == ""
    assert (chrome / "browser.json").read_bytes() == metadata

    # Actual hooks send the same identity even after Chrome has exited.
    httpserver.expect_request("/icon-page").respond_with_data(
        '<link rel="icon" href="/shared-icon.png">',
        content_type="text/html",
    )
    httpserver.expect_request("/shared-icon.png").respond_with_data(
        TEST_ICON_BYTES,
        content_type="image/png",
    )
    replay_path = "/web/20200101000000/https://archivebox.io/tests/"
    httpserver.expect_request("/save/https://archivebox.io/tests/").respond_with_data(
        "Saved",
        headers={"Content-Location": replay_path},
    )
    hooks: tuple[tuple[str, str, dict[str, str], str], ...] = (
        ("favicon", httpserver.url_for("/icon-page"), {}, "succeeded"),
        (
            "archivedotorg",
            "https://archivebox.io/tests/",
            {
                "ARCHIVEDOTORG_SAVE_URL": httpserver.url_for("/save/"),
                "ARCHIVEDOTORG_ENABLED": "true",
            },
            "succeeded",
        ),
    )
    for plugin, target, extra, status in hooks:
        hook = next((PLUGINS / plugin).glob("on_Snapshot__*.py"))
        before = len(httpserver.log)
        run_env: dict[str, str] = {**env, **extra}
        result = subprocess.run(
            [str(hook), "--url", target],
            cwd=chrome.parent,
            env=run_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == status, result.stdout
        if plugin == "archivedotorg":
            assert record["output_str"] == "archivedotorg/archive.org.txt"
        requests = [request for request, _response in httpserver.log[before:]]
        assert requests
        assert all(request.headers["User-Agent"] == expected for request in requests)
    assert (chrome.parent / "favicon/favicon.ico").read_bytes() == TEST_ICON_BYTES
    assert (
        chrome.parent / "archivedotorg/archive.org.txt"
    ).read_text() == httpserver.url_for(replay_path)


def assert_loaders(env, cwd, expected):
    config_path = PLUGINS / "wget" / "config.json"
    config = load_config(config_path, environ=env, hydrate_binaries=False)
    assert [config.USER_AGENT, config.WGET_USER_AGENT] == expected
    script = f"const u=require({json.dumps(str(PLUGINS / 'base/utils.js'))});for(let i=0;i<2;i++){{const c=u.loadConfig({json.dumps(str(config_path))});console.log(JSON.stringify([c.USER_AGENT,c.WGET_USER_AGENT]));}}"
    result = subprocess.run(
        [env["NODE_BINARY"], "-e", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert [json.loads(line) for line in result.stdout.splitlines()] == [
        expected,
        expected,
    ]


@pytest.mark.usefixtures("ensure_chrome_test_prereqs")
def test_native_cache_never_persists_persona_override(
    tmp_path,
    httpserver,
):
    httpserver.expect_request("/").respond_with_data(
        "<h1>Persona identity</h1>",
        content_type="text/html",
    )
    httpserver.expect_request("/favicon.ico").respond_with_data(b"", status=204)
    # Chrome and Node are resolved by the normal plugin install fixture.
    # A capture must never need to write to the installed library directory.
    lib = tmp_path / "lib"
    lib.mkdir(mode=0o555)
    scratch = tmp_path / "runtime"
    with chrome_session(
        tmp_path,
        test_url=httpserver.url_for("/"),
        env_overrides={
            "ABXPKG_LIB_DIR": str(lib),
            "ABXPKG_ENV_ROOT": str(scratch / "env"),
            "TMP_DIR": str(scratch),
            "CHROME_USER_AGENT": "ExplicitPersona/1.0",
        },
    ) as (_process, _pid, chrome, env):
        metadata = json.loads((chrome / "browser.json").read_text())
        assert metadata["userAgentOverride"]["userAgent"] == "ExplicitPersona/1.0"
        assert metadata["pid"] == _pid
        (cache,) = scratch.glob("abx-chrome-*/chrome-user-agent-*.json")
        native = json.loads(cache.read_text())["userAgent"]
        assert "Chrome/" in native and "HeadlessChrome/" not in native
        assert "ExplicitPersona" not in native
        # The running crawl already publishes identity before its next tab.
        assert_loaders(
            {
                **env,
                "SNAP_DIR": str(tmp_path / "next-snapshot"),
                "USER_AGENT": "",
                "WGET_USER_AGENT": "",
            },
            tmp_path,
            ["ExplicitPersona/1.0"] * 2,
        )
    env = {**env, "USER_AGENT": "", "WGET_USER_AGENT": ""}
    assert_loaders(env, tmp_path, ["ExplicitPersona/1.0"] * 2)
    # Normal shutdown clears the crawl metadata, but preserves native cache.
    env["SNAP_DIR"] = str(tmp_path / "next-snapshot")
    env["CRAWL_DIR"] = str(tmp_path / "next-crawl")
    assert_loaders(env, tmp_path, [native] * 2)
    assert resolve_user_agent({"TMP_DIR": str(scratch)}) == ""
    assert Path(env["ABXPKG_LIB_DIR"]) == lib
    assert not any(lib.iterdir())
    assert_loaders(
        {**env, "HOME": str(tmp_path), "TMP_DIR": "~/runtime"},
        tmp_path,
        [native] * 2,
    )
    # Without a configured scratch path, readers use the subprocess temp
    # directory and must ignore caches owned by a different launch root.
    fallback = {**env, "TMPDIR": str(scratch)}
    fallback.pop("TMP_DIR")
    assert_loaders(fallback, tmp_path, [native] * 2)
    other = tmp_path / "other-tmp"
    other.mkdir()
    assert_loaders({**fallback, "TMPDIR": str(other)}, tmp_path, [""] * 2)
    assert not (other / cache.parent.name).exists()
    (other / cache.parent.name).symlink_to(cache.parent, target_is_directory=True)
    assert_loaders({**env, "TMP_DIR": str(other)}, tmp_path, [""] * 2)
    # Reusing the crawl directory must not seed the next browser from the old
    # persona metadata. Frozen historical generated defaults are automatic too.
    legacy = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 ArchiveBox/0.9.0rc260 (+https://github.com/ArchiveBox/ArchiveBox/)"
    with chrome_session(
        tmp_path,
        test_url=httpserver.url_for("/"),
        env_overrides={
            "TMP_DIR": str(scratch),
            "USER_AGENT": legacy,
            "CHROME_USER_AGENT": "",
        },
    ) as (_process, _pid, next_chrome, _env):
        next_identity = json.loads((next_chrome / "browser.json").read_text())[
            "userAgentOverride"
        ]["userAgent"]
        assert next_identity == native
        assert json.loads(cache.read_text())["userAgent"] == native
    for bad in (
        "not JSON",
        "[]",
        '{"userAgent": []}',
        '{"userAgent": "bad\\r\\nheader"}',
    ):
        cache.write_text(bad)
        assert_loaders(env, tmp_path, [""] * 2)
    cache.unlink()
    assert_loaders(env, tmp_path, [""] * 2)
    assert (
        resolve_user_agent(
            {"USER_AGENT": "ExplicitGlobal/1.0", "TMP_DIR": str(scratch)},
        )
        == "ExplicitGlobal/1.0"
    )


def test_browserless_fetch_omits_empty_user_agent(tmp_path, httpserver):
    httpserver.expect_request("/").respond_with_data(
        "browserless source",
        content_type="text/html",
    )
    assert (
        read_snapshot_source_text(
            httpserver.url_for("/"),
            snap_dir=tmp_path,
            timeout=5,
            user_agent="",
        )
        == "browserless source"
    )
    assert len(httpserver.log) == 1
    assert httpserver.log[0][0].headers["User-Agent"].startswith("Python-urllib/")


@pytest.mark.usefixtures("ensure_chrome_test_prereqs")
def test_frozen_persona_chrome_version_matches_browser_and_http(tmp_path, httpserver):
    frozen = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36"
    httpserver.expect_request("/").respond_with_data(
        "<h1>Frozen identity</h1>",
        content_type="text/html",
    )
    httpserver.expect_request("/favicon.ico").respond_with_data(b"", status=204)
    with chrome_session(
        tmp_path,
        test_url=httpserver.url_for("/"),
        env_overrides={
            "USER_AGENT": frozen,
            "CHROME_USER_AGENT": frozen,
            "WGET_USER_AGENT": frozen,
        },
    ) as (_process, _pid, chrome, env):
        actual = json.loads((chrome / "browser.json").read_text())["userAgentOverride"][
            "userAgent"
        ]
        assert re.sub(r"Chrome/[\d.]+", "Chrome/VERSION", actual) == re.sub(
            r"Chrome/[\d.]+",
            "Chrome/VERSION",
            frozen,
        )
        assert httpserver.log[0][0].headers["User-Agent"] == actual
        assert_loaders(env, tmp_path, [actual, actual])
        assert_loaders(
            {**env, "WGET_USER_AGENT": "ExplicitWget/1.0"},
            tmp_path,
            [actual, "ExplicitWget/1.0"],
        )
    # Saved browser identity remains usable after Chrome exits.
    httpserver.expect_request(
        "/source",
        headers={"User-Agent": actual},
    ).respond_with_data("frozen persona source", content_type="text/html")
    config = load_config(
        PLUGINS / "base/config.json",
        environ=env,
        hydrate_binaries=False,
    )
    assert (
        read_snapshot_source_text(
            httpserver.url_for("/source"),
            snap_dir=tmp_path / "source",
            timeout=5,
            user_agent=config.USER_AGENT,
        )
        == "frozen persona source"
    )
    assert resolve_user_agent({"USER_AGENT": frozen}) == frozen


@pytest.mark.usefixtures("ensure_chrome_test_prereqs")
def test_native_cache_is_scoped_to_chrome_launch_args(
    tmp_path,
    httpserver,
):
    httpserver.expect_request("/").respond_with_data("<h1>Launch identity</h1>")
    httpserver.expect_request("/favicon.ico").respond_with_data(b"", status=204)
    scratch = tmp_path / "runtime"
    previous = {}
    for index, custom in enumerate(
        ("ArchiveBox-Capture/1", "ArchiveBox-Capture/2", ""),
    ):
        args = json.dumps([f"--user-agent={custom}"] if custom else [])
        with chrome_session(
            tmp_path / str(index),
            test_url=httpserver.url_for("/"),
            env_overrides={
                "TMP_DIR": str(scratch),
                "USER_AGENT": "",
                "CHROME_USER_AGENT": "",
                "CHROME_ARGS_EXTRA": args,
            },
        ) as (_process, _pid, _chrome, env):
            requests = [request for request, _ in httpserver.log if request.path == "/"]
            actual = requests[-1].headers["User-Agent"]
            if custom:
                assert actual == custom
            else:
                assert "Chrome/" in actual and "ArchiveBox-Capture/" not in actual

        env = {
            **env,
            "SNAP_DIR": str(tmp_path / "absent-snap"),
            "CRAWL_DIR": str(tmp_path / "absent-crawl"),
        }
        assert_loaders(env, tmp_path, [actual] * 2)
        for old_args, old_identity in previous.items():
            assert_loaders(
                {**env, "CHROME_ARGS_EXTRA": old_args},
                tmp_path,
                [old_identity] * 2,
            )
        assert_loaders(
            {**env, "CHROME_ARGS_EXTRA": '["--user-agent=Unlaunched/1"]'},
            tmp_path,
            [""] * 2,
        )
        previous[args] = actual


def test_unscoped_cache_is_ignored(tmp_path):
    (tmp_path / "chrome-user-agent.json").write_text(
        '{"userAgent":"PreviousLaunch/1"}',
    )
    env = {
        **os.environ,
        "TMP_DIR": str(tmp_path),
        "SNAP_DIR": "",
        "CRAWL_DIR": "",
        "USER_AGENT": "",
        "WGET_USER_AGENT": "",
    }
    resolve_node_with_abxpkg(env)
    assert_loaders(env, tmp_path, [""] * 2)


def test_daemon_paths_and_result_do_not_resolve_user_agent(tmp_path):
    # Shutdown signals reach the whole process group. A child launched solely
    # to read paths or emit a result can be killed before the daemon flushes.
    env = {**os.environ, "SNAP_DIR": str(tmp_path), "CHROME_ENABLED": "true"}
    resolve_node_with_abxpkg(env)
    (tmp_path / "chrome").mkdir()
    result = subprocess.run(
        [
            env["NODE_BINARY"],
            "-e",
            """
            const u = require(process.argv[1]);
            const c = require(process.argv[2]);
            const config = u.loadConfig(process.argv[3], { hydrateUserAgent: false });
            c.getChromeSessionOptionsFromConfig(config);
            u.emitArchiveResultRecord("noresults", "");
            """,
            str(PLUGINS / "base/utils.js"),
            str(PLUGINS / "chrome/chrome_utils.js"),
            str(PLUGINS / "chrome/config.json"),
        ],
        env={
            **env,
            "NODE_DEBUG": "child_process",
            "EXTRA_CONTEXT": '{"plugin":"chrome"}',
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0
    assert json.loads(result.stdout) == {
        "type": "ArchiveResult",
        "plugin": "chrome",
        "status": "noresults",
        "output_str": "",
    }
    assert result.stderr.count("resolve-user-agent.py") == 0
