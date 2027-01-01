import json
import os
import subprocess
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import (
    assert_isolated_snapshot_env,
    install_required_binary_from_config,
)
from abx_plugins.plugins.base.utils import (
    BASE_CONFIG_PATH,
    build_binproviders,
    build_config_model,
    load_config,
    resolve_plugin_configs,
)


CHROME_CONFIG = (
    Path(__file__).parents[1] / "abx_plugins" / "plugins" / "chrome" / "config.json"
)


def test_assert_isolated_snapshot_env_allows_separate_sibling_dirs(
    tmp_path: Path,
) -> None:
    env = {
        "HOME": str(tmp_path / "home"),
        "SNAP_DIR": str(tmp_path / "snap"),
        "ABXPKG_LIB_DIR": str(tmp_path / "lib"),
        "PERSONAS_DIR": str(tmp_path / "personas"),
    }

    assert_isolated_snapshot_env(env)


def test_assert_isolated_snapshot_env_rejects_nested_home_and_snap(
    tmp_path: Path,
) -> None:
    with pytest.raises(AssertionError, match="HOME must not be nested under SNAP_DIR"):
        assert_isolated_snapshot_env(
            {
                "HOME": str(tmp_path / "snap" / "home"),
                "SNAP_DIR": str(tmp_path / "snap"),
            },
        )


def test_assert_isolated_snapshot_env_allows_ambient_home_ancestor_of_snap(
    tmp_path: Path,
) -> None:
    assert_isolated_snapshot_env(
        {
            "HOME": str(tmp_path),
            "SNAP_DIR": str(tmp_path / "snap"),
        },
    )


def test_load_config_preserves_resolved_runtime_dirs_over_schema_defaults(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    crawl_dir = tmp_path / "crawl"
    snap_dir = tmp_path / "snap"
    runtime_dir = tmp_path / "runtime"

    config = load_config(
        CHROME_CONFIG,
        global_config={
            "DATA_DIR": str(data_dir),
            "CRAWL_DIR": str(crawl_dir),
            "SNAP_DIR": str(snap_dir),
            "TMP_DIR": str(runtime_dir),
        },
        environ={},
        user_config={},
    )

    assert config.DATA_DIR == str(data_dir)
    assert config.CRAWL_DIR == str(crawl_dir)
    assert config.SNAP_DIR == str(snap_dir)
    assert config.TMP_DIR == str(runtime_dir)


def test_plugin_config_fallbacks_only_propagate_explicit_values() -> None:
    schemas = {
        "base": {
            "properties": {
                "TIMEOUT": {"type": "integer", "default": 60},
            },
        },
        "claudecode": {
            "properties": {
                "CLAUDECODE_TIMEOUT": {
                    "type": "integer",
                    "default": 120,
                    "x-fallback": "TIMEOUT",
                },
            },
        },
        "claudecodecleanup": {
            "properties": {
                "CLAUDECODECLEANUP_TIMEOUT": {
                    "type": "integer",
                    "default": 180,
                    "x-fallback": "CLAUDECODE_TIMEOUT",
                },
            },
        },
    }

    defaults = resolve_plugin_configs(
        schemas,
        global_config={"TIMEOUT": 60},
        user_config={},
        environ={},
    )
    global_override = resolve_plugin_configs(
        schemas,
        global_config={"TIMEOUT": 90},
        user_config={"TIMEOUT": "90"},
        environ={},
    )
    plugin_override = resolve_plugin_configs(
        schemas,
        user_config={"CLAUDECODE_TIMEOUT": "150"},
        environ={},
    )

    assert defaults["base"]["TIMEOUT"] == 60
    assert defaults["claudecode"]["CLAUDECODE_TIMEOUT"] == 120
    assert defaults["claudecodecleanup"]["CLAUDECODECLEANUP_TIMEOUT"] == 180
    assert global_override["claudecode"]["CLAUDECODE_TIMEOUT"] == 90
    assert global_override["claudecodecleanup"]["CLAUDECODECLEANUP_TIMEOUT"] == 90
    assert plugin_override["claudecode"]["CLAUDECODE_TIMEOUT"] == 150
    assert plugin_override["claudecodecleanup"]["CLAUDECODECLEANUP_TIMEOUT"] == 150


def test_plugin_config_values_reach_plugins_resolved_before_their_source() -> None:
    # Schemas resolve in sorted order, so "aaa" runs before "zzz" produces the
    # explicit fallback and placeholder values it depends on; only a later pass
    # can deliver them, so that pass must re-resolve "aaa".
    schemas = {
        "aaa": {
            "properties": {
                "AAA_TIMEOUT": {
                    "type": "integer",
                    "default": 10,
                    "x-fallback": "ZZZ_TIMEOUT",
                },
                "AAA_URL": {"type": "string", "default": "http://{ZZZ_HOST}/aaa"},
            },
        },
        "base": {
            "properties": {
                "TIMEOUT": {"type": "integer", "default": 60},
            },
        },
        "zzz": {
            "properties": {
                "ZZZ_TIMEOUT": {
                    "type": "integer",
                    "default": 30,
                    "x-fallback": "TIMEOUT",
                },
                "ZZZ_HOST": {"type": "string", "default": "zzz.local"},
            },
        },
    }

    defaults = resolve_plugin_configs(schemas, user_config={}, environ={})
    overridden = resolve_plugin_configs(
        schemas,
        user_config={"TIMEOUT": "90", "ZZZ_HOST": "archive.example"},
        environ={},
    )
    # ArchiveBox seeds global_config with already-resolved values, so in these
    # cases the later pass changes no value "aaa" itself reads except one: either
    # ZZZ_TIMEOUT only becoming explicit, or ZZZ_HOST only appearing for the
    # placeholder. Each alone must still re-resolve "aaa".
    seeded_explicit = resolve_plugin_configs(
        schemas,
        global_config={
            "AAA_TIMEOUT": 10,
            "AAA_URL": "http://zzz.local/aaa",
            "TIMEOUT": 90,
            "ZZZ_HOST": "zzz.local",
            "ZZZ_TIMEOUT": 90,
        },
        user_config={"TIMEOUT": "90"},
        environ={},
    )
    seeded_placeholder = resolve_plugin_configs(
        schemas,
        global_config={
            "AAA_TIMEOUT": 10,
            "AAA_URL": "http://{ZZZ_HOST}/aaa",
            "TIMEOUT": 60,
            "ZZZ_TIMEOUT": 30,
        },
        user_config={},
        environ={},
    )

    assert defaults["aaa"] == {"AAA_TIMEOUT": 10, "AAA_URL": "http://zzz.local/aaa"}
    assert defaults["zzz"] == {"ZZZ_TIMEOUT": 30, "ZZZ_HOST": "zzz.local"}
    assert overridden["aaa"] == {
        "AAA_TIMEOUT": 90,
        "AAA_URL": "http://archive.example/aaa",
    }
    assert overridden["zzz"] == {"ZZZ_TIMEOUT": 90, "ZZZ_HOST": "archive.example"}
    assert seeded_explicit["aaa"] == {
        "AAA_TIMEOUT": 90,
        "AAA_URL": "http://zzz.local/aaa",
    }
    assert seeded_placeholder["aaa"] == {
        "AAA_TIMEOUT": 10,
        "AAA_URL": "http://zzz.local/aaa",
    }


@pytest.mark.parametrize(
    ("plugin", "overrides", "expected"),
    [
        ("figma", {}, {"TIMEOUT": 60, "FIGMA_TIMEOUT": 120}),
        ("title", {}, {"TIMEOUT": 60, "TITLE_TIMEOUT": 30}),
        ("chrome", {}, {"CHROME_SANDBOX": True}),
        *[
            ("chrome", {"IN_DOCKER": value}, {"CHROME_SANDBOX": sandbox})
            for sandbox, values in (
                (False, ("1", "true", "YES", "on")),
                (True, ("0", "false", "NO", "off")),
            )
            for value in values
        ],
        (
            "title",
            {"IN_DOCKER": "true", "CHROME_SANDBOX": "true"},
            {"CHROME_SANDBOX": True},
        ),
        (
            "chrome",
            {"IN_DOCKER": "false", "CHROME_SANDBOX": "false"},
            {"CHROME_SANDBOX": False},
        ),
        (
            "wget",
            {"COOKIES_FILE": "cookies.txt"},
            {"COOKIES_FILE": "cookies.txt", "WGET_COOKIES_FILE": "cookies.txt"},
        ),
        ("figma", {"TIMEOUT": "90"}, {"TIMEOUT": 90, "FIGMA_TIMEOUT": 90}),
        ("figma", {"FIGMA_TIMEOUT": "45"}, {"TIMEOUT": 60, "FIGMA_TIMEOUT": 45}),
        (
            "figma",
            {"TIMEOUT": "90", "FIGMA_TIMEOUT": "45"},
            {"TIMEOUT": 90, "FIGMA_TIMEOUT": 45},
        ),
        (
            "chrome",
            {"TIMEOUT": "90"},
            {"TIMEOUT": 90, "CHROME_TIMEOUT": 90, "CHROME_PAGELOAD_TIMEOUT": 90},
        ),
        (
            "chrome",
            {"TIMEOUT": "90", "CHROME_TIMEOUT": "45"},
            {"TIMEOUT": 90, "CHROME_TIMEOUT": 45, "CHROME_PAGELOAD_TIMEOUT": 45},
        ),
    ],
)
def test_js_config_fallbacks_match_python_explicit_override_contract(
    tmp_path: Path,
    plugin: str,
    overrides: dict[str, str],
    expected: dict[str, int | str],
) -> None:
    config_path = CHROME_CONFIG.parent.parent / plugin / "config.json"
    node = install_required_binary_from_config(
        CHROME_CONFIG.parent,
        "node",
        env={**os.environ, "ABXPKG_LIB_DIR": str(tmp_path / "dependencies")},
    )
    assert node and node.loaded_abspath
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "TIMEOUT",
            "CHROME_TIMEOUT",
            "CHROME_PAGELOAD_TIMEOUT",
            "IN_DOCKER",
            *expected,
        }
    }
    env.update(overrides)
    result = subprocess.run(
        [
            str(node.loaded_abspath),
            "-e",
            "const {loadConfig} = require(process.argv[1]);"
            "console.log(JSON.stringify(loadConfig(process.argv[2])));",
            str(CHROME_CONFIG.parent.parent / "base" / "utils.js"),
            str(config_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    js_config = json.loads(result.stdout)
    python_config = load_config(
        config_path,
        environ=overrides,
        user_config={},
        hydrate_binaries=False,
    )
    assert {key: getattr(python_config, key) for key in expected} == expected
    assert {key: js_config[key] for key in expected} == expected


def test_js_config_reloads_changed_environment(tmp_path: Path) -> None:
    node = install_required_binary_from_config(
        CHROME_CONFIG.parent,
        "node",
        env={**os.environ, "ABXPKG_LIB_DIR": str(tmp_path / "dependencies")},
    )
    assert node and node.loaded_abspath
    # Reuse the same Node process and schema so every change exercises the cache.
    subprocess.run(
        [
            str(node.loaded_abspath),
            "-e",
            """
const assert = require("node:assert/strict");
const { loadConfig, getEnvInt } = require(process.argv[1]);
const chrome = () => loadConfig(process.argv[2]);
const env = process.env;
delete env.CHROME_SANDBOX;
env.IN_DOCKER = "true";
assert.equal(chrome().CHROME_SANDBOX, false);
env.CHROME_SANDBOX = "true";
assert.equal(chrome().CHROME_SANDBOX, true);
delete env.CHROME_SANDBOX;
assert.equal(chrome().CHROME_SANDBOX, false);
env.IN_DOCKER = "false";
assert.equal(chrome().CHROME_SANDBOX, true);
delete env.CHROME_ARGS_EXTRA;
env.CHROME_EXTRA_ARGS = '["--enable-gpu"]';
assert.deepEqual(chrome().CHROME_ARGS_EXTRA, ["--enable-gpu"]);
env.CHROME_ARGS_EXTRA = "[]";
assert.deepEqual(chrome().CHROME_ARGS_EXTRA, []);
delete env.CHROME_TIMEOUT;
delete env.CHROME_PAGELOAD_TIMEOUT;
env.TIMEOUT = "45";
assert.equal(chrome().CHROME_PAGELOAD_TIMEOUT, 45);
assert.equal(getEnvInt("TIMEOUT"), 45);
env.TIMEOUT = "90";
assert.equal(getEnvInt("TIMEOUT"), 90);
assert.equal(chrome().CHROME_PAGELOAD_TIMEOUT, 90);
""",
            str(BASE_CONFIG_PATH.parent / "utils.js"),
            str(CHROME_CONFIG),
        ],
        check=True,
    )


def test_chromewebstore_provider_derives_extensions_dir_from_lib_dir(
    tmp_path: Path,
) -> None:
    lib_dir = tmp_path / "lib"

    resolved = resolve_plugin_configs(
        {
            "base": json.loads(BASE_CONFIG_PATH.read_text()),
            "chrome": json.loads(CHROME_CONFIG.read_text()),
        },
        global_config={"ABXPKG_LIB_DIR": str(lib_dir)},
        user_config={},
        environ={},
    )
    provider = build_binproviders(
        "chromewebstore",
        config=resolved["chrome"],
        environ={"ABXPKG_LIB_DIR": str(lib_dir)},
    )[0]

    assert provider.ENV["CHROMEWEBSTORE_EXTENSIONS_DIR"] == str(
        lib_dir / "chromewebstore" / "extensions",
    )


def test_chromewebstore_provider_honors_specific_install_root(
    tmp_path: Path,
) -> None:
    lib_dir = tmp_path / "lib"
    extensions_root = tmp_path / "isolated-chromewebstore"
    config = {
        "ABXPKG_LIB_DIR": str(lib_dir),
        "ABXPKG_CHROMEWEBSTORE_ROOT": str(extensions_root),
    }

    provider = build_binproviders(
        "chromewebstore",
        config=config,
        environ=config,
    )[0]

    assert provider.install_root == extensions_root
    assert provider.ENV["CHROMEWEBSTORE_EXTENSIONS_DIR"] == str(
        extensions_root / "extensions",
    )


def test_build_binproviders_scopes_env_provider_to_lib_dir(
    tmp_path: Path,
) -> None:
    lib_dir = tmp_path / "lib"
    ambient_bin = tmp_path / "ambient-bin"
    ambient_bin.mkdir()

    providers = build_binproviders(
        "env,pnpm",
        config={"ABXPKG_LIB_DIR": str(lib_dir), "PATH": str(ambient_bin)},
        environ={"ABXPKG_LIB_DIR": str(lib_dir), "PATH": str(ambient_bin)},
    )

    by_name = {provider.name: provider for provider in providers}
    by_name["env"].setup_PATH()
    by_name["pnpm"].setup_PATH()

    assert by_name["env"].install_root == lib_dir / "env"
    assert by_name["env"].PATH.split(os.pathsep)[:2] == [
        str(lib_dir / "env" / "bin"),
        str(ambient_bin),
    ]
    assert by_name["pnpm"].install_root == lib_dir / "pnpm"


def test_build_config_model_infers_typed_fields_from_schema() -> None:
    config_model = build_config_model(
        "BaseConfig",
        {
            "CHROME_ARGS": {
                "type": "array",
                "default": ["--headless"],
                "items": {"type": "string"},
            },
            "ABX_INSTALL_CACHE": {
                "type": "object",
                "default": {},
                "additionalProperties": {"type": "string"},
            },
            "TIMEOUT": {
                "type": "integer",
                "default": 30,
                "minimum": 1,
                "maximum": 60,
            },
            "SCALE": {"type": "number", "default": 0.5, "minimum": 0.1},
            "RESOLUTION": {
                "type": "string",
                "default": "1440,2000",
                "pattern": r"^\d+,\d+$",
            },
            "MODE": {
                "type": "string",
                "default": "snapshot",
                "enum": ["crawl", "snapshot"],
            },
            "ENABLED": {"type": "boolean", "default": True},
        },
    )

    config = config_model.model_validate(
        {
            "CHROME_ARGS": ["--no-first-run"],
            "ABX_INSTALL_CACHE": {"wget": "2026-03-24T00:00:00+00:00"},
            "TIMEOUT": 45,
        },
    )

    payload = config.model_dump(mode="json")
    assert payload["CHROME_ARGS"] == ["--no-first-run"]
    assert payload["ABX_INSTALL_CACHE"] == {
        "wget": "2026-03-24T00:00:00+00:00",
    }
    assert payload["TIMEOUT"] == 45
    assert payload["SCALE"] == 0.5
    assert payload["RESOLUTION"] == "1440,2000"
    assert payload["MODE"] == "snapshot"
    assert payload["ENABLED"] is True

    with pytest.raises(ValueError):
        config_model.model_validate({"TIMEOUT": 0})
    with pytest.raises(ValueError):
        config_model.model_validate({"RESOLUTION": "invalid"})
    with pytest.raises(ValueError):
        config_model.model_validate({"MODE": "invalid"})


def test_load_config_resolves_aliases_to_canonical_fields() -> None:
    config = load_config(
        BASE_CONFIG_PATH.parent.parent / "favicon" / "config.json",
        environ={},
        user_config={"SAVE_FAVICON": "false"},
    )

    assert config.FAVICON_ENABLED is False
    assert "SAVE_FAVICON" not in config.model_dump(mode="json")


def test_load_config_hydrates_chrome_node_binary_from_real_env_provider(
    tmp_path: Path,
) -> None:
    # The env provider can only discover installed binaries. CI images differ;
    # install Node separately so this still tests projection into a fresh lib.
    node = install_required_binary_from_config(
        CHROME_CONFIG.parent,
        "node",
        env={**os.environ, "ABXPKG_LIB_DIR": str(tmp_path / "dependencies")},
    )
    assert node and node.loaded_abspath
    lib_dir = tmp_path / "lib"
    personas_dir = tmp_path / "personas"
    environ = {
        **os.environ,
        "ABXPKG_LIB_DIR": str(lib_dir),
        "NODE_BINARY": "node",
        "PATH": f"{node.loaded_abspath.parent}{os.pathsep}{os.environ.get('PATH', '')}",
    }

    config = load_config(
        CHROME_CONFIG,
        global_config={
            "ABXPKG_LIB_DIR": str(lib_dir),
            "PERSONAS_DIR": str(personas_dir),
        },
        environ=environ,
        user_config={"NODE_BINARY": "node"},
    )

    resolved = Path(config.NODE_BINARY)
    assert resolved == lib_dir / "env" / "bin" / "node"
    assert resolved.is_symlink()
    assert resolved.exists()

    version = subprocess.run(
        [str(resolved), "--version"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert version.returncode == 0, version.stderr


@pytest.mark.parametrize(
    ("key", "value", "error_type"),
    [
        ("CHROME_TIMEOUT", "4", "greater_than_equal"),
        ("CHROME_HEADLESS", "maybe", "bool_parsing"),
        ("CHROME_RESOLUTION", "1440x2000", "string_pattern_mismatch"),
        ("CHROME_ISOLATION", "machine", "enum"),
        ("CHROME_ARGS", "[1]", "string_type"),
    ],
)
def test_chrome_config_rejects_invalid_typed_values(key, value, error_type):
    from pydantic import ValidationError

    schema = json.loads(CHROME_CONFIG.read_text())
    with pytest.raises(ValidationError) as failure:
        resolve_plugin_configs({"chrome": schema}, environ={key: value}, user_config={})
    assert any(
        error["loc"][0] == key and error["type"] == error_type
        for error in failure.value.errors()
    )


def test_chrome_config_preserves_typed_values_and_independent_defaults():
    schema = json.loads(CHROME_CONFIG.read_text())
    resolved = resolve_plugin_configs(
        {"chrome": schema},
        environ={
            "CHROME_TIMEOUT": "25",
            "CHROME_HEADLESS": "false",
            "CHROME_ISOLATION": "snapshot",
        },
        user_config={},
    )["chrome"]
    assert resolved["CHROME_TIMEOUT"] == 25
    assert resolved["CHROME_HEADLESS"] is False
    assert resolved["CHROME_ISOLATION"] == "snapshot"
    resolved["CHROME_ARGS"].append("--disable-gpu")
    fresh = resolve_plugin_configs({"chrome": schema}, environ={}, user_config={})[
        "chrome"
    ]
    assert fresh["CHROME_ARGS"] == schema["properties"]["CHROME_ARGS"]["default"]
    assert fresh["CHROME_ISOLATION"] == "crawl"
