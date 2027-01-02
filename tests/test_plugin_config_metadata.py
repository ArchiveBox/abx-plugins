# ci-runner: hosted
# This resolves every plugin's pnpm dependencies. Installing Claude Code
# can exhaust a shared worker's 2 GiB limit before validation completes.
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, cast

from abx_plugins.plugins.base.testing import (
    get_hydrated_required_binaries,
    install_required_binary_from_config,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGINS_ROOT = REPO_ROOT / "abx_plugins" / "plugins"
REQUIRED_METADATA_FIELDS = ("name", "title", "description")


def _iter_plugin_dirs() -> list[Path]:
    return sorted(
        path
        for path in PLUGINS_ROOT.iterdir()
        if path.is_dir() and path.name != "__pycache__"
    )


def _is_non_empty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def test_hook_memory_defaults_keep_shared_chrome_exempt() -> None:
    from abx_plugins.plugins.base.utils import load_config

    ordinary = load_config(PLUGINS_ROOT / "parse_txt_urls" / "config.json", environ={})
    chrome = load_config(PLUGINS_ROOT / "chrome" / "config.json", environ={})
    assert ordinary.MEMORY_LIMIT == 2 * 1024**3
    assert chrome.MEMORY_LIMIT == ordinary.MEMORY_LIMIT
    assert chrome.CHROME_MEMORY_LIMIT == 0
    assert ordinary.MEMORY_MIN_FREE == 512 * 1024**2
    assert chrome.MEMORY_MIN_FREE == ordinary.MEMORY_MIN_FREE
    configured = load_config(
        PLUGINS_ROOT / "chrome" / "config.json",
        environ={"CHROME_MEMORY_LIMIT": "1234", "MEMORY_MIN_FREE": "0"},
    )
    assert configured.CHROME_MEMORY_LIMIT == 1234
    assert configured.MEMORY_MIN_FREE == 0


def test_every_plugin_has_config_json_with_required_metadata() -> None:
    failures: list[str] = []

    for plugin_dir in _iter_plugin_dirs():
        config_path = plugin_dir / "config.json"
        plugin_name = plugin_dir.name

        if not config_path.exists():
            failures.append(f"{plugin_name}: missing config.json")
            continue

        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as err:
            failures.append(f"{plugin_name}: invalid JSON in config.json ({err})")
            continue

        for field in REQUIRED_METADATA_FIELDS:
            if field not in config:
                failures.append(f"{plugin_name}: missing top-level field {field!r}")

        if config.get("name") != plugin_name:
            failures.append(f"{plugin_name}: 'name' must match the plugin directory")
        if "snapshot_display_name" in config:
            failures.append(f"{plugin_name}: use 'title' for the card label")
        title = config.get("title")
        if not _is_non_empty_string(title):
            failures.append(f"{plugin_name}: 'title' must be a non-empty string")

        description = config.get("description")
        if not _is_non_empty_string(description):
            failures.append(f"{plugin_name}: 'description' must be a non-empty string")

        for field in ("required_plugins", "output_mimetypes"):
            value = config.get(field, [])
            if not isinstance(value, list):
                failures.append(f"{plugin_name}: {field!r} must be a list")
                continue
            if any(not _is_non_empty_string(item) for item in value):
                failures.append(
                    f"{plugin_name}: {field!r} must contain only non-empty strings",
                )

        required_binaries = config.get("required_binaries", [])
        if not isinstance(required_binaries, list):
            failures.append(f"{plugin_name}: 'required_binaries' must be a list")
        else:
            for index, item in enumerate(required_binaries):
                label = f"{plugin_name}: required_binaries[{index}]"
                if not isinstance(item, dict):
                    failures.append(f"{label} must be an object")
                    continue
                item_dict = cast(dict[str, Any], item)
                required_keys = {"name", "binproviders", "min_version"}
                missing_keys = required_keys - item_dict.keys()
                if missing_keys:
                    failures.append(f"{label} missing keys: {sorted(missing_keys)!r}")
                if not _is_non_empty_string(item_dict.get("name")):
                    failures.append(f"{label}.name must be a non-empty string")
                if not _is_non_empty_string(item_dict.get("binproviders")):
                    failures.append(f"{label}.binproviders must be a non-empty string")
                for field in ("min_version", "max_version"):
                    version = item_dict.get(field)
                    if version is not None and not _is_non_empty_string(version):
                        failures.append(
                            f"{label}.{field} must be null or a non-empty string",
                        )
                if "overrides" in item_dict and not isinstance(
                    item_dict["overrides"],
                    dict,
                ):
                    failures.append(f"{label}.overrides must be an object when present")

        required_plugins = config.get("required_plugins", [])
        if isinstance(required_plugins, list):
            for dependency in required_plugins:
                if dependency == plugin_name:
                    failures.append(
                        f"{plugin_name}: 'required_plugins' must not include itself",
                    )
                elif not (PLUGINS_ROOT / dependency).is_dir():
                    failures.append(
                        f"{plugin_name}: 'required_plugins' references unknown plugin {dependency!r}",
                    )

    assert not failures, "Plugin config metadata validation failed:\n" + "\n".join(
        failures,
    )


def test_plugin_presentation_metadata_is_generic_and_well_formed() -> None:
    failures: list[str] = []
    visible_orders: set[tuple[str, int]] = set()
    for plugin_dir in _iter_plugin_dirs():
        config = json.loads((plugin_dir / "config.json").read_text(encoding="utf-8"))
        category = config.get("category", "")
        display_order = config.get("display_order", 1000)
        hidden = config.get("hidden", False)
        auto_run = config.get("x-auto-run", True)
        if not isinstance(category, str):
            failures.append(f"{plugin_dir.name}: category must be a string")
        if not isinstance(display_order, int) or isinstance(display_order, bool):
            failures.append(f"{plugin_dir.name}: display_order must be an integer")
        if not isinstance(hidden, bool):
            failures.append(f"{plugin_dir.name}: hidden must be a boolean")
        if not isinstance(auto_run, bool):
            failures.append(f"{plugin_dir.name}: x-auto-run must be a boolean")
        if not hidden and isinstance(category, str) and isinstance(display_order, int):
            key = (category, display_order)
            if key in visible_orders:
                failures.append(
                    f"{plugin_dir.name}: duplicate visible category/display_order {key!r}",
                )
            visible_orders.add(key)

    assert not failures, (
        "Plugin presentation metadata validation failed:\n" + "\n".join(failures)
    )


def test_plugin_settings_categories() -> None:
    for name, category in (
        ("autotag", "metadata"),
        ("autosummary", "metadata"),
        ("opentimestamps", "metadata"),
        ("pdftoppm", "postprocessing"),
    ):
        config = json.loads((PLUGINS_ROOT / name / "config.json").read_text())
        assert config["category"] == category, name

    # The editor and the snapshot stack use separate ordering fields.
    for order, name in enumerate(("ytdlp", "shazam", "whosampled"), start=40):
        config = json.loads((PLUGINS_ROOT / name / "config.json").read_text())
        assert config["category"] == "media"
        assert config["snapshot_output_group"] == "embedded_media"
        assert config["display_order"] == config["snapshot_output_order"] == order


def test_capture_plugin_defaults() -> None:
    from abx_plugins.plugins.base.utils import load_config

    # Check fresh installs and explicit opt-ins locally as well as the real CI job.
    for name in (
        "dom",
        "playwright",
        "stagehand",
        "browserharness",
        "twocaptcha",
        "singlefile",
        "wget",
        "chrome_mhtml",
    ):
        path = PLUGINS_ROOT / name / "config.json"
        defaults = load_config(path, environ={}, hydrate_binaries=False)
        key = f"{name.upper()}_ENABLED"
        assert getattr(defaults, key) is (name == "dom"), name
        enabled = load_config(path, environ={key: "True"}, hydrate_binaries=False)
        assert getattr(enabled, key) is True, name
        if os.environ.get("GITHUB_ACTIONS"):
            ci = load_config(path, hydrate_binaries=False)
            assert getattr(ci, key) is True, name


def test_shazam_and_whosampled_disabled_by_default() -> None:
    # Users should see what leaves their collection before enabling either lookup.
    for name, service in (("shazam", "Shazam.com"), ("whosampled", "WhoSampled.com")):
        notice = (
            f"Sends audio/metadata to a 3rd party service ({service}) to look up music."
        )
        config = json.loads((PLUGINS_ROOT / name / "config.json").read_text())
        enabled = config["properties"][f"{name.upper()}_ENABLED"]
        assert enabled["default"] is False
        for field in (config, enabled):
            assert notice in field["description"].splitlines()


def test_liteparse_display_name() -> None:
    plugin = PLUGINS_ROOT / "liteparse"
    config = json.loads((plugin / "config.json").read_text())
    assert config["title"] == "Liteparse OCR"
    icon = (plugin / "templates/icon.html").read_text()
    assert 'title="Liteparse OCR"' in icon
    assert 'aria-label="Liteparse OCR"' in icon


def test_directory_cards_open_their_output_folders() -> None:
    for plugin, folder, layout in (
        ("liteparse", "liteparse/", "grid"),
        ("responses", "responses/all/", "grid"),
        ("gallerydl", "gallerydl/", "grid"),
        ("caddl", "caddl/files/", "list"),
        ("sourcemaps", "sourcemaps/", "list"),
    ):
        preview = (PLUGINS_ROOT / plugin / "templates/full.html").read_text()
        assert '{% plugin_ui "base" "directory" %}' in preview
        assert f'folder="{folder}" layout="{layout}"' in preview
        assert "snapshot_results" not in preview
        if plugin == "gallerydl":
            assert 'file_type="Images"' in preview


def test_plugin_screenshot_recipes_reference_real_inputs() -> None:
    for plugin_dir in _iter_plugin_dirs():
        config = json.loads((plugin_dir / "config.json").read_text())
        if not (plugin_dir / "screenshot.json").is_file():
            continue
        recipe_path = (plugin_dir / "screenshot.json").resolve()
        assert recipe_path.is_relative_to(plugin_dir.resolve()), plugin_dir.name
        recipe = json.loads(recipe_path.read_text())
        assert recipe.keys() <= {
            "url",
            "wait_for_text",
            "config",
            "view",
            "enabled",
            "outputs",
            "config_overrides",
            "source_config_overrides",
            "output_plugin",
            "importer",
            "library",
            "app_page",
            "diagnostics",
            "output_ready",
            "public_lane",
            "settings_example",
            "wait_for_frame_text",
            "profile",
        }, recipe_path
        assert not (recipe.get("url") and recipe.get("view")), recipe_path
        if "importer" in recipe:
            assert recipe["importer"] in config.get("importers", {}), recipe_path
        assert isinstance(recipe.get("enabled", True), bool), recipe_path
        for key in ("url", "view", "wait_for_text", "wait_for_frame_text"):
            if key in recipe:
                assert _is_non_empty_string(recipe[key]), recipe_path
                assert not any(character in recipe[key] for character in "\n\r|"), (
                    recipe_path
                )
        if "url" in recipe:
            assert recipe["url"].startswith(("https://", "http://")), recipe_path
        if "output_plugin" in recipe:
            assert (PLUGINS_ROOT / recipe["output_plugin"] / "config.json").is_file(), (
                recipe_path
            )
        overrides = recipe.get("config_overrides", {})
        assert isinstance(overrides, dict), recipe_path
        all_properties = {
            key: value
            for directory in _iter_plugin_dirs()
            for key, value in json.loads((directory / "config.json").read_text())
            .get("properties", {})
            .items()
        }
        for key, value in overrides.items():
            assert key in all_properties, (recipe_path, key)
            assert not all_properties[key].get("x-sensitive"), (recipe_path, key)
            assert isinstance(value, (str, int, float, bool, list, dict)), (
                recipe_path,
                key,
            )
        if page := recipe.get("app_page"):
            assert (
                recipe["view"]
                and page["path"].startswith("/")
                and not page["path"].startswith("//")
            ), recipe_path
            assert (plugin_dir / page["source"]).is_file(), recipe_path
            if "port_setting" in page:
                assert (
                    config["properties"][page["port_setting"]]["type"] == "integer"
                ), recipe_path
        library = recipe.get("library", {})
        for key in ("config_overrides", "folder_config", "homepage_config"):
            assert library.get(key, {}).keys() <= config.get("properties", {}).keys(), (
                recipe_path
            )
        if "output_view" in library:
            assert (
                library["model_setting"] in config["properties"]
                and config["default_output_path"]
            ), recipe_path
            assert library["verify"] in {"text", "snapshot_tags"}, recipe_path
        if template := library.get("export_player_template"):
            assert (plugin_dir / "templates" / f"{template}.html").is_file(), (
                recipe_path
            )
        if example := recipe.get("settings_example"):
            assert example["feed"] in config["importers"], recipe_path
            assert example["settings"].keys() <= config.get("properties", {}).keys(), (
                recipe_path
            )
        if "public_lane" in recipe:
            assert recipe.get("url") and _is_non_empty_string(recipe["public_lane"]), (
                recipe_path
            )
        for hook in recipe.get("diagnostics", {}).get("phases", {}).values():
            assert any(plugin_dir.glob(f"{hook}.*")), (recipe_path, hook)
        if ready := recipe.get("output_ready"):
            assert _is_non_empty_string(ready["selector"]) and recipe["outputs"], (
                recipe_path
            )
        scoped = recipe.get("source_config_overrides", {})
        assert isinstance(scoped, dict), recipe_path
        sources = {
            recipe.get("url"),
            *(
                output.get("url", recipe.get("url"))
                for output in recipe.get("outputs", [])
            ),
        }
        assert scoped.keys() <= sources, recipe_path
        for values in scoped.values():
            assert isinstance(values, dict), recipe_path
            assert values.keys() <= {"CHROME_WAIT_FOR"}, recipe_path
            for key, value in values.items():
                assert value in all_properties[key]["enum"], recipe_path
        outputs = recipe.get("outputs", [])
        assert isinstance(outputs, list), recipe_path
        for output in outputs:
            assert isinstance(output, dict), recipe_path
            assert output.keys() <= {"name", "path", "url", "ready"}, recipe_path
            assert _is_non_empty_string(output.get("name")), recipe_path
            assert _is_non_empty_string(output.get("path")), recipe_path
            assert not any(
                char in output["name"] + output["path"] for char in "\r\n|"
            ), recipe_path
            from urllib.parse import urlsplit

            path = urlsplit(output["path"])
            assert (
                not path.scheme and not path.netloc and not path.path.startswith("/")
            ), recipe_path
            assert ".." not in Path(path.path).parts, recipe_path
            if "url" in output:
                assert output["url"].startswith(("http://", "https://")), recipe_path
            if "ready" in output:
                assert _is_non_empty_string(output["ready"]["selector"]), recipe_path
        assert isinstance(recipe.get("config", False), bool), recipe_path
        if recipe.get("config"):
            assert recipe.get("view"), recipe_path
            assert config.get("properties"), recipe_path


def test_required_binary_configs_follow_provider_policy() -> None:
    failures: list[str] = []

    for plugin_dir in _iter_plugin_dirs():
        config_path = plugin_dir / "config.json"
        if not config_path.exists():
            continue
        config = cast(
            dict[str, Any],
            json.loads(config_path.read_text(encoding="utf-8")),
        )
        required_binaries = config.get("required_binaries")
        if not isinstance(required_binaries, list):
            continue
        for index, item in enumerate(required_binaries):
            if not isinstance(item, dict):
                continue
            item = cast(dict[str, Any], item)
            label = f"{plugin_dir.name}: required_binaries[{index}]"
            binproviders = {
                provider.strip()
                for provider in str(item.get("binproviders") or "").split(",")
                if provider.strip()
            }
            raw_overrides = item.get("overrides")
            overrides = (
                cast(dict[str, Any], raw_overrides)
                if isinstance(raw_overrides, dict)
                else {}
            )
            for provider, required in (
                ("pip", "uv"),
                ("npm", "pnpm"),
                ("yarn", "pnpm"),
                ("bun", "pnpm"),
            ):
                if provider in binproviders:
                    failures.append(
                        f"{label}.binproviders must use {required} instead of {provider}",
                    )
                if provider in overrides:
                    failures.append(
                        f"{label}.overrides must use {required} instead of {provider}",
                    )
            if any(
                isinstance(value, dict) and "module_name" in value
                for value in overrides.values()
            ):
                failures.append(f"{label}.overrides must not declare module_name")
            if "pnpm" in binproviders:
                pnpm_overrides = overrides.get("pnpm")
                if not isinstance(pnpm_overrides, dict) or not pnpm_overrides.get(
                    "install_root",
                ):
                    failures.append(
                        f"{label}.overrides.pnpm must declare an isolated install_root",
                    )

    assert not failures, "Plugin provider policy validation failed:\n" + "\n".join(
        failures,
    )


def test_uv_required_cli_binaries_enable_postinstall_scripts() -> None:
    failures: list[str] = []

    for plugin_dir in _iter_plugin_dirs():
        config_path = plugin_dir / "config.json"
        if not config_path.exists():
            continue
        config = cast(
            dict[str, Any],
            json.loads(config_path.read_text(encoding="utf-8")),
        )
        required_binaries = config.get("required_binaries")
        if not isinstance(required_binaries, list):
            continue
        for index, item in enumerate(required_binaries):
            if not isinstance(item, dict):
                continue
            item = cast(dict[str, Any], item)
            binproviders = {
                provider.strip()
                for provider in str(item.get("binproviders") or "").split(",")
                if provider.strip()
            }
            if "uv" not in binproviders:
                continue
            binary_name = _hydrated_binary_name(str(item["name"]), config)
            overrides = item.get("overrides")
            uv_overrides = (
                cast(dict[str, Any], overrides).get("uv")
                if isinstance(overrides, dict)
                else None
            )
            if (
                not isinstance(uv_overrides, dict)
                or uv_overrides.get("postinstall_scripts") is not True
            ):
                failures.append(
                    f"{plugin_dir.name}: required_binaries[{index}] {binary_name!r} uses uv and must set overrides.uv.postinstall_scripts=true",
                )

    assert not failures, (
        "uv-managed CLI required_binaries must install console entrypoint scripts:\n"
        + "\n".join(failures)
    )


def test_required_binary_configs_prefer_hosts_or_declared_managed_runtimes() -> None:
    failures: list[str] = []

    for plugin_dir in _iter_plugin_dirs():
        config_path = plugin_dir / "config.json"
        if not config_path.exists():
            continue
        # Validate the same declaration used for local installs and CI.
        required_binaries = get_hydrated_required_binaries(plugin_dir, env={})
        if not isinstance(required_binaries, list):
            continue
        for index, item in enumerate(required_binaries):
            if not isinstance(item, dict):
                continue
            providers = [
                provider.strip()
                for provider in str(item.get("binproviders") or "").split(",")
                if provider.strip()
            ]
            overrides = item.get("overrides")
            managed_package = False
            for provider in ("uv", "pnpm"):
                provider_overrides = (
                    overrides.get(provider) if isinstance(overrides, dict) else None
                )
                install_args = (
                    provider_overrides.get("install_args")
                    if isinstance(provider_overrides, dict)
                    else None
                )
                package_args = (
                    [
                        package
                        for package in install_args
                        if not str(package).startswith("-")
                    ]
                    if isinstance(install_args, list)
                    else []
                )
                if (
                    providers[:1] == [provider]
                    and isinstance(provider_overrides, dict)
                    and bool(provider_overrides.get("install_root"))
                    and isinstance(install_args, list)
                    and bool(package_args)
                    and all(
                        "==" in str(package)
                        if provider == "uv"
                        else bool(str(package).rpartition("@")[0])
                        for package in package_args
                    )
                ):
                    managed_package = True
                    break
            managed_browser = (
                providers == ["puppeteer"]
                and bool(item.get("min_version"))
                and item.get("min_version") == item.get("max_version")
                and item.get("postinstall_scripts") is True
                and isinstance(overrides, dict)
                and overrides.get("puppeteer", {}).get("install_args")
                == [f"chrome@{item['min_version']}", "--install-deps"]
            )
            if (not providers or providers[0] != "env") and not (
                managed_package or managed_browser
            ):
                failures.append(
                    f"{plugin_dir.name}: required_binaries[{index}] must try env first, pin an isolated package, or declare a versioned managed browser",
                )
            if "apt" in providers:
                apt_index = providers.index("apt")
                for preferred_provider in (
                    "node",
                    "nix",
                    "uv",
                    "pnpm",
                    "puppeteer",
                ):
                    if (
                        preferred_provider in providers
                        and providers.index(preferred_provider) > apt_index
                    ):
                        failures.append(
                            f"{plugin_dir.name}: required_binaries[{index}] must try {preferred_provider} before apt",
                        )
                if "brew" in providers and providers.index("brew") < apt_index:
                    failures.append(
                        f"{plugin_dir.name}: required_binaries[{index}] must try native apt before brew",
                    )

    assert not failures, (
        "Plugin host binary preference validation failed:\n"
        + "\n".join(
            failures,
        )
    )


def _required_binary_names(config: dict[str, Any]) -> set[str]:
    required_binaries = config.get("required_binaries")
    if not isinstance(required_binaries, list):
        return set()
    return {
        str(item.get("name"))
        for item in required_binaries
        if isinstance(item, dict) and _is_non_empty_string(item.get("name"))
    }


def test_plugins_do_not_duplicate_required_plugin_binaries() -> None:
    configs: dict[str, dict[str, Any]] = {}
    failures: list[str] = []

    for plugin_dir in _iter_plugin_dirs():
        config_path = plugin_dir / "config.json"
        if not config_path.exists():
            continue
        configs[plugin_dir.name] = cast(
            dict[str, Any],
            json.loads(config_path.read_text(encoding="utf-8")),
        )

    for plugin_name, config in configs.items():
        required_plugins = config.get("required_plugins")
        if not isinstance(required_plugins, list):
            continue

        own_binary_names = _required_binary_names(config)
        for dependency_name in required_plugins:
            dependency_config = configs.get(str(dependency_name))
            if not dependency_config:
                continue
            duplicated = own_binary_names & _required_binary_names(dependency_config)
            for binary_name in sorted(duplicated):
                failures.append(
                    f"{plugin_name}: required_binaries duplicates {binary_name!r} from required plugin {dependency_name!r}",
                )

    assert not failures, (
        "Plugin configs must inherit upstream plugin binaries through required_plugins:\n"
        + "\n".join(failures)
    )


def _hydrated_binary_name(name: str, config: dict[str, Any]) -> str:
    if not (name.startswith("{") and name.endswith("}")):
        return name
    key = name[1:-1]
    prop = (config.get("properties") or {}).get(key)
    default = prop.get("default") if isinstance(prop, dict) else None
    return default if isinstance(default, str) and default else name


def test_pnpm_required_binaries_resolve_through_plugin_config() -> None:
    failures: list[str] = []

    for plugin_dir in _iter_plugin_dirs():
        config_path = plugin_dir / "config.json"
        if not config_path.exists():
            continue
        config = cast(
            dict[str, Any],
            json.loads(config_path.read_text(encoding="utf-8")),
        )
        required_binaries = config.get("required_binaries")
        if not isinstance(required_binaries, list):
            continue
        for index, item in enumerate(required_binaries):
            if not isinstance(item, dict):
                continue
            item = cast(dict[str, Any], item)
            binproviders = {
                provider.strip()
                for provider in str(item.get("binproviders") or "").split(",")
                if provider.strip()
            }
            if "pnpm" not in binproviders:
                continue
            binary_name = _hydrated_binary_name(str(item["name"]), config)
            overrides = item.get("overrides")
            pnpm_overrides = (
                overrides.get("pnpm") if isinstance(overrides, dict) else None
            )
            if "min_release_age" in item and (
                not isinstance(pnpm_overrides, dict)
                or pnpm_overrides.get("min_release_age") != item["min_release_age"]
            ):
                failures.append(
                    f"{plugin_dir.name}: required_binaries[{index}] {binary_name!r} must preserve min_release_age in overrides.pnpm",
                )
                continue
            try:
                loaded = install_required_binary_from_config(plugin_dir, binary_name)
            except Exception as err:
                failures.append(
                    f"{plugin_dir.name}: required_binaries[{index}] {binary_name!r} failed to resolve via config: {type(err).__name__}: {err}",
                )
                continue
            abspath = loaded.abspath
            if not abspath:
                failures.append(
                    f"{plugin_dir.name}: required_binaries[{index}] {binary_name!r} resolved without an abspath",
                )
                continue
            if not Path(abspath).exists():
                failures.append(
                    f"{plugin_dir.name}: required_binaries[{index}] {binary_name!r} abspath does not exist: {abspath}",
                )

    assert not failures, "pnpm required binary config resolution failed:\n" + "\n".join(
        failures,
    )


def test_plugin_modules_do_not_import_hosts():
    import ast

    forbidden = {"archivebox", "abx_dl"}
    failures = []
    for path in PLUGINS_ROOT.rglob("*.py"):
        if (
            "tests" in path.parts
            or path.name == "conftest.py"
            or path.name.endswith("_cases.py")
        ):
            continue
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            names = (
                [node.module]
                if isinstance(node, ast.ImportFrom) and node.level == 0
                else [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else []
            )
            for name in names:
                if name and name.split(".", 1)[0] in forbidden:
                    failures.append(
                        f"{path.relative_to(REPO_ROOT)}:{node.lineno}: {name}",
                    )
    assert not failures, "\n".join(failures)


def test_opencode_provider_schema_reaches_only_declared_hook_consumers() -> None:
    from abx_plugins.plugins.base.utils import load_config

    provider_keys = {
        "OPENAI_COMPATIBLE_BASE_URL": "http://localhost:8080/v1",
        "OPENAI_COMPATIBLE_API_KEY": "local-marker",
        "OPENCODE_MODEL": "openai-compatible/Qwen/Qwen3-8B",
        "OPENAI_API_KEY": "synthetic-openai-marker",
        "ANTHROPIC_API_KEY": "synthetic-anthropic-marker",
    }
    schema = PLUGINS_ROOT / "opencode_providers" / "config.json"
    manifest = json.loads(schema.read_text())
    assert manifest["title"] == "LLM Provider API Keys"
    assert manifest["hidden"] and manifest["x-auto-run"] is False
    assert "required_binaries" not in manifest and not list(schema.parent.glob("on_*"))
    for plugin, expected in (
        ("browserharness", set(provider_keys)),
        ("stagehand", set(provider_keys)),
        ("autosummary", set(provider_keys)),
        ("autotag", set(provider_keys)),
        ("importers_browser", set(provider_keys)),
        ("claudecode", {"ANTHROPIC_API_KEY"}),
        ("claudechrome", {"ANTHROPIC_API_KEY"}),
        ("opencode", set()),
        ("screenshot", set()),
        ("importer_search", set()),
    ):
        config = load_config(
            PLUGINS_ROOT / plugin / "config.json",
            environ=provider_keys,
            hydrate_binaries=False,
            hydrate_user_agent=False,
        ).model_dump()
        assert expected == provider_keys.keys() & config.keys(), plugin
        assert all(config[key] == provider_keys[key] for key in expected), plugin


def test_chrome_accepts_system_chromium_and_installs_stable_chrome() -> None:
    binaries = get_hydrated_required_binaries(PLUGINS_ROOT / "chrome", env={})
    chrome = next(item for item in binaries if item["name"] == "chromium")
    assert chrome["binproviders"] == "env,puppeteer"
    # Accept the browser shipped in ArchiveBox 0.9.77 as well as Debian stable.
    assert chrome["min_version"] == "156.0.0" and not chrome.get("max_version")
    assert chrome["overrides"]["puppeteer"]["install_args"] == [
        "chrome@stable",
        "--install-deps",
    ]


def test_plugins_prefer_compatible_host_binaries() -> None:
    violations = []
    for plugin in _iter_plugin_dirs():
        config = plugin / "config.json"
        if not config.exists():
            continue
        schema = json.loads(config.read_text())
        for key in ("required_binaries", "x-python-dependencies"):
            for binary in schema.get(key, []):
                providers = binary["binproviders"].split(",")
                label = f"{plugin.name}: {binary['name']}"
                if providers[0] != "env":
                    violations.append(f"{label} must check env first")
                # ArchiveWeb.page has a hash-checked worker patch. OpenCode 2
                # does not implement the authenticated 1.x server contract.
                if binary.get("max_version") and binary["name"] not in (
                    "archivewebpage",
                    "{OPENCODE_BINARY}",
                ):
                    violations.append(f"{label} caps compatible host versions")
    assert not violations, violations


def test_plugin_config_omits_redundant_declarations() -> None:
    for plugin_dir in _iter_plugin_dirs():
        config = json.loads((plugin_dir / "config.json").read_text())
        assert (
            not {"app_module", "presentation_module", "screenshot"} & config.keys()
        ), plugin_dir
        for key in (
            "properties",
            "required_plugins",
            "binaries",
            "required_binaries",
            "output_mimetypes",
        ):
            if key in config:
                assert config[key], (plugin_dir, key)


def test_viewer_without_settings_inherits_only_base_settings() -> None:
    from abx_plugins.plugins.base.utils import load_config

    base, viewer = (
        load_config(
            PLUGINS_ROOT / name / "config.json",
            environ={},
            hydrate_binaries=False,
        )
        for name in ("base", "vidgrid")
    )
    assert "properties" not in json.loads(
        (PLUGINS_ROOT / "vidgrid/config.json").read_text(),
    )
    assert type(viewer).model_fields.keys() == type(base).model_fields.keys()


def test_saved_file_consumers_do_not_require_browser_capture() -> None:
    # These hooks consume saved artifacts from whichever producer the caller
    # selected, including captures made before this invocation.
    for name in (
        "defuddle",
        "readability",
        "mercury",
        "htmltotext",
        "trafilatura",
        "pdftoppm",
    ):
        config = json.loads((PLUGINS_ROOT / name / "config.json").read_text())
        assert "required_plugins" not in config, name
        assert not config.get("required_plugin_fallbacks"), name
