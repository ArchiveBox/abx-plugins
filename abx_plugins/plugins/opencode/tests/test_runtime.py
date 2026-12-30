import json
from pathlib import Path
import signal
import socket
import subprocess

import pytest


def test_opencode_is_opt_in_and_available_to_standalone_runners():
    config = json.loads((Path(__file__).parents[1] / "config.json").read_text())
    assert "x-install-in-docker" not in config
    assert "x-runtimes" not in config
    assert config["x-auto-run"] is False
    assert config["properties"]["OPENCODE_ENABLED"]["default"] is False


@pytest.mark.parametrize(
    "expression,variables",
    [
        # URL builders from the real OpenCode 1.18.30 web entrypoint:
        # assets/index-Kw4ozAkJ.js (SDK transport and protocol discovery).
        (
            "new URL(a.path,e.baseUrl)",
            'const a={path:"/api/health"};const e={baseUrl:base};',
        ),
        ("new URL(n,e.url)", 'const n="/global/health";const e={url:base};'),
    ],
)
@pytest.mark.parametrize(
    "base_path",
    ["", "/admin/agent/opencode", "/admin/agent/opencode/"],
)
def test_opencode_url_builders_preserve_server_base_path(
    expression,
    variables,
    base_path,
):
    from abx_plugins.plugins.opencode import runtime

    rewritten = runtime._rewrite_text(
        expression.encode(),
        "http://127.0.0.1:4096",
    ).decode()
    result = subprocess.run(
        [
            "node",
            "-e",
            f"const base={json.dumps('https://archivebox.example' + base_path)};{variables}console.log({rewritten}.href)",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    endpoint = "/api/health" if "a.path" in expression else "/global/health"
    assert (
        result.stdout.strip()
        == "https://archivebox.example" + base_path.rstrip("/") + endpoint
    )


@pytest.mark.parametrize("mount", ["", "/admin/agent/opencode"])
@pytest.mark.parametrize(
    "expression,path,expected",
    [
        ('v.pathname==="/new-session"', "/new-session", True),
        ('v.pathname==="/new-session"', "/session/ses_123", False),
        ('v.pathname!=="/"', "/", False),
        ('v.pathname!=="/"', "/new-session", True),
        ('v.pathname.startsWith("/api/")', "/api/session", True),
        ('v.pathname.startsWith("/api/")', "/session", False),
    ],
)
def test_opencode_app_path_checks_handle_mount(mount, expression, path, expected):
    from abx_plugins.plugins.opencode import runtime

    # Application expressions from OpenCode's actual index-Kw4ozAkJ.js bundle.
    rewritten = runtime._rewrite_text(
        expression.encode(),
        "http://127.0.0.1:4096",
    ).decode()
    result = subprocess.run(
        [
            "node",
            "-e",
            f"const v={{pathname:{json.dumps(mount + path)}}};console.log(JSON.stringify({rewritten}));",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout) == expected


def test_opencode_native_router_pathname_is_unchanged():
    from abx_plugins.plugins.opencode import runtime

    expression = b'window.location.pathname.replace(/^\\/+/,"/")'
    assert runtime._rewrite_text(expression, "http://127.0.0.1:4096") == expression


def test_opencode_unrecognized_provider_picker_is_unchanged():
    from abx_plugins.plugins.opencode import runtime

    expression = b"return r({id:i.integrationID,methods:s},i.location)"
    assert runtime._rewrite_text(expression, "http://127.0.0.1:4096") == expression


def test_stop_owned_process_falls_back_for_stopped_process_without_dedicated_group():
    from abx_plugins.plugins.opencode import runtime

    process = subprocess.Popen(["sleep", "60"])
    try:
        process.send_signal(signal.SIGSTOP)
        runtime._stop_owned_process(process)
        assert process.returncode == -signal.SIGTERM
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_opencode_state_dir_is_separate_from_workdir(tmp_path):
    from abx_plugins.plugins.opencode import runtime

    workdir = tmp_path / "workdir"
    state_dir = tmp_path / "state"
    settings = runtime._settings(
        {
            "OPENCODE_WORKDIR": str(workdir),
            "OPENCODE_STATE_DIR": str(state_dir),
        },
    )
    runtime._ensure_project_files(settings)

    assert settings["workdir"] == workdir
    assert settings["opencode_dir"] == state_dir
    assert settings["config_home"] == state_dir / "config"
    assert settings["data_home"] == state_dir / "data"
    assert settings["state_home"] == state_dir / "state"
    editable_skill = state_dir / "SKILL.md"
    loaded_skill = (
        state_dir / "config" / "opencode" / "skills" / "archivebox" / "SKILL.md"
    )
    assert editable_skill.exists()
    assert loaded_skill.is_symlink()
    assert loaded_skill.resolve() == editable_skill.resolve()
    assert (
        f"ArchiveBox collection directory: {settings['archivebox_data_dir']}"
        in editable_skill.read_text()
    )
    opencode_config = json.loads(
        (state_dir / "config" / "opencode" / "opencode.jsonc").read_text(),
    )
    assert "model" not in opencode_config
    assert opencode_config["snapshot"] is False
    assert (settings["config_home"] / "opencode/.npmrc").read_text() == "audit=false\n"
    assert not (workdir / ".npmrc").exists()


def test_opencode_ignores_chrome_google_api_key_placeholder(tmp_path):
    from abx_plugins.plugins.opencode import runtime

    settings = runtime._settings({}, tmp_path)
    env = runtime.process_environment(settings, {"GOOGLE_API_KEY": "no"})
    assert "GOOGLE_API_KEY" not in env
    env = runtime.process_environment(settings, {"GOOGLE_API_KEY": "configured"})
    assert env["GOOGLE_API_KEY"] == "configured"


@pytest.mark.parametrize(
    "existing_config",
    [
        '{"model": "anthropic/claude-sonnet-4-5"}\n',
        '{\n  // Keep the administrator-selected model.\n  "model": "anthropic/claude-sonnet-4-5",\n}\n',
        '{\n  // Schema-only files are still user-owned.\n  "$schema": "https://opencode.ai/config.json",\n}\n',
    ],
)
def test_opencode_preserves_existing_config(tmp_path, existing_config):
    from abx_plugins.plugins.opencode import runtime

    state_dir = tmp_path / "state"
    config_path = state_dir / "config" / "opencode" / "opencode.jsonc"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(existing_config)
    npmrc = config_path.with_name(".npmrc")
    npmrc.write_text("audit=true\n")

    runtime._ensure_project_files(
        runtime._settings(
            {
                "OPENCODE_WORKDIR": str(tmp_path / "workdir"),
                "OPENCODE_STATE_DIR": str(state_dir),
            },
        ),
    )

    assert config_path.read_text() == existing_config
    assert npmrc.read_text() == "audit=true\n"


def test_opencode_defaults_to_the_archivebox_collection():
    from abx_plugins.plugins.opencode import runtime

    settings = runtime._settings({})

    assert settings["opencode_dir"] == settings["archivebox_data_dir"] / "opencode"
    assert settings["workdir"] == settings["archivebox_data_dir"]
    assert settings["timeout"] == 120


@pytest.mark.parametrize(
    "prefix",
    [
        'href="',
        "src='",
        'action="',
        'fetch("',
        "EventSource('",
        'url("',
        "url('",
        "url(",
    ],
)
def test_opencode_root_references_are_mounted_once(prefix):
    from abx_plugins.plugins.opencode import runtime

    mounted = f"{prefix}/admin/agent/opencode/file".encode()
    assert (
        runtime._rewrite_text(f"{prefix}/file".encode(), "http://127.0.0.1:4096")
        == mounted
    )
    assert runtime._rewrite_text(mounted, "http://127.0.0.1:4096") == mounted


def test_opencode_rewrites_vite_preload_assets():
    from abx_plugins.plugins.opencode import runtime

    body = b'const BL="modulepreload",UL=function(t){return"/"+t};const icon="/assets/sprite.svg#anthropic"'
    rewritten = runtime._rewrite_text(
        body,
        "http://127.0.0.1:4096",
    ).decode()

    assert 'return"/"+t' not in rewritten
    assert 'return"/admin/agent/opencode/"+t' in rewritten
    assert '"/admin/agent/opencode/assets/sprite.svg#anthropic"' in rewritten


def test_standalone_runtime_does_not_load_host_integration():
    import subprocess
    import sys

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from abx_plugins.plugins.opencode import runtime; assert not any(name == 'archivebox' or name.startswith(('archivebox.', 'django', 'abx_plugins.plugins.opencode.archivebox')) for name in sys.modules)",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_gallery_cli_reports_configuration_error(tmp_path):
    import sys

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "abx_plugins.plugins.opencode.commands.configure-gallery",
        ],
        input=json.dumps(
            {
                "model": "openai/example",
                "config": {"OPENCODE_ENABLED": True, "OPENCODE_HOST": "0.0.0.0"},
                "data_dir": str(tmp_path),
            },
        ),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.strip() == (
        "AI gallery authentication requires a local OpenCode server scoped to its screenshot collection."
    )


@pytest.mark.parametrize("listening", [False, True], ids=["refused", "timed-out"])
def test_opencode_starts_only_when_listener_refuses_connections(
    listening,
    tmp_path,
    monkeypatch,
):
    from abx_plugins.plugins.opencode import runtime

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        if listening:
            listener.listen()

        settings = runtime._settings(
            {"OPENCODE_PORT": listener.getsockname()[1]},
            tmp_path,
        )
        # A bound socket that has never listened can time out on macOS.
        # Release it so this case exercises a genuinely closed port.
        if not listening:
            listener.close()
        monkeypatch.setattr(runtime, "_PROCESS", None)
        monkeypatch.setattr(runtime, "_PROCESS_READY", None)

        def resolve_binary(*_args):
            raise RuntimeError("binary resolution reached")

        monkeypatch.setattr(runtime, "_resolve_binary", resolve_binary)
        ready, error = runtime._ensure_opencode(settings)

        assert not ready
        if listening:
            assert "did not pass the authenticated readiness check" in error
        else:
            assert error == "binary resolution reached"
