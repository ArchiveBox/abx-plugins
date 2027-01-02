from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Response

from abx_plugins.plugins.base.testing import (
    assert_isolated_snapshot_env,
)
from abx_plugins.plugins.singlefile.tests.conftest import (
    singlefile_install_state as singlefile_install_state,
)

pytest_plugins = ["abx_plugins.plugins.chrome.tests.chrome_test_helpers"]

logger = logging.getLogger(__name__)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    if call.excinfo is None or not isinstance(
        call.excinfo.value,
        (subprocess.TimeoutExpired, subprocess.CalledProcessError),
    ):
        return
    report = outcome.get_result()
    for name in ("stdout", "stderr"):
        output = getattr(call.excinfo.value, name)
        if isinstance(output, bytes):
            output = output.decode(errors="replace")
        if output:
            report.sections.append((f"Failed subprocess {name}", output))


REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGINS_ROOT = REPO_ROOT / "abx_plugins" / "plugins"
CLAUDECODE_CONFIG = PLUGINS_ROOT / "claudecode" / "config.json"

existing_pythonpath = os.environ.get("PYTHONPATH", "")
pythonpath_entries = [str(REPO_ROOT)]
if existing_pythonpath:
    pythonpath_entries.append(existing_pythonpath)
os.environ["PYTHONPATH"] = os.pathsep.join(pythonpath_entries)


def test_shared_pytest_fixtures_import_from_tests_package():
    assert REPO_ROOT.is_dir()
    assert PLUGINS_ROOT.is_dir()
    assert CLAUDECODE_CONFIG.is_file()


def test_failed_documentation_shell_reports_captured_output(tmp_path):
    readme = tmp_path / "README.md"
    missing_file = tmp_path / "missing-documentation-input.txt"
    readme.write_text(
        "```bash\n"
        "printf 'documentation command started\\n'\n"
        f"cat '{missing_file}'\n"
        "```\n",
    )
    result = subprocess.run(
        [
            "uv",
            "run",
            "--no-sync",
            "--no-sources",
            "python",
            "-m",
            "pytest",
            "-x",
            "-q",
            "-c",
            str(REPO_ROOT / "pyproject.toml"),
            str(readme),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "documentation command started" in result.stdout
    assert f"{missing_file}: No such file or directory" in result.stdout
    assert "1 failed" in result.stdout


@pytest.mark.parametrize(
    ("platform", "online_runners"),
    [
        ("linux", "0"),
        ("linux", None),
        ("linux", "1"),
        ("linux", "4"),
        ("linux", "12"),
        ("macos", "4"),
    ],
)
def test_ci_batches_preserve_every_file_platform_and_runner_assignment(
    tmp_path,
    platform,
    online_runners,
):
    env = {**os.environ, "CI_TEST_PLATFORM": platform}
    if online_runners is None:
        env.pop("LOCAL_CI_ONLINE_RUNNERS", None)
    else:
        env["LOCAL_CI_ONLINE_RUNNERS"] = online_runners
    result = subprocess.run(
        [
            "uv",
            "run",
            "--no-cache",
            "--no-project",
            "python",
            str(REPO_ROOT / ".github/ci_test_matrix.py"),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    outputs = dict(line.split("=", 1) for line in result.stdout.splitlines())
    matrix = json.loads(outputs.pop("test-matrix"))
    if platform == "linux":
        # This real test declares its browser setup with usefixtures, rather
        # than a fixture argument. Its job must receive the same verified ZIP.
        orphan_workers = (
            "abx_plugins/plugins/chrome/tests/test_orphan_service_workers.py"
        )
        job = next(item for item in matrix if orphan_workers in item["paths"])
        assert job["shared_chrome_runtime"] is True
    local_available = platform == "linux" and int(online_runners or "0") > 0
    for item in matrix:
        hosted_required = any(
            line.startswith("# ci-runner: hosted")
            for path in item["paths"]
            for line in (REPO_ROOT / path).read_text().splitlines()[:5]
        )
        assert item["local"] == (local_available and not hosted_required)
    if local_available:
        capped = subprocess.run(
            result.args,
            cwd=tmp_path,
            env={**env, "UGNAS_CI_MAX_JOBS": "16"},
            capture_output=True,
            text=True,
            check=True,
        )
        jobs = json.loads(
            dict(line.split("=", 1) for line in capped.stdout.splitlines())[
                "test-matrix"
            ],
        )
        assert [job["paths"] for job in jobs] == [job["paths"] for job in matrix]
        assert [job["path"] for job in jobs if job["local"]] == [
            job["path"] for job in matrix if job["local"]
        ][-16:]
    provider_matrix = json.loads(outputs["provider-matrix"])
    pinned_providers = {
        path
        for path in PLUGINS_ROOT.rglob("test_*.py")
        if "# ci-runner: ugnas" in path.read_text().splitlines()[:5]
    }
    assert pinned_providers == {
        PLUGINS_ROOT / "canva/tests/test_canva_authenticated.py",
        PLUGINS_ROOT / "figma/tests/test_figma_authenticated.py",
        PLUGINS_ROOT / "ytdlp/tests/test_substack_authenticated.py",
    }
    for item in provider_matrix:
        assert item["ugnas"] == (REPO_ROOT / item["path"] in pinned_providers)
        assert item["workers"] == 0
    ordinary_paths = {path for item in matrix for path in item["paths"]}
    public_paths = {
        path
        for item in json.loads(outputs["public-provider-matrix"])
        for path in item["paths"]
    }
    # Provider availability must remain a real failing check without preventing
    # package releases. Local URL handling and export correctness still gate them.
    assert {
        "abx_plugins/plugins/miro/tests/test_miro.py",
        "abx_plugins/plugins/papersdl/tests/test_papersdl_public.py",
        "abx_plugins/plugins/canva/tests/test_canva_public.py",
        "abx_plugins/plugins/figma/tests/test_figma_public.py",
        "abx_plugins/plugins/googledocs/tests/test_googledocs_live.py",
        "abx_plugins/plugins/googledrive/tests/test_googledrive.py",
        "abx_plugins/plugins/protondocs/tests/test_protondocs.py",
        "abx_plugins/plugins/protondrive/tests/test_protondrive.py",
        "tests/test_provider_noresults_public.py",
    } <= public_paths
    assert public_paths.isdisjoint(ordinary_paths)
    if platform == "linux":
        assert {
            "abx_plugins/plugins/canva/tests/test_canva.py",
            "abx_plugins/plugins/papersdl/tests/test_papersdl.py",
            "abx_plugins/plugins/figma/tests/test_figma.py",
            "abx_plugins/plugins/googledocs/tests/test_googledocs.py",
            "tests/test_provider_noresults.py",
        } <= ordinary_paths
    matrix += [item for output in outputs.values() for item in json.loads(output)]
    expected = sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in {
            *PLUGINS_ROOT.rglob("test_*.py"),
            *(REPO_ROOT / "tests").rglob("test_*.py"),
        }
        if "# ci-environment: provider-paid-manual"
        not in path.read_text().splitlines()[:5]
    )
    assignments = [
        (path, item["os"], item["python"]) for item in matrix for path in item["paths"]
    ]
    assert len(assignments) == len({path for path, _, _ in assignments})
    assert len(matrix) < len(expected)
    assert all(1 <= len(item["paths"]) <= 8 for item in matrix)
    durations = json.loads((REPO_ROOT / ".github/test-durations.json").read_text())[
        "seconds"
    ]
    if platform == "linux":
        for item in matrix:
            if len(item["paths"]) > 1:
                assert sum(durations[path] for path in item["paths"]) <= 90
    for item in matrix:
        if any(
            "# ci-workers: 1" in (REPO_ROOT / path).read_text().splitlines()[:5]
            for path in item["paths"]
        ):
            assert item["workers"] == 0
        elif (
            platform == "linux"
            and not item.get("local")
            and item["path"] in ordinary_paths
            and durations.get(item["path"], 0) >= 240
        ):
            assert item["workers"] == 3
        else:
            assert item["workers"] in (0, 2)
    assert all(
        item["workers"] == 0
        for item in matrix
        if item.get("local") or item.get("ugnas")
    )
    cells = [
        (os_name, python)
        for os_name in ("ubuntu-26.04", "macos-15")
        for python in ("3.12", "3.13", "3.14")
    ]
    expected_assignments = []
    for index, path in enumerate(expected):
        if path not in ordinary_paths:
            continue
        os_name, python = cells[index % len(cells)]
        header = (REPO_ROOT / path).read_text().splitlines()[:5]
        if "# ci-runner: hosted-linux" in header:
            os_name = "ubuntu-26.04"
        if platform == "macos":
            if os_name != "macos-15":
                continue
        else:
            os_name = "ubuntu-26.04"
        expected_assignments.append((path, os_name, python))
    assert (
        sorted(item for item in assignments if item[0] in ordinary_paths)
        == expected_assignments
    )
    if platform == "linux":
        assert sorted(path for path, _, _ in assignments) == expected
    for item in matrix:
        if item.get("local") or item.get("ugnas"):
            assert item["os"] == "ubuntu-26.04"
            assert all(
                not any(
                    line.startswith("# ci-runner: hosted")
                    for line in (REPO_ROOT / path).read_text().splitlines()[:5]
                )
                for path in item["paths"]
            )


def test_public_provider_pushes_preserve_scheduled_api_and_session_checks():
    matrices = {}
    for event in ("push", "schedule"):
        result = subprocess.run(
            ["uv", "run", "--no-project", "python", ".github/ci_test_matrix.py"],
            cwd=REPO_ROOT,
            env={**os.environ, "CI_TEST_EVENT": event, "CI_TEST_PLATFORM": "linux"},
            capture_output=True,
            text=True,
            check=True,
        )
        matrices[event] = {
            name: json.loads(value)
            for name, value in (
                line.split("=", 1) for line in result.stdout.splitlines()
            )
        }
    assert matrices["push"]["provider-matrix"] == []
    assert matrices["schedule"]["provider-matrix"]
    public = matrices["push"]["public-provider-matrix"]
    scheduled = matrices["schedule"]["public-provider-matrix"]
    assert public and all(not item["api"] for item in public)
    assert any(item["api"] for item in scheduled)
    assert {item["path"] for item in public} == {
        item["path"] for item in scheduled if not item["api"]
    }


@pytest.fixture
def real_staticfile_output(ensure_chrome_test_prereqs):
    """Run the shipped staticfile lifecycle and preserve its real hook log."""
    from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session
    from abx_plugins.plugins.staticfile.tests.test_staticfile import (
        run_staticfile_capture,
    )

    def run(root: Path, url: str, snapshot_id: str, *, start_responses=True) -> Path:
        with chrome_session(
            root,
            crawl_id=f"crawl-{snapshot_id}",
            snapshot_id=snapshot_id,
            test_url=url,
            navigate=False,
            timeout=45,
        ) as (_process, _pid, chrome_dir, env):
            staticfile_dir = chrome_dir.parent / "staticfile"
            staticfile_dir.mkdir()
            result = run_staticfile_capture(
                staticfile_dir,
                chrome_dir,
                env,
                url,
                snapshot_id,
                start_responses=start_responses,
            )
            hook_code, stdout, stderr, navigate, archive_result = result[:5]
            assert hook_code == 0, stderr
            assert navigate.returncode == 0, navigate.stderr
            assert archive_result is not None, stdout
            (staticfile_dir / "stdout.log").write_text(stdout, encoding="utf-8")
            return chrome_dir.parent

    return run


@pytest.fixture(scope="session")
def real_html_snapshot(ensure_chrome_test_prereqs):
    """Capture title and DOM through their shipped hooks against a live page."""
    from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output
    from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session

    def run(root: Path, url: str, snapshot_id: str) -> Path:
        with chrome_session(
            root,
            crawl_id=f"crawl-{snapshot_id}",
            snapshot_id=snapshot_id,
            test_url=url,
            navigate=True,
            timeout=45,
        ) as (_process, _pid, chrome_dir, env):
            snapshot_dir = chrome_dir.parent
            for plugin_name, pattern in (
                ("title", "on_Snapshot__*_title.*"),
                ("dom", "on_Snapshot__*_dom.*"),
            ):
                plugin_dir = PLUGINS_ROOT / plugin_name
                hook = get_hook_script(plugin_dir, pattern)
                assert hook is not None
                output_dir = snapshot_dir / plugin_name
                output_dir.mkdir()
                result = subprocess.run(
                    [
                        str(hook),
                        f"--url={url}",
                        f"--snapshot-id={snapshot_id}",
                        "--extra-context="
                        + json.dumps(
                            {
                                "snapshot_id": snapshot_id,
                                "plugin": plugin_name,
                            },
                        ),
                    ],
                    cwd=output_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                assert result.returncode == 0, result.stderr
                record = parse_jsonl_output(result.stdout)
                assert record is not None and record["status"] == "succeeded", (
                    result.stdout,
                    result.stderr,
                )
                (output_dir / "stdout.log").write_text(result.stdout, encoding="utf-8")
            return snapshot_dir

    return run


@pytest.fixture
def real_competing_html_snapshot(
    real_html_snapshot,
    httpserver,
    singlefile_install_state,
):
    """Produce real SingleFile and DOM outputs from distinct local pages."""
    from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output
    from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session

    snapshot_hook = get_hook_script(
        PLUGINS_ROOT / "singlefile",
        "on_Snapshot__*_singlefile.py",
    )
    assert snapshot_hook is not None

    def run(root: Path, snapshot_id: str) -> Path:
        httpserver.expect_request("/singlefile-source").respond_with_data(
            "<html><head><title>ArchiveBox</title></head><body><article>ArchiveBox single-file source</article></body></html>",
            content_type="text/html; charset=utf-8",
        )
        httpserver.expect_request("/dom-source").respond_with_data(
            "<html><head><title>Example Domain</title></head><body><article>Example Domain DOM source</article></body></html>",
            content_type="text/html; charset=utf-8",
        )
        httpserver.expect_request("/favicon.ico").respond_with_data("", status=404)
        singlefile_url = httpserver.url_for("/singlefile-source")
        dom_url = httpserver.url_for("/dom-source")
        singlefile_root = root / "singlefile-capture"
        install_state = singlefile_install_state
        with chrome_session(
            tmpdir=singlefile_root,
            crawl_id=f"singlefile-{snapshot_id}",
            snapshot_id=snapshot_id,
            test_url=singlefile_url,
            timeout=30,
            env_overrides={
                # Chrome selects extensions at launch, before the capture hook runs.
                "SINGLEFILE_ENABLED": "true",
                "ABXPKG_CHROMEWEBSTORE_ROOT": str(
                    install_state["extensions_dir"].parent,
                ),
                "CHROMEWEBSTORE_EXTENSIONS_DIR": str(
                    install_state["extensions_dir"],
                ),
            },
        ) as (_process, _pid, chrome_dir, env):
            snapshot_dir = chrome_dir.parent
            output_dir = snapshot_dir / "singlefile"
            output_dir.mkdir()
            result = subprocess.run(
                [str(snapshot_hook), f"--url={singlefile_url}"],
                cwd=output_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            record = parse_jsonl_output(result.stdout)
            assert result.returncode == 0, result.stderr
            assert record is not None and record["status"] == "succeeded", record

        dom_snapshot = real_html_snapshot(
            root / "dom-capture",
            dom_url,
            f"dom-{snapshot_id}",
        )
        shutil.move(dom_snapshot / "dom", snapshot_dir / "dom")
        return snapshot_dir

    return run


@pytest.fixture(scope="session")
def archivedotorg_server():
    with HTTPServer(host="127.0.0.1") as server:
        server.expect_request(re.compile(r"^/save/https?://")).respond_with_handler(
            lambda request: Response(
                "Local CI capture confirmed",
                headers={
                    "Content-Location": "/web/20200101000000/"
                    + request.environ["RAW_URI"][len("/save/") :],
                },
            ),
        )
        yield server


@pytest.fixture(autouse=True)
def isolated_test_env(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    archivedotorg_server,
) -> Iterator[dict[str, Path]]:
    """Apply and restore per-test environment overrides."""
    # Keep runtime HOME/cache state outside any test-owned snapshot tmp_path so
    # hook subprocesses cannot pollute SNAP_DIR with uv/pnpm/browser artifacts.
    test_root = tmp_path_factory.mktemp("abx_plugins_env")
    home_dir = test_root / "home"
    run_dir = test_root / "run"
    lib_dir = test_root / "lib"
    personas_dir = test_root / "personas"

    for directory in (home_dir, run_dir, lib_dir, personas_dir):
        directory.mkdir(parents=True, exist_ok=True)

    resolved_lib = (
        Path(os.environ["ABXPKG_LIB_DIR"])
        if "ABXPKG_LIB_DIR" in os.environ
        else lib_dir
    )
    resolved_uv_cache = Path(
        os.environ.get(
            "UV_CACHE_DIR",
            str(
                Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
                / "uv",
            ),
        ),
    )
    resolved_uv_cache.mkdir(parents=True, exist_ok=True)
    resolved_personas = Path(os.environ.get("PERSONAS_DIR", str(personas_dir)))

    overrides = {
        "HOME": str(home_dir),
        "CRAWL_DIR": str(run_dir),
        "SNAP_DIR": str(run_dir),
        "UV_CACHE_DIR": str(resolved_uv_cache),
        "ABXPKG_LIB_DIR": str(resolved_lib),
        "PERSONAS_DIR": str(resolved_personas),
        "ARCHIVEDOTORG_SAVE_URL": archivedotorg_server.url_for("/save/"),
    }
    # A plugin's own hook tests need to run it even outside CI. Keep explicit
    # disables and leave unrelated plugins at their installed defaults.
    if request.path.is_relative_to(PLUGINS_ROOT):
        plugin = request.path.relative_to(PLUGINS_ROOT).parts[0]
        key = f"{plugin.upper()}_ENABLED"
        if key not in os.environ:
            overrides[key] = "True"
    original = {key: os.environ.get(key) for key in overrides}
    os.environ.update(overrides)
    if "TWOCAPTCHA_API_KEY" not in os.environ and "API_KEY_2CAPTCHA" not in os.environ:
        print("WARNING: TWOCAPTCHA_API_KEY not found in env, 2captcha tests will fail")

    assert_isolated_snapshot_env(
        {
            "HOME": str(home_dir),
            "SNAP_DIR": str(run_dir),
            "ABXPKG_LIB_DIR": os.environ["ABXPKG_LIB_DIR"],
            "PERSONAS_DIR": os.environ["PERSONAS_DIR"],
        },
    )

    try:
        yield {
            "root": test_root,
            "home": home_dir,
            "crawl": run_dir,
            "snap": run_dir,
            "lib": Path(os.environ["ABXPKG_LIB_DIR"]),
            "personas": Path(os.environ["PERSONAS_DIR"]),
        }
    finally:
        for key, value in original.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.fixture
def local_http_base_url(httpserver) -> str:
    """Stable local URL entrypoint for tests that need deterministic in-process HTTP endpoints."""
    return httpserver.url_for("/")


@pytest.fixture
def local_staticfile_urls(httpserver) -> dict[str, str]:
    """Serve deterministic static and HTML responses through a real HTTP server."""
    httpserver.expect_request("/staticfile.json").respond_with_data(
        b'{"fixture":"staticfile","ok":true}\n',
        content_type="application/json",
    )
    httpserver.expect_request("/staticfile.html").respond_with_data(
        "<!doctype html><html><body>ArchiveBox</body></html>",
        content_type="text/html; charset=utf-8",
    )
    return {
        "json": httpserver.url_for("/staticfile.json"),
        "html": httpserver.url_for("/staticfile.html"),
    }


@pytest.fixture(scope="session")
def ensure_chrome_test_prereqs(ensure_chromium_and_puppeteer_installed):
    """Install shared Chromium/Puppeteer deps when explicitly requested by tests."""
    return ensure_chromium_and_puppeteer_installed


def ensure_chromium_and_puppeteer_installed_impl(tmp_path_factory) -> str:
    """Install Chromium and Puppeteer once via abxpkg.

    Overrides the default from chrome_test_helpers only to auto-disable
    the Chrome sandbox when running as root (common in containers/CI).
    """
    from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
        get_test_env,
    )

    if not os.environ.get("SNAP_DIR"):
        os.environ["SNAP_DIR"] = str(tmp_path_factory.mktemp("chrome_test_data"))
    if not os.environ.get("PERSONAS_DIR"):
        os.environ["PERSONAS_DIR"] = str(
            tmp_path_factory.mktemp("chrome_test_personas"),
        )
    os.environ.setdefault(
        "ABXPKG_LIB_DIR",
        str(tmp_path_factory.mktemp("chrome_test_lib")),
    )

    env = get_test_env()

    # Disable Chrome sandbox when running as root (common in containers/CI)
    if os.geteuid() == 0:
        os.environ.setdefault("CHROME_SANDBOX", "false")
        env.setdefault("CHROME_SANDBOX", "false")

    chromium_binary = str(env.get("CHROME_BINARY") or "")
    if not chromium_binary or not Path(chromium_binary).exists():
        raise RuntimeError(
            f"Chromium not found after abxpkg install: {chromium_binary}",
        )

    os.environ["CHROME_BINARY"] = chromium_binary
    for key in (
        "NODE_BINARY",
        "NODE_MODULES_DIR",
        "NODE_MODULE_DIR",
        "NODE_PATH",
        "PNPM_HOME",
        "PNPM_BIN_DIR",
        "NPM_BIN_DIR",
        "PLAYWRIGHT_BROWSERS_PATH",
        "PUPPETEER_CACHE_DIR",
        "PATH",
    ):
        if env.get(key):
            os.environ[key] = env[key]

    return chromium_binary


ensure_chromium_and_puppeteer_installed = pytest.fixture(scope="session")(
    ensure_chromium_and_puppeteer_installed_impl,
)


def skip_if_claude_out_of_credits(*errors: str) -> None:
    # Match only the API and CLI credit messages on failed calls. Other billing,
    # authentication and rate-limit errors still need the original assertions.
    for error in errors:
        message = error.lower()
        if (
            "your credit balance is too low to access the anthropic api" in message
            or "credit balance is too low · add funds:" in message
            or "credit balance too low" in message
        ):
            # A skipped test exits successfully, so the JUnit failure classifier
            # cannot surface it. Keep provider output and credentials out of logs.
            print("::warning::Claude credits exhausted. Live test skipped.")
            pytest.skip("Claude credits exhausted")


@pytest.mark.parametrize(
    "message",
    [
        "Your credit balance is too low to access the Anthropic API.",
        "Credit balance is too low · Add funds: clau.de/add-funds",
        "Credit balance too low · Add funds: https://platform.claude.com/spending/billing",
    ],
)
def test_claude_credit_errors_skip_live_tests(message, capsys):
    with pytest.raises(pytest.skip.Exception, match="Claude credits exhausted"):
        skip_if_claude_out_of_credits(message)
    assert "::warning::Claude credits exhausted" in capsys.readouterr().out


def test_claude_authentication_errors_do_not_skip_live_tests():
    try:
        skip_if_claude_out_of_credits(
            "API error: authentication_error: invalid x-api-key",
        )
    except pytest.skip.Exception:
        pytest.fail("Invalid credentials must fail the integration test")


@pytest.fixture(scope="session")
def installed_claude_code_prereqs(request):
    """Install Claude Code once without changing the pytest process environment."""
    # Check for credentials before installing the CLI. A configured CLI must
    # actually run to distinguish a rejected credential from exhausted credits.
    if not (
        os.environ.get("ANTHROPIC_API_KEY", "").strip()
        or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
    ):
        pytest.skip("Claude Code requires ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN")

    return request.getfixturevalue("installed_claude_code_cli")


@pytest.fixture(scope="session")
def installed_claude_code_cli(tmp_path_factory):
    from abxpkg import BinProvider
    from abx_plugins.plugins.base.utils import load_required_binary_from_config

    env = os.environ.copy()
    env["ABXPKG_LIB_DIR"] = env.get("ABXPKG_LIB_DIR") or str(
        tmp_path_factory.mktemp("claudecode_test_lib"),
    )
    env["CRAWL_DIR"] = str(tmp_path_factory.mktemp("claudecode_test_data"))
    env["CLAUDECODE_ENABLED"] = "true"

    lib_dir = Path(env["ABXPKG_LIB_DIR"])
    lib_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lib_dir / ".claudecode_install.lock"

    try:
        with lock_path.open("w") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)

            binary_name = env.get("CLAUDECODE_BINARY", "claude")
            loaded = load_required_binary_from_config(
                binary_name,
                CLAUDECODE_CONFIG,
                global_config=env,
                environ=env,
                install=True,
            )
    except Exception as exc:
        raise AssertionError(f"Claude Code CLI install via abxpkg failed: {exc}")

    claude_bin = str(loaded.loaded_abspath or "")
    if not claude_bin or not Path(claude_bin).exists():
        raise AssertionError(
            f"Claude Code binary not found after abxpkg install: {claude_bin}",
        )

    provider = loaded.loaded_binprovider
    exec_env = (
        BinProvider.build_exec_env(providers=[provider], base_env=env)
        if provider is not None
        else env
    )
    exec_env["CLAUDECODE_BINARY"] = claude_bin

    # The provider's environment belongs to the CLI subprocess. The Claude
    # hook also builds it on invocation, after the other fixtures have run.
    result = subprocess.run(
        [claude_bin, "--version"],
        capture_output=True,
        text=True,
        env=exec_env,
        timeout=10,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"'claude --version' failed (rc={result.returncode}): {result.stderr}",
        )

    # A session-wide copy of PATH and NODE_PATH replaces Chrome's Puppeteer
    # installation when Claude was installed first. Replaying HOME and CRAWL_DIR
    # also undoes per-test isolation. Share only the Claude settings.
    return claude_bin, {
        "CLAUDECODE_BINARY": claude_bin,
        "CLAUDECODE_ENABLED": env["CLAUDECODE_ENABLED"],
    }


def test_claude_code_keeps_chrome_module_paths(
    installed_claude_code_cli,
    ensure_chrome_test_prereqs,
    isolated_test_env,
):
    # Cleanup installs Claude before Chrome and invokes both in the same test.
    # Checking the CLI and loading Puppeteer need no paid API call.
    claude_bin, overrides = installed_claude_code_cli
    env = {**os.environ, **overrides}
    subprocess.run([claude_bin, "--version"], check=True, env=env)
    subprocess.run(
        [env["NODE_BINARY"], "-p", "require.resolve('puppeteer')"],
        check=True,
        env=env,
    )
    for key in ("PATH", "NODE_PATH", "NODE_MODULES_DIR", "PNPM_HOME"):
        assert env[key] == os.environ[key]
    assert Path(env["HOME"]) == isolated_test_env["home"]
    assert Path(env["CRAWL_DIR"]) == isolated_test_env["crawl"]


@pytest.fixture
def ensure_claude_code_prereqs(
    installed_claude_code_prereqs,
) -> Iterator[str]:
    """Project Claude's execution environment only into each dependent test."""
    claude_bin, exec_env = installed_claude_code_prereqs
    original = {key: os.environ.get(key) for key in exec_env}
    os.environ.update(exec_env)
    try:
        yield claude_bin
    finally:
        for key, value in original.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@pytest.fixture(scope="session")
def ensure_anthropic_api_key():
    """Ensure ANTHROPIC_API_KEY is set.

    Used by plugins that call the Anthropic API directly (e.g. claudechrome).
    """
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not api_key:
        pytest.skip("Anthropic API requires ANTHROPIC_API_KEY")
    return api_key
