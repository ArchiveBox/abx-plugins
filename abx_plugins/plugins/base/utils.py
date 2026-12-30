"""Shared utilities for abx plugins.

Provides common helpers used across multiple plugins:
- Typed config loading from `config.json` with `x-aliases` and `x-fallback`
- JSONL record emission (archive results, installed binaries)
- Atomic file writing (`write_text_atomic`, `write_file_atomic`)
- HTML source discovery (`find_html_source`)
- Sibling plugin output checking (`has_staticfile_output`)

Import directly via the package path::

    from abx_plugins.plugins.base.utils import load_config, get_config
"""

from __future__ import annotations

import base64
import errno
import hashlib
import html
import json
import mmap
import re
from html.parser import HTMLParser
import os
import stat
import sys
import tempfile
import time
from types import GenericAlias
from urllib.parse import quote, unquote, urldefrag, urljoin, urlparse, urlsplit
from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import ExitStack
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, TextIO, cast

if TYPE_CHECKING:
    import urllib.request


# ---------------------------------------------------------------------------
# Shared config resolution
# ---------------------------------------------------------------------------

BASE_CONFIG_PATH = Path(__file__).with_name("config.json")
PLUGINS_DIR = BASE_CONFIG_PATH.parent.parent
PROCESS_EXIT_SKIPPED = 10


def normalize_config_value(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, list):
        return [normalize_config_value(item) for item in value]
    if isinstance(value, dict):
        return {key: normalize_config_value(val) for key, val in value.items()}
    return value


def apply_exec_env(
    exec_env: Mapping[str, str],
    env: MutableMapping[str, str],
) -> None:
    """Apply one execution-time env layer to ``env`` in place.

    Value semantics:
    - ``"value"`` overwrites the existing value
    - ``":value"`` appends to the existing value
    - ``"value:"`` prepends to the existing value
    """

    for key, value in exec_env.items():
        if value.startswith(":"):
            existing = env.get(key, "")
            env[key] = f"{existing}{value}" if existing else value[1:]
        elif value.endswith(":"):
            existing = env.get(key, "")
            env[key] = f"{value}{existing}" if existing else value[:-1]
        else:
            env[key] = value


def _parse_config_value(value: str) -> Any:
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _schema_types(prop: Mapping[str, Any]) -> set[str]:
    raw_type = prop["type"] if "type" in prop else None
    if isinstance(raw_type, str):
        return {raw_type}
    if isinstance(raw_type, list):
        return {str(item) for item in raw_type}
    return set()


def _resolve_config_path(
    config_path: Path | str | None,
    *,
    stack_depth: int = 1,
) -> Path:
    if config_path is None:
        frame = sys._getframe(stack_depth)
        base_utils_path = Path(__file__).resolve()
        while frame:
            caller_file = Path(frame.f_code.co_filename).resolve()
            candidate = caller_file.parent / "config.json"
            if caller_file != base_utils_path and candidate.exists():
                return candidate.resolve()
            frame = frame.f_back
        raise FileNotFoundError("No plugin config.json found for load_config() caller")
    return Path(config_path).resolve()


CONFIG_SCHEMA_DEFAULTS = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "additionalProperties": False,
}


@lru_cache(maxsize=None)
def _load_schema(path: Path) -> dict[str, Any]:
    data = json.loads(path.resolve().read_text())
    return {**CONFIG_SCHEMA_DEFAULTS, **data} if isinstance(data, dict) else {}


def _argv_url() -> str:
    argv = sys.argv[1:]
    for index, arg in enumerate(argv):
        if arg == "--url" and index + 1 < len(argv):
            return str(argv[index + 1]).strip()
        if arg.startswith("--url="):
            return arg.split("=", 1)[1].strip()
    return ""


def _is_snapshot_hook() -> bool:
    return Path(sys.argv[0] or "").name.startswith("on_Snapshot__")


def _maybe_skip_unsupported_snapshot_url(schema: Mapping[str, Any]) -> None:
    url = _argv_url()
    if not (_is_snapshot_hook() and url):
        return
    if url.startswith(("http://", "https://", "file://")):
        return
    record = {
        "type": "ArchiveResult",
        "status": "noresults",
        "output_str": f"unsupported input URL: {url}",
    }
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()
    raise SystemExit(0)


def walk_output_dir(root: Path) -> Iterator[tuple[Path, list[str], list[str]]]:
    """Walk top down like Path.walk, overlapping sibling directory listings."""
    from concurrent.futures import ThreadPoolExecutor

    def listing(directory: Path):
        return next(directory.walk(follow_symlinks=False), None)

    # One listing can take a network round trip on a FUSE mount. Keep a
    # bounded lookahead in traversal order. Only queue children after the
    # caller has pruned dirs, especially for private browser state.
    with ThreadPoolExecutor(max_workers=8) as pool:
        pending = [root]
        reads = {}
        while pending:
            for directory in reversed(pending[-8:]):
                if directory not in reads:
                    reads[directory] = pool.submit(listing, directory)
            entry = reads.pop(pending.pop()).result()
            if entry is None:
                continue
            yield entry
            directory, dirs, _ = entry
            pending.extend(directory / name for name in reversed(dirs))


@lru_cache(maxsize=None)
def _collect_required_schema_path_strs(config_path: Path) -> tuple[str, ...]:
    seen: set[Path] = set()
    paths: list[Path] = []

    def walk(path: Path) -> None:
        resolved = path.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        schema = _load_schema(resolved)
        required_plugins = schema.get("required_plugins") or []
        for required_plugin in (
            required_plugins if isinstance(required_plugins, list) else []
        ):
            required_path = (
                PLUGINS_DIR / str(required_plugin) / "config.json"
            ).resolve()
            if required_path.exists():
                walk(required_path)
        paths.append(resolved)

    walk(config_path.resolve())
    return tuple(str(path) for path in paths)


def _collect_required_schema_paths(config_path: Path) -> list[Path]:
    return [
        Path(path) for path in _collect_required_schema_path_strs(config_path.resolve())
    ]


@lru_cache(maxsize=None)
def _collect_required_binary_records_cached(
    config_path: Path,
) -> tuple[dict[str, Any], ...]:
    records: list[dict[str, Any]] = []
    paths = [BASE_CONFIG_PATH.resolve(), *_collect_required_schema_paths(config_path)]
    for path in paths:
        records.extend(_schema_required_binaries(_load_schema(path)))
    return tuple(records)


def _collect_required_binary_records(config_path: Path) -> list[dict[str, Any]]:
    return [
        dict(record)
        for record in _collect_required_binary_records_cached(config_path.resolve())
    ]


@lru_cache(maxsize=None)
def _build_merged_properties(config_path_str: str) -> tuple[str, dict[str, Any]]:
    config_path = Path(config_path_str)
    root_schema = _load_schema(config_path)
    properties: dict[str, Any] = {}
    paths = [BASE_CONFIG_PATH.resolve(), *_collect_required_schema_paths(config_path)]
    for path in paths:
        properties.update(_schema_properties(_load_schema(path)))
    return str(root_schema.get("title") or "PluginConfig"), properties


def _lookup_raw_value(
    keys: list[str],
    *,
    environ: Mapping[str, str],
    user_config: Mapping[str, str] | None = None,
) -> tuple[Any, bool, bool]:
    for key in keys:
        if key in environ:
            return environ[key], True, False
    if user_config:
        for key in keys:
            if key in user_config:
                return user_config[key], True, True
    return None, False, False


def _coerce_raw_value(
    raw_value: Any,
    prop: Mapping[str, Any],
    *,
    persisted: bool,
) -> Any:
    if not isinstance(raw_value, str):
        return raw_value
    if persisted:
        parsed_value = _parse_config_value(raw_value)
        schema_types = _schema_types(prop)
        if not schema_types:
            return parsed_value
        if parsed_value is None:
            return parsed_value if "null" in schema_types else raw_value
        if isinstance(parsed_value, bool):
            return parsed_value if "boolean" in schema_types else raw_value
        if isinstance(parsed_value, int):
            return parsed_value if {"integer", "number"} & schema_types else raw_value
        if isinstance(parsed_value, float):
            return parsed_value if "number" in schema_types else raw_value
        if isinstance(parsed_value, str):
            return parsed_value if "string" in schema_types else raw_value
        if isinstance(parsed_value, list):
            return parsed_value if "array" in schema_types else raw_value
        if isinstance(parsed_value, dict):
            return parsed_value if "object" in schema_types else raw_value
        return raw_value
    if _schema_types(prop) & {"array", "object"}:
        return _parse_config_value(raw_value)
    return raw_value


def resolve_alias(
    key: str,
    plugin_schemas: dict[str, dict[str, Any]] | None = None,
) -> str:
    if plugin_schemas is None:
        return key

    for schema in plugin_schemas.values():
        properties = _schema_properties(schema)
        if key in properties:
            return key
        for canonical_key, prop in properties.items():
            aliases = prop["x-aliases"] if "x-aliases" in prop else []
            if key in aliases:
                return canonical_key
    return key


class _ResolvedConfigView(Mapping[str, Any]):
    """One schema's view of the shared resolved config: base values plus its own writes.

    Resolving a schema used to start by copying the whole shared config, once per
    plugin per pass, which cost more than the resolution itself. Writes go to a
    private layer so the caller's mapping is still never mutated. Every key looked
    up (present or not) is recorded in ``reads``, so resolve_plugin_configs() can
    tell whether a later change to the shared config could alter this result.
    """

    __slots__ = ("_base", "_local", "reads")

    def __init__(self, base: Mapping[str, Any], reads: set[str]) -> None:
        self._base = base
        self._local: dict[str, Any] = {}
        self.reads = reads

    def __getitem__(self, key: str) -> Any:
        self.reads.add(key)
        if key in self._local:
            return self._local[key]
        return self._base[key]

    def __contains__(self, key: object) -> bool:
        self.reads.add(cast(str, key))
        return key in self._local or key in self._base

    def __setitem__(self, key: str, value: Any) -> None:
        self._local[key] = value

    def __iter__(self):
        self.reads.update(self._base)
        return iter({**self._base, **self._local})

    def __len__(self) -> int:
        self.reads.update(self._base)
        return len(self._base.keys() | self._local.keys())


_NOT_FOUND = object()


def _resolve_schema_payload(
    properties: dict[str, Any],
    *,
    resolved_config: Mapping[str, Any] | None = None,
    explicit_config_keys: set[str] | None = None,
    user_config: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
    reads: set[str] | None = None,
) -> dict[str, Any]:
    environ = os.environ if environ is None else environ
    resolved = _ResolvedConfigView(
        resolved_config or {},
        set() if reads is None else reads,
    )
    if explicit_config_keys is None:
        explicit_config_keys = set()
    payload: dict[str, Any] = {}

    # Explicit env/user inputs do not change between passes, so look each property
    # up and coerce it (often a json.loads) once instead of on every pass.
    inputs: list[tuple[str, Any, Any, Any]] = []
    for key, prop in properties.items():
        alias_values = prop["x-aliases"] if "x-aliases" in prop else []
        raw_value, found, persisted = _lookup_raw_value(
            [key, *(str(alias) for alias in alias_values)],
            environ=environ,
            user_config=user_config,
        )
        explicit_value = (
            _coerce_raw_value(raw_value, prop, persisted=persisted)
            if found
            else _NOT_FOUND
        )
        fallback_key = prop["x-fallback"] if "x-fallback" in prop else None
        fallback_value = _NOT_FOUND
        if explicit_value is _NOT_FOUND and fallback_key:
            fallback_raw_value, fallback_found, fallback_persisted = _lookup_raw_value(
                [str(fallback_key)],
                environ=environ,
                user_config=user_config,
            )
            if fallback_found:
                fallback_value = _coerce_raw_value(
                    fallback_raw_value,
                    prop,
                    persisted=fallback_persisted,
                )
        inputs.append((key, prop, explicit_value, (fallback_key, fallback_value)))

    for _ in range(max(len(properties), 1) + 1):
        changed = False
        for key, prop, explicit_value, (fallback_key, fallback_value) in inputs:
            if explicit_value is not _NOT_FOUND:
                resolved_value = explicit_value
                if isinstance(resolved_value, str) and "{" in resolved_value:
                    resolved_value = _hydrate_value(resolved_value, resolved)
                explicit_config_keys.add(key)
                if payload.get(key) != resolved_value:
                    payload[key] = resolved_value
                    resolved[key] = resolved_value
                    changed = True
                continue

            if fallback_key:
                if fallback_value is not _NOT_FOUND:
                    if isinstance(fallback_value, str) and "{" in fallback_value:
                        fallback_value = _hydrate_value(fallback_value, resolved)
                    explicit_config_keys.add(key)
                    if payload.get(key) != fallback_value:
                        payload[key] = fallback_value
                        resolved[key] = fallback_value
                        changed = True
                    continue
                resolved.reads.add(fallback_key)
                if fallback_key in resolved and fallback_key in explicit_config_keys:
                    fallback_value = resolved[fallback_key]
                    explicit_config_keys.add(key)
                    if payload.get(key) != fallback_value:
                        payload[key] = fallback_value
                        resolved[key] = fallback_value
                        changed = True
                    continue

            if key in resolved:
                resolved_value = resolved[key]
                default_value = prop.get("default")
                if isinstance(resolved_value, str) and "{" in resolved_value:
                    resolved_value = _hydrate_value(resolved_value, resolved)
                    resolved[key] = resolved_value
                elif (
                    key not in explicit_config_keys
                    and isinstance(default_value, str)
                    and "{" in default_value
                ):
                    resolved_value = _hydrate_value(default_value, resolved)
                    resolved[key] = resolved_value
                elif "default" in prop and resolved_value == prop["default"]:
                    resolved_value = _hydrate_value(prop["default"], resolved)
                if payload.get(key) != resolved_value:
                    payload[key] = resolved_value
                    changed = True
                continue

            if "default" in prop:
                default_value = _hydrate_value(prop["default"], resolved)
                if payload.get(key) == default_value:
                    continue
                payload[key] = default_value
                resolved[key] = default_value
                changed = True
        if not changed:
            break

    return payload


def _hydrate_value(value: Any, context: Mapping[str, Any]) -> Any:
    if isinstance(value, str):
        # Without braces str.format() can only return the string unchanged, and the
        # resolver hydrates every default on every pass, so skip formatting then.
        if "{" not in value and "}" not in value:
            return value
        try:
            # format(**context) copies the whole resolved config (hundreds of keys)
            # into kwargs for every string; format_map() looks keys up in place.
            # Only mappings without __missing__ take that path, since __missing__
            # would answer lookups that format(**context) reports as missing.
            if type(context) in (dict, _ResolvedConfigView):
                return value.format_map(context)
            return value.format(**context)
        except Exception:
            return value
    if isinstance(value, list):
        return [_hydrate_value(item, context) for item in value]
    if isinstance(value, dict):
        return {key: _hydrate_value(item, context) for key, item in value.items()}
    return value


def _placeholder_config_key(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    key = stripped[1:-1].strip()
    return key if key.endswith("_BINARY") else None


def _provider_names(binproviders: Any) -> list[str]:
    if isinstance(binproviders, str):
        names = [part.strip() for part in binproviders.split(",")]
    elif isinstance(binproviders, list):
        names = [str(part).strip() for part in binproviders]
    else:
        names = ["env"]
    return [name for name in names if name] or ["env"]


_ABXPKG_OVERRIDE_KEYS = {
    "library_names",
    "PATH",
    "INSTALLER_BIN",
    "euid",
    "install_root",
    "bin_dir",
    "dry_run",
    "postinstall_scripts",
    "min_release_age",
    "install_timeout",
    "version_timeout",
    "apt_gpg_keys",
    "apt_sources",
    "apt_system_groups",
    "apt_system_users",
    "abspath",
    "version",
    "install_args",
    "packages",
    "install",
    "update",
    "uninstall",
    "docs_url",
    "search",
}


def abxpkg_native_overrides(overrides: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return only provider override keys that are native abxpkg concepts."""
    if not isinstance(overrides, Mapping):
        return {}

    native: dict[str, Any] = {}
    for provider_name, provider_overrides in overrides.items():
        if isinstance(provider_overrides, list):
            native[str(provider_name)] = {"install_args": provider_overrides}
        elif isinstance(provider_overrides, Mapping):
            allowed = {
                str(key): value
                for key, value in provider_overrides.items()
                if str(key) in _ABXPKG_OVERRIDE_KEYS
            }
            if allowed:
                native[str(provider_name)] = allowed
    return native


def _abxpkg_provider_kwargs(
    provider_name: str,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    provider_root_value = str(
        payload.get(f"ABXPKG_{provider_name.upper()}_ROOT") or "",
    ).strip()
    provider_root = (
        Path(provider_root_value).expanduser() if provider_root_value else None
    )
    lib_dir_value = str(payload.get("ABXPKG_LIB_DIR") or "").strip()
    lib_dir = Path(lib_dir_value).expanduser() if lib_dir_value else None
    if provider_name == "env":
        kwargs: dict[str, Any] = {
            "PATH": str(payload.get("PATH", os.environ.get("PATH", ""))),
        }
        if provider_root is not None:
            kwargs["install_root"] = provider_root
        elif lib_dir is not None:
            kwargs["install_root"] = lib_dir / "env"
        return kwargs
    if provider_root is not None:
        return {"install_root": provider_root}
    if lib_dir is not None and provider_name != "env":
        return {"install_root": lib_dir / provider_name}
    return {}


def build_binproviders(
    binproviders: Any = "env",
    *,
    config: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[Any]:
    """Build abxpkg providers using the same hydrated config context as hooks."""
    from abxpkg import DEFAULT_PROVIDER_NAMES, PROVIDER_CLASS_BY_NAME

    payload: dict[str, Any] = dict(os.environ if environ is None else environ)
    if config:
        payload.update(
            {key: normalize_config_value(value) for key, value in config.items()},
        )

    provider_names = _provider_names(binproviders)
    if provider_names == ["*"]:
        provider_names = list(DEFAULT_PROVIDER_NAMES)

    return [
        PROVIDER_CLASS_BY_NAME[provider_name](
            **_abxpkg_provider_kwargs(provider_name, payload),
        )
        for provider_name in provider_names
    ]


def hydrate_required_binary(
    record: Mapping[str, Any],
    config: Mapping[str, Any],
) -> dict[str, Any]:
    """Hydrate one required_binaries record from a resolved plugin config payload."""
    return cast(dict[str, Any], _hydrate_value(dict(record), config))


def _skip_binary_cache(record: Mapping[str, Any], env: Mapping[str, Any]) -> bool:
    return bool(record.get("no_cache")) or str(
        env.get("ABXPKG_NO_CACHE", ""),
    ).strip().lower() in {"1", "true", "yes", "on"}


def load_required_binary(
    record: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    install: bool = False,
) -> Any:
    """Load or install one required_binaries record with abxpkg."""
    from abxpkg import Binary, SemVer

    payload: dict[str, Any] = dict(os.environ if environ is None else environ)
    if config:
        payload.update(
            {key: normalize_config_value(value) for key, value in config.items()},
        )

    hydrated_record = hydrate_required_binary(record, payload)
    name = str(hydrated_record.get("name") or "").strip()
    if not name:
        raise ValueError("required_binaries record is missing a name")

    min_version = hydrated_record.get("min_version")
    max_version = hydrated_record.get("max_version")
    providers = build_binproviders(
        hydrated_record.get("binproviders") or "env",
        config=payload,
        environ=environ,
    )
    overrides = abxpkg_native_overrides(hydrated_record.get("overrides"))
    if name.startswith(("/", "./", "../", "~/")):
        # Binary normalizes names to basenames. Pin the configured file just
        # as BinaryService does, even if a different version is on PATH.
        # A missing explicit executable must never trigger an installation.
        abspath = str(Path(name).expanduser().absolute())
        for provider in providers:
            overrides.setdefault(provider.name, {})["abspath"] = abspath
        install = False

    binary = Binary(
        name=name,
        binproviders=providers,
        min_version=SemVer(min_version) if min_version else None,
        max_version=SemVer(max_version) if max_version else None,
        min_release_age=hydrated_record.get("min_release_age"),
        postinstall_scripts=hydrated_record.get("postinstall_scripts"),
        overrides=overrides,
    )
    # Hooks inherit resolved paths. Pinning the path in provider overrides
    # changes the provider cache key, so first ask abxpkg to validate the
    # original request against the exact executable and this hook's runtime.
    lib_dir = payload.get("ABXPKG_LIB_DIR")
    names = [provider.name for provider in providers]
    no_cache = _skip_binary_cache(hydrated_record, payload)
    if lib_dir and Path(name).is_absolute() and not no_cache:
        from abxpkg.config import _load_cached_request_projection

        cached = _load_cached_request_projection(
            lib_dir,
            hydrated_record,
            names,
            base_env=payload,
        )
        if cached:
            entry, _, _, _ = cached
            owner = str(
                entry.get("resolved_provider_name") or entry.get("provider_name"),
            )
            # The validated launch plan may target the real binary behind
            # env/bin. Keep the exact path the caller requested for argv[0].
            if (
                entry.get("abspath") == name
                and owner in names
                and entry.get("loaded_version")
            ):
                return binary._validated_loaded_copy(
                    binary.get_binprovider(owner),
                    abspath=Path(name),
                    version=SemVer(str(entry["loaded_version"])),
                    sha256=cast(str | None, entry.get("loaded_sha256")),
                    mtime=cast(int | None, entry.get("mtime")),
                    euid=cast(int | None, entry.get("loaded_euid")),
                )
    return (
        binary.install(no_cache=no_cache) if install else binary.load(no_cache=no_cache)
    )


def load_required_binary_path(
    record: Mapping[str, Any],
    *,
    environ: Mapping[str, str] | None = None,
    for_exec: bool = False,
) -> Path:
    """Resolve a hydrated request without installing or importing providers on a hit."""
    env = os.environ if environ is None else environ
    started = time.monotonic()
    phase = "cache validation"
    try:
        lib = env.get("ABXPKG_LIB_DIR")
        if lib and not _skip_binary_cache(record, env):
            from abxpkg.config import _load_cached_request_projection

            cached = _load_cached_request_projection(
                lib,
                dict(record),
                _provider_names(record.get("binproviders")),
                base_env=env,
            )
            if cached:
                # Config must preserve the launcher. Direct consumers such as
                # Word2Vec need the actual file to locate adjacent model data.
                entry, _, target, _ = cached
                return Path(target if for_exec else str(entry["abspath"]))
        phase = "provider lookup"
        return Path(load_required_binary(record, environ=env).loaded_abspath)
    finally:
        elapsed = time.monotonic() - started
        if elapsed > 1:
            import logging

            logging.getLogger(__name__).warning(
                "%s %s took %.3fs",
                record.get("name"),
                phase,
                elapsed,
            )


def _schema_properties(schema: Mapping[str, Any]) -> dict[str, Any]:
    properties = schema.get("properties", {})
    return dict(properties) if isinstance(properties, Mapping) else {}


def _schema_required_binaries(schema: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw_records = schema["required_binaries"] if "required_binaries" in schema else []
    if not isinstance(raw_records, list):
        return []
    return [dict(record) for record in raw_records if isinstance(record, Mapping)]


def _hydrate_config_payload(
    payload: dict[str, Any],
    *,
    user_config: Mapping[str, str] | None,
    environ: Mapping[str, str] | None,
    required_binaries: list[dict[str, Any]] | None = None,
) -> None:
    for record in required_binaries or []:
        key = _placeholder_config_key(record.get("name"))
        if key is None or key not in payload:
            continue
        env = os.environ if environ is None else environ
        if key in env:
            explicit_env_path = Path(str(env[key])).expanduser()
            # A command name such as ``node`` still needs host/provider
            # hydration. An explicit path is authoritative even when it does
            # not exist, so the hook can report that exact configuration error
            # instead of silently replacing it with another discovered binary.
            if explicit_env_path.is_absolute() or explicit_env_path.parent != Path("."):
                continue
            if explicit_env_path.exists():
                continue
        if payload.get(key) and Path(str(payload[key])).expanduser().exists():
            continue
        try:
            # Provider validation compares the caller's environment. Injecting
            # schema defaults like GIT_BINARY=git invalidates a prepared request.
            resolved = dict(env)
            resolved.update(
                {
                    k: str(v)
                    for k, v in payload.items()
                    if k == "PATH" or k.startswith("ABXPKG_")
                },
            )
            payload[key] = str(
                load_required_binary_path(
                    hydrate_required_binary(record, payload),
                    environ=resolved,
                ),
            )
        except Exception:
            # Optional binaries are reported by the hook that needs them.
            continue


def _schema_fields(properties: Mapping[str, Any]):
    from enum import Enum
    from pydantic import Field

    def annotation_for(prop: Mapping[str, Any]) -> Any:
        enum = prop.get("enum")
        if isinstance(enum, list) and enum:
            return Enum("ConfigValue", {str(value): value for value in enum})

        type_name = prop.get("type")
        if type_name == "string":
            return str
        if type_name == "boolean":
            return bool
        if type_name == "integer":
            return int
        if type_name == "number":
            return float
        if type_name == "array":
            items = prop.get("items")
            item_annotation = (
                annotation_for(items) if isinstance(items, Mapping) else Any
            )
            return GenericAlias(list, item_annotation)
        if type_name == "object":
            additional = prop.get("additionalProperties")
            value_annotation = (
                annotation_for(additional) if isinstance(additional, Mapping) else Any
            )
            return GenericAlias(dict, (str, value_annotation))
        raise ValueError(f"Unsupported config schema type: {type_name!r}")

    fields: dict[str, tuple[Any, Any]] = {}
    for name, raw_prop in properties.items():
        if not isinstance(raw_prop, Mapping):
            raise ValueError(f"Invalid config schema for {name}: expected an object")
        annotation = annotation_for(raw_prop)
        field_kwargs = {
            key: raw_prop[key]
            for key in ("description", "minimum", "maximum", "pattern")
            if key in raw_prop
        }
        if "minimum" in field_kwargs:
            field_kwargs["ge"] = field_kwargs.pop("minimum")
        if "maximum" in field_kwargs:
            field_kwargs["le"] = field_kwargs.pop("maximum")
        if "default" in raw_prop:
            field = Field(default=raw_prop["default"], **field_kwargs)
        elif raw_prop.get("type") in {"array", "object"}:
            field = Field(
                default_factory=list if raw_prop["type"] == "array" else dict,
                **field_kwargs,
            )
        else:
            field = Field(default=None, **field_kwargs)
        fields[str(name)] = (annotation, field)

    return fields


@lru_cache(maxsize=None)
def _schema_model(schema_json: str):
    from pydantic import ConfigDict, create_model

    schema = json.loads(schema_json)
    properties = _schema_properties(schema)

    fields = _schema_fields(properties)

    return create_model(
        str(schema.get("title") or "PluginConfig"),
        __config__=ConfigDict(
            # Embedders combine these fields into a larger model. Compile the
            # validator only when this particular class is actually used.
            defer_build=True,
            validate_assignment=True,
            use_enum_values=True,
            validate_default=True,
        ),
        **cast(dict[str, Any], fields),
    )


def build_config_model(
    title: str,
    properties: Mapping[str, Any],
):
    """Build the typed pydantic config model for JSONSchema properties."""
    return _schema_model(
        json.dumps(
            {
                "title": title,
                "type": "object",
                "properties": dict(properties),
            },
            sort_keys=True,
        ),
    )


@lru_cache(maxsize=None)
def _schema_value_schema(property_json: str):
    from typing import Annotated
    from pydantic import ConfigDict, TypeAdapter

    annotation, field = _schema_fields({"value": json.loads(property_json)})["value"]
    annotated = cast(Any, Annotated)[annotation, field]
    schema = TypeAdapter(
        annotated,
        config=ConfigDict(use_enum_values=True, validate_default=True),
    ).core_schema
    # Defaults belong to each named field; the scalar/list/object validation
    # can be shared by every plugin declaring the same type and constraints.
    return schema["schema"] if schema["type"] == "default" else schema


@lru_cache(maxsize=None)
def _schema_validator(title: str, properties_json: str):
    """Validate resolved dictionaries without constructing a model class per plugin.

    Hosts still use build_config_model() for field introspection. Resolution only
    needs typed JSON values, so reuse those same fields' Pydantic schemas across
    plugins instead of compiling hundreds of equivalent model attributes.
    """
    from pydantic_core import CoreConfig, SchemaSerializer, SchemaValidator, core_schema

    fields = {}
    for name, prop in json.loads(properties_json).items():
        validation = {
            key: value
            for key, value in prop.items()
            if key
            in {
                "type",
                "enum",
                "items",
                "additionalProperties",
                "minimum",
                "maximum",
                "pattern",
            }
        }
        schema = _schema_value_schema(json.dumps(validation, sort_keys=True))
        if "default" in prop:
            schema = core_schema.with_default_schema(
                schema,
                default=prop["default"],
                validate_default=True,
            )
        elif prop.get("type") in {"array", "object"}:
            schema = core_schema.with_default_schema(
                schema,
                default_factory=list if prop["type"] == "array" else dict,
                validate_default=True,
            )
        else:
            schema = core_schema.with_default_schema(
                schema,
                default=None,
                validate_default=True,
            )
        fields[name] = core_schema.typed_dict_field(schema, required=False)
    schema = core_schema.typed_dict_schema(
        fields,
        config=CoreConfig(title=title, extra_fields_behavior="ignore"),
    )
    return SchemaValidator(schema), SchemaSerializer(schema)


def resolve_plugin_configs(
    plugin_schemas: dict[str, dict[str, Any]],
    *,
    global_config: dict[str, Any] | None = None,
    user_config: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Resolve schemas from effective global state plus explicit user inputs.

    ``global_config`` seeds already-resolved shared values. Only values supplied
    through ``user_config`` or ``environ`` propagate through ``x-fallback``.
    """
    resolved_sections: dict[str, dict[str, Any]] = {}
    resolved_values = {
        key: normalize_config_value(value)
        for key, value in (global_config or {}).items()
    }
    explicit_config_keys: set[str] = set()
    resolved_payloads: dict[str, dict[str, Any]] = {}
    # Each pass re-resolved every schema just to confirm nothing moved. A schema's
    # payload is a pure function of the shared keys it read (values, presence and
    # explicitness) plus the fixed user_config/environ, so it is recomputed only if
    # one of those keys changed at or after the visit that last computed it; else
    # it would equal resolved_payloads[plugin_name] and take the reuse path below.
    visit = 0
    key_changed_at: dict[str, int] = {}
    payload_inputs: dict[str, tuple[int, set[str]]] = {}

    for _ in range(max(len(plugin_schemas), 1) + 1):
        changed = False
        for plugin_name, schema in sorted(plugin_schemas.items()):
            visit += 1
            previous_inputs = payload_inputs.get(plugin_name)
            if previous_inputs is not None and not any(
                key_changed_at.get(key, 0) >= previous_inputs[0]
                for key in previous_inputs[1]
            ):
                plugin_config = resolved_sections[plugin_name]
            else:
                properties = _schema_properties(schema)
                reads: set[str] = set()
                not_yet_explicit = [
                    key for key in properties if key not in explicit_config_keys
                ]
                payload = _resolve_schema_payload(
                    properties,
                    resolved_config=resolved_values,
                    explicit_config_keys=explicit_config_keys,
                    user_config=user_config,
                    environ=environ,
                    reads=reads,
                )
                for key in not_yet_explicit:
                    if key in explicit_config_keys:
                        key_changed_at[key] = visit
                payload_inputs[plugin_name] = (visit, reads)
                if (
                    plugin_name in resolved_sections
                    and resolved_payloads.get(plugin_name) == payload
                ):
                    plugin_config = resolved_sections[plugin_name]
                else:
                    validator, serializer = _schema_validator(
                        plugin_name,
                        json.dumps(properties, sort_keys=True),
                    )
                    plugin_config = normalize_config_value(
                        serializer.to_python(
                            validator.validate_python(payload),
                            mode="json",
                        ),
                    )
                    resolved_payloads[plugin_name] = payload
            if resolved_sections.get(plugin_name) != plugin_config:
                resolved_sections[plugin_name] = plugin_config
                changed = True
            for key, value in plugin_config.items():
                if resolved_values.get(key) != value:
                    resolved_values[key] = value
                    key_changed_at[key] = visit
                    changed = True
        if not changed:
            break

    return resolved_sections


def resolve_plugin_config(
    plugin_name: str,
    schema: dict[str, Any],
    *,
    global_config: dict[str, Any] | None = None,
    user_config: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
    all_plugin_schemas: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    plugin_schemas = all_plugin_schemas or {plugin_name: schema}
    return resolve_plugin_configs(
        plugin_schemas,
        global_config=global_config,
        user_config=user_config,
        environ=environ,
    )[plugin_name]


def _resolve_config_payload(
    config_path: Path | str | None,
    *,
    stack_depth: int,
    global_config: Mapping[str, Any] | None,
    user_config: Mapping[str, str] | None,
    environ: Mapping[str, str] | None,
) -> tuple[Path, str, dict[str, Any], dict[str, Any]]:
    resolved_path = _resolve_config_path(config_path, stack_depth=stack_depth + 1)
    title, properties = _build_merged_properties(str(resolved_path))
    payload = _resolve_schema_payload(
        properties,
        resolved_config=dict(global_config or {}),
        explicit_config_keys=set(),
        user_config=user_config,
        environ=environ,
    )
    return resolved_path, title, properties, payload


def get_hydrated_required_binaries(
    config_path: Path | str | None = None,
    *,
    global_config: Mapping[str, Any] | None = None,
    user_config: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return required_binaries hydrated from the same config path as load_config()."""
    resolved_path, _, _, payload = _resolve_config_payload(
        config_path,
        stack_depth=2,
        global_config=global_config,
        user_config=user_config,
        environ=environ,
    )
    return [
        hydrate_required_binary(record, payload)
        for record in _collect_required_binary_records(resolved_path)
    ]


def _find_hydrated_required_binary(
    records: list[dict[str, Any]],
    properties: Mapping[str, Any],
    payload: Mapping[str, Any],
    name: str,
    resolved_path: Path,
) -> dict[str, Any]:
    hydrated_records = [
        (record, hydrate_required_binary(record, payload)) for record in records
    ]
    requested_path = Path(name).expanduser()
    requested_is_path = requested_path.is_absolute() or requested_path.parent != Path(
        ".",
    )

    # Prefer the effective runtime name so callers can select an explicitly
    # configured path without it being mistaken for another declaration.
    for _, hydrated_record in hydrated_records:
        if hydrated_record.get("name") == name:
            return hydrated_record

    # A required binary whose name comes from a config property still has a
    # stable declaration identity: that property's schema default. A projected
    # managed path has the same identity as its basename even if stale process
    # environment hydration still contains the original command name.
    for record, hydrated_record in hydrated_records:
        key = _placeholder_config_key(record.get("name"))
        property_schema = properties.get(key) if key is not None else None
        default_name = (
            property_schema.get("default")
            if isinstance(property_schema, Mapping)
            else None
        )
        matches_projected_path = (
            requested_is_path
            and isinstance(default_name, str)
            and Path(default_name).name == requested_path.name
        )
        if default_name == name or matches_projected_path:
            if matches_projected_path:
                hydrated_record["name"] = name
            return hydrated_record

    raise KeyError(f"{resolved_path} required_binaries is missing {name!r}")


def get_hydrated_required_binary(
    name: str,
    config_path: Path | str | None = None,
    *,
    global_config: Mapping[str, Any] | None = None,
    user_config: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return one hydrated required_binaries record by resolved binary name."""
    resolved_path, _, properties, payload = _resolve_config_payload(
        config_path,
        stack_depth=2,
        global_config=global_config,
        user_config=user_config,
        environ=environ,
    )
    return _find_hydrated_required_binary(
        _collect_required_binary_records(resolved_path),
        properties,
        payload,
        name,
        resolved_path,
    )


def load_required_binary_from_config(
    name: str,
    config_path: Path | str | None = None,
    *,
    global_config: Mapping[str, Any] | None = None,
    user_config: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
    install: bool = False,
) -> Any:
    """Load or install a named required_binaries entry from plugin config.json."""
    resolved_path, _, properties, payload = _resolve_config_payload(
        config_path,
        stack_depth=2,
        global_config=global_config,
        user_config=user_config,
        environ=environ,
    )
    record = _find_hydrated_required_binary(
        _collect_required_binary_records(resolved_path),
        properties,
        payload,
        name,
        resolved_path,
    )
    return load_required_binary(
        record,
        config=payload,
        environ=environ,
        install=install,
    )


_AUTOMATIC_USER_AGENTS = {
    "",
    "Mozilla/5.0 (compatible; ArchiveBox/1.0)",
    "Mozilla/5.0 (compatible; abx-dl/1.0; +https://github.com/ArchiveBox/abx-dl)",
}


def _is_automatic_user_agent(value: str) -> bool:
    return value in _AUTOMATIC_USER_AGENTS or bool(
        re.fullmatch(
            re.escape(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 ArchiveBox/",
            )
            + r"[0-9A-Za-z.+-]+"
            + re.escape(" (+https://github.com/ArchiveBox/ArchiveBox/)"),
            value,
        ),
    )


def _user_agent_metadata_paths(
    config: Mapping[str, Any],
    *,
    user_config: Mapping[str, str] | None,
    environ: Mapping[str, str],
) -> Iterator[Path]:
    for key in ("SNAP_DIR", "CRAWL_DIR"):
        if config.get(key):
            yield Path(str(config[key])).expanduser() / "chrome" / "browser.json"
    candidate = (
        environ.get("CHROME_BINARY")
        or (user_config or {}).get(
            "CHROME_BINARY",
        )
        or config.get("CHROME_BINARY")
    )
    if not candidate or not Path(str(candidate)).is_absolute():
        return
    keys = (
        "CHROME_BINARY",
        "CHROME_CDP_URL",
        "CHROME_IS_LOCAL",
        "CHROME_HEADLESS",
        "CHROME_ARGS",
        "CHROME_ARGS_EXTRA",
    )
    schema = _schema_properties(_load_schema(PLUGINS_DIR / "chrome/config.json"))
    chrome = _resolve_schema_payload(
        {key: schema[key] for key in keys},
        resolved_config=config,
        user_config=user_config,
        environ=environ,
    )
    # Environment booleans are still strings here, before Pydantic validation.
    # Match JS parsing (both of these Chrome settings default to true).
    false_values = {"false", "0", "no", "off"}
    binary_path = Path(chrome["CHROME_BINARY"])
    if (
        not binary_path.is_absolute()
        or chrome["CHROME_CDP_URL"].strip()
        or str(chrome["CHROME_IS_LOCAL"]).strip().lower() in false_values
    ):
        return
    try:
        binary = binary_path.resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        return
    # Match base/utils.js's ordered, compact UTF-8 JSON before hashing.
    identity = [
        str(binary),
        str(chrome["CHROME_HEADLESS"]).strip().lower() not in false_values,
        chrome["CHROME_ARGS"],
        chrome["CHROME_ARGS_EXTRA"],
    ]
    key = hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode(),
    ).hexdigest()
    # Match chromeRuntimeRoot in utils.js. Never trust another user's cache
    # or a symlink under a shared system temp directory.
    uid = os.getuid() if hasattr(os, "getuid") else "user"
    # The hook's HOME and TMPDIR can differ from the orchestrator's.
    tmp = str(
        config.get("TMP_DIR")
        or environ.get("TMPDIR")
        or environ.get("TMP")
        or environ.get("TEMP")
        or tempfile.gettempdir(),
    )
    if tmp == "~" or tmp.startswith("~/"):
        tmp = str(Path(environ.get("HOME") or Path.home()) / tmp[2:])
    root = Path(tmp) / f"abx-chrome-{uid}"
    try:
        if root.is_symlink() or (uid != "user" and root.stat().st_uid != uid):
            return
    except OSError:
        return
    yield root / f"chrome-user-agent-{key}.json"


def resolve_user_agent(
    config: Mapping[str, Any],
    *,
    user_config: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve HTTP identity from saved Chrome state, without launching it.

    Snapshot/crawl metadata retains the active persona identity; the shared cache
    contains only the matching local launch's native identity. A browserless
    install stays supported.
    """
    configured = str(config.get("USER_AGENT") or "")
    automatic = _is_automatic_user_agent(configured)
    if not automatic and not re.search(r"(?:Headless)?Chrome/", configured):
        return configured
    for path in _user_agent_metadata_paths(
        config,
        user_config=user_config,
        environ=config if environ is None else environ,
    ):
        try:
            metadata = json.loads(path.read_text())
            if not isinstance(metadata, dict):
                continue
            identity = metadata.get("userAgentOverride", metadata)
            value = identity.get("userAgent") if isinstance(identity, dict) else None
            if (
                isinstance(value, str)
                and value.strip()
                and not any(char in value for char in "\r\n")
            ):
                if automatic:
                    return value
                version = re.search(r"(?:Headless)?Chrome/(\d+)\.", value)
                if version:
                    # Match Chrome's reduced-version emulation, retaining the
                    # configured persona's platform and custom product tokens.
                    return re.sub(
                        r"(Chrome|HeadlessChrome)/(?:\{)?\d+\.\d+\.\d+(?:\.\d+)?(?:\})?",
                        rf"\g<1>/{version[1]}.0.0.0",
                        configured,
                    )
        except (OSError, ValueError):
            continue
    return "" if automatic else configured


def _hydrate_user_agent(
    payload: dict[str, Any],
    properties: Mapping[str, Any],
    *,
    user_config: Mapping[str, str] | None,
    environ: Mapping[str, str] | None,
) -> None:
    original = payload.get("USER_AGENT", "")
    payload["USER_AGENT"] = resolve_user_agent(
        payload,
        user_config=user_config,
        environ=os.environ if environ is None else environ,
    )
    for name, prop in properties.items():
        if prop.get("x-fallback") == "USER_AGENT" and (
            payload.get(name, "") == original
            or _is_automatic_user_agent(payload.get(name, ""))
        ):
            payload[name] = payload["USER_AGENT"]


def load_config(
    config_path: Path | str | None = None,
    *,
    global_config: Mapping[str, Any] | None = None,
    user_config: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
    hydrate_binaries: bool = True,
    hydrate_user_agent: bool = True,
) -> Any:
    """Load typed plugin config with `x-aliases` and `x-fallback`.

    The resolved config always includes shared `base/config.json` properties plus any
    `required_plugins` config it depends on. Values are resolved in this order:

    1. process environment
    2. explicit `user_config`
    3. an explicitly configured `x-fallback`
    4. schema defaults
    """
    resolved_path, title, properties, payload = _resolve_config_payload(
        config_path,
        stack_depth=2,
        global_config=global_config,
        user_config=user_config,
        environ=environ,
    )
    _maybe_skip_unsupported_snapshot_url(_load_schema(resolved_path))
    _hydrate_config_payload(
        payload,
        user_config=user_config,
        environ=environ,
        required_binaries=_collect_required_binary_records(resolved_path)
        if hydrate_binaries
        else None,
    )
    if hydrate_user_agent:
        _hydrate_user_agent(
            payload,
            properties,
            user_config=user_config,
            environ=environ,
        )
    model = build_config_model(title, properties)
    return model.model_validate(payload)


def get_config(
    config_path: Path | str | None = None,
    *,
    global_config: Mapping[str, Any] | None = None,
    user_config: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
    hydrate_binaries: bool = True,
    hydrate_user_agent: bool = True,
) -> Any:
    """Alias for `load_config()` that preserves direct-caller config lookup."""
    if config_path is None:
        config_path = _resolve_config_path(None, stack_depth=2)
    return load_config(
        config_path,
        global_config=global_config,
        user_config=user_config,
        environ=environ,
        hydrate_binaries=hydrate_binaries,
        hydrate_user_agent=hydrate_user_agent,
    )


TEXT_SOURCE_MIME_TYPES = {
    "application/json",
    "application/jsonl",
    "application/x-ndjson",
    "application/xml",
    "application/rss+xml",
    "application/atom+xml",
    "application/xhtml+xml",
}


def captured_document_path(base: Path, url: str | None = None) -> Path | None:
    """Find the raw document for this navigation, retaining HTTP for unrelated URLs."""
    # HTML deliberately has no staticfile result. Reuse the exact raw response,
    # not DOM/SingleFile (which can transform feeds or bookmark exports). The
    # response index is reset for each capture and records only completed bodies.
    try:
        navigation = _read_navigation(base)
        if (
            (
                url is None
                or (navigation.get("url") == url and not navigation.get("error"))
            )
            and isinstance(navigation.get("finalUrl"), str)
            and 200 <= navigation.get("status", 0) < 300
        ):
            final_url = urldefrag(navigation["finalUrl"])[0]
            response_dir = base / "responses"
            document_paths: set[Path] = set()
            with (response_dir / "index.jsonl").open() as index:
                for line in index:
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    mime_type = str(entry.get("mimeType", "")).split(";", 1)[0].lower()
                    if (
                        entry.get("resourceType") == "document"
                        and entry.get("method") == "GET"
                        and entry.get("status") == 200
                        and isinstance(entry.get("url"), str)
                        and urldefrag(entry.get("url", ""))[0] == final_url
                        and (
                            mime_type.startswith("text/")
                            or mime_type in TEXT_SOURCE_MIME_TYPES
                        )
                        and isinstance(entry.get("path"), str)
                    ):
                        path = (response_dir / entry["path"]).resolve()
                        if (
                            path.is_relative_to(base / "responses" / "all")
                            and path.is_file()
                            and path.stat().st_size > 0
                        ):
                            # Responses records completed requests in order.
                            # Use the original top-level document even when a
                            # viewport change later reloads the same URL.
                            if entry.get("isMainNavigationResponse") is True:
                                return path
                            document_paths.add(path)
            # Older indexes do not identify frames. Multiple same-URL
            # documents can include an iframe, so retain HTTP if ambiguous.
            if len(document_paths) == 1:
                return document_paths.pop()
    except (OSError, ValueError, TypeError, KeyError):
        # Missing/malformed optional capture artifacts retain HTTP fallback.
        pass
    return None


def iter_staticfile_text_inputs(
    snap_dir: Path | str | None = None,
    url: str | None = None,
) -> tuple[Path, ...]:
    """Return imported text and the captured main document's raw text body."""
    base = Path(snap_dir or os.environ.get("SNAP_DIR") or ".").expanduser().resolve()
    staticfile_dir = base / "staticfile"
    paths = set(staticfile_dir.glob("*.txt"))
    result_file = staticfile_dir / "result.json"
    metadata = result_file if result_file.is_file() else staticfile_dir / "stdout.log"
    if metadata.is_file():
        for line in metadata.read_text(errors="replace").split("\n"):
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (
                not isinstance(record, dict)
                or record.get("type") != "ArchiveResult"
                or record.get("status") != "succeeded"
            ):
                continue
            content_type = (
                str(record.get("content_type", "")).split(";", 1)[0].strip().lower()
            )
            output = record.get("output_str")
            if not isinstance(output, str) or not (
                content_type.startswith("text/")
                or content_type in TEXT_SOURCE_MIME_TYPES
            ):
                continue
            # Staticfile reuses the responses-owned body when available. Its
            # portable result path must still remain inside this snapshot.
            path = (base / output).resolve()
            if path.is_relative_to(base):
                paths.add(path)
    document = captured_document_path(base, url)
    if document:
        paths.add(document)
    return tuple(
        path
        for path in sorted(paths)
        if path.resolve().is_relative_to(base)
        and path.is_file()
        and path.stat().st_size > 0
    )


def matches_url(parsed, patterns: list[str]) -> bool | None:
    """Match an HTTP(S) URL. A leading *. matches the root and subdomains."""
    host = (parsed.hostname or "").lower().removesuffix(".")
    path = parsed.path or "/"
    for pattern in patterns:
        scheme, sep, target = pattern.partition("://")
        domain, _, suffix = target.partition("/")
        domain = domain.lower()
        if not sep or not domain or scheme not in ("http", "https", "*"):
            return None
        if scheme not in ("*", parsed.scheme):
            continue
        if domain.startswith("*."):
            if host != domain[2:] and not host.endswith(domain[1:]):
                continue
        elif domain not in ("*", host):
            continue
        if suffix in ("", "*") or re.fullmatch(
            re.escape("/" + suffix).replace(r"\*", ".*"),
            path,
        ):
            return True
    return not patterns


def _read_navigation(base: Path, navigation_path: str | None = None) -> dict:
    """Read the first available navigation output in declared position order."""
    try:
        if navigation_path is None:
            candidates = sorted(
                (node["position"], directory / node["contentUrl"])
                for directory, schema in _snapshot_output_dirs(base)
                for node in schema.get("canonical_outputs", ())
                if node.get("name") == "navigation" and node.get("contentUrl")
            )
            path = next((path for _, path in candidates if path.is_file()), None)
            if path is None:
                return {}
        else:
            path = Path(navigation_path)
        navigation = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return navigation if isinstance(navigation, dict) else {}


def read_source_navigation(url: str, snap_dir: Path) -> dict:
    """Use a saved navigation result only for the exact requested source."""
    navigation = _read_navigation(snap_dir)
    return navigation if navigation.get("url") == url else {}


def has_failed_source_navigation(
    url: str,
    snap_dir: Path,
    *,
    connection_only: bool = False,
) -> bool:
    """Whether this source already failed navigation or returned an HTTP error."""
    navigation = read_source_navigation(url, snap_dir)
    status = navigation.get("status")
    error = str(navigation.get("error", ""))
    # The navigation deadline can expire before Chromium reports a network
    # error. With no response, each fallback GET would repeat the same wait.
    if status is None and "Navigation timeout of " in error:
        return True
    if connection_only:
        # Browser policy failures, HTTP errors and download aborts can still
        # leave a working origin for independent feed and icon requests.
        return status is None and bool(
            re.search(
                r"\bnet::ERR_(?:TIMED_OUT|CONNECTION_TIMED_OUT|CONNECTION_REFUSED|NAME_NOT_RESOLVED|ADDRESS_UNREACHABLE)\b",
                error,
            ),
        )
    # Capture already tried this source. An HTTP error must not turn each
    # parser into another network retry; saved/imported text takes precedence.
    return (isinstance(status, int) and 400 <= status < 600) or (
        status is None and "net::ERR_" in error
    )


def has_binary_source_navigation(url: str, snap_dir: Path) -> bool:
    """A captured binary response is not another text-parser download target."""
    navigation = read_source_navigation(url, snap_dir)
    status = navigation.get("status")
    mime = str(navigation.get("content_type") or "").split(";", 1)[0].strip().lower()
    return (
        isinstance(status, int)
        and 200 <= status < 300
        and "/" in mime
        and not mime.startswith("text/")
        and mime not in TEXT_SOURCE_MIME_TYPES
    )


def read_snapshot_source_text(
    url: str,
    *,
    snap_dir: Path,
    timeout: float,
    user_agent: str,
) -> str:
    """Read captured/imported source, with HTTP fallback for standalone parsers.

    Completed navigation is this capture's attempt. Transport or HTTP failures
    do not authorize a new origin request per parser. Saved/imported text still
    takes precedence, and a failure for another URL is unrelated.
    """
    source_paths = iter_staticfile_text_inputs(snap_dir, url)
    if source_paths:
        return "\n".join(
            path.read_text(encoding="utf-8", errors="replace") for path in source_paths
        )
    file_content = read_file_url_text(url)
    if file_content is not None:
        return file_content
    if not url.startswith(("http://", "https://")):
        return ""
    if has_failed_source_navigation(url, snap_dir) or has_binary_source_navigation(
        url,
        snap_dir,
    ):
        return ""

    import urllib.request

    request = build_request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")


# RFC 3986 reserved delimiters plus "%" so existing escapes are not re-encoded.
_URI_SAFE_CHARS = "!#$%&'()*+,/:;=?@[]~"
# Inside a userinfo component ":" and "@" are data, not delimiters.
_USERINFO_SAFE_CHARS = "!$%&'()*+,;=~"


def _idna_host(host: str) -> str:
    """Map Unicode hosts with the existing WHATWG URL parser's IDNA handling.

    Pydantic's Rust URL parser preserves ß/ς and emoji, maps ignored code
    points, and validates combining characters and joiners. Invalid labels
    raise ValueError; no IDNA 2003 or handwritten mapping fallback is used.
    """
    from pydantic_core import Url

    return cast(str, Url(f"https://{host}/").host)


def iri_to_uri(url: str) -> str:
    """Return an ASCII URI for an IRI, ready for urllib/http.client requests.

    Snapshot URLs routinely contain non-ASCII text (https://example.com/über,
    https://münchen.de/), but http.client encodes the request line as ASCII and
    raises UnicodeEncodeError before anything is sent. Convert per RFC 3987
    section 3.1: IDNA-encode the hostname and UTF-8 percent-encode every other
    character outside the URI grammar. Reserved delimiters and existing %XX
    escapes are left untouched, so already-valid URIs pass through unchanged
    and the server sees the same resource a browser would request.

    Userinfo is encoded per component, as browsers parse it: split at the last
    "@" and the first ":", with any later "@" or ":" escaped so the encoded URL
    keeps the same username, password, host and port.
    """
    netloc = urlsplit(url).netloc
    userinfo, at, hostport = netloc.rpartition("@")
    if at:
        username, colon, password = userinfo.partition(":")
        userinfo = (
            quote(username, safe=_USERINFO_SAFE_CHARS)
            + colon
            + quote(password, safe=_USERINFO_SAFE_CHARS)
        )
    host, colon, port = hostport, "", ""
    # IPv6 literals are ASCII, and their colons are not a port separator.
    if not hostport.startswith("[") and ":" in hostport:
        host, colon, port = hostport.rpartition(":")
    if not host.isascii():
        host = _idna_host(host)
    ascii_netloc = f"{userinfo}{at}{host}{colon}{port}"
    if ascii_netloc != netloc:
        url = url.replace(netloc, ascii_netloc, 1)
    return quote(url, safe=_URI_SAFE_CHARS)


def build_request(
    url: str,
    headers: Mapping[str, str] | None = None,
) -> urllib.request.Request:
    """Build the urllib Request for fetching a snapshot/source URL.

    Every Python hook fetches through this so non-ASCII URLs and URL
    credentials behave the same everywhere. urllib cannot send either itself:
    http.client rejects non-ASCII request lines, and urllib passes userinfo to
    http.client as part of the hostname ("user:pw@host"), so the connection
    fails. The userinfo is moved into a preemptive Basic Authorization header
    (UTF-8, per RFC 7617, as browsers send it) and the rest of the URL is
    sent as an ASCII URI. The header is unredirected: urllib copies ordinary
    headers onto redirected requests, which would leak the credentials to
    whatever origin the server redirects to.
    """
    # Imported here: most hooks import this module but never fetch, and
    # urllib.request pulls in http.client, email and ssl at startup.
    import urllib.request

    uri = iri_to_uri(url)
    parts = urlsplit(uri)
    request_url = uri
    authorization = None
    if "@" in parts.netloc:
        userinfo, _, hostport = parts.netloc.rpartition("@")
        request_url = uri.replace(parts.netloc, hostport, 1)
        username, _, password = userinfo.partition(":")
        credentials = f"{unquote(username)}:{unquote(password)}".encode()
        authorization = "Basic " + base64.b64encode(credentials).decode("ascii")
    request = urllib.request.Request(
        request_url,
        headers={
            key: value
            for key, value in (headers or {}).items()
            if key.lower() != "user-agent" or value
        },
    )
    if authorization:
        request.add_unredirected_header("Authorization", authorization)
    return request


def read_file_url_text(url: str) -> str | None:
    """Read direct file:// hook input for standalone abx-plugins/abx-dl use.

    ArchiveBox validates and blocks user-supplied file URLs before they become
    crawl work. Hooks invoked directly can still parse local files.
    """
    if not url.startswith("file://"):
        return None
    parsed = urlparse(url)
    if parsed.netloc not in ("", "localhost"):
        raise ValueError(f"unsupported file URL host: {parsed.netloc}")
    return Path(unquote(parsed.path)).read_text(encoding="utf-8", errors="replace")


def _resolve_path(path_value: str) -> Path:
    return Path(path_value).expanduser().resolve()


def get_lib_dir() -> Path:
    """Return library directory.

    Priority: ABXPKG_LIB_DIR env var, otherwise the platform user-config abx/lib dir.
    """
    config = load_config(BASE_CONFIG_PATH)
    return _resolve_path(str(config.ABXPKG_LIB_DIR))


def get_personas_dir() -> Path:
    """Return personas directory.

    Returns the configured personas directory from load_config().
    """
    config = load_config(BASE_CONFIG_PATH)
    return Path(str(config.PERSONAS_DIR)).expanduser().resolve()


def has_netscape_cookie_entries(path: Path | str | None) -> bool:
    """Return True only when a cookies.txt file has usable Netscape cookie rows."""
    if not path:
        return False
    cookies_path = Path(path).expanduser()
    try:
        if not cookies_path.is_file() or cookies_path.stat().st_size == 0:
            return False
        for raw_line in cookies_path.read_text(errors="replace").splitlines():
            line = raw_line.strip()
            # Netscape HttpOnly rows carry real credentials despite the '#';
            # skipping them silently disables cookies for HttpOnly-only personas.
            if line.startswith("#HttpOnly_"):
                line = line.removeprefix("#HttpOnly_")
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7 and parts[0] and parts[5]:
                return True
    except OSError:
        return False
    return False


# ---------------------------------------------------------------------------
# JSONL record emission
# ---------------------------------------------------------------------------


def print_and_flush(stream: TextIO, text: str) -> None:
    line = text if text.endswith("\n") else f"{text}\n"
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        stream.write(line)
        stream.flush()
        return

    try:
        stream.flush()
    except Exception:
        pass

    encoding = stream.encoding or "utf-8"
    payload = line.encode(encoding, errors="replace")
    written = 0
    while written < len(payload):
        written += os.write(fd, payload[written:])

    try:
        stream.flush()
    except Exception:
        pass


def _parse_extra_context(raw: str, source: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as err:
        print(
            f"WARNING: ignoring invalid extra context from {source}: {err}",
            file=sys.stderr,
        )
        return {}

    if not isinstance(parsed, dict):
        print(
            f"WARNING: ignoring non-object extra context from {source}",
            file=sys.stderr,
        )
        return {}

    return parsed


def _get_extra_context() -> dict[str, Any]:
    """Opaque output-record reflection only; hooks must not inspect this data."""
    context: dict[str, Any] = {}

    env_raw = (os.environ.get("EXTRA_CONTEXT") or "").strip()
    if env_raw:
        context.update(_parse_extra_context(env_raw, "EXTRA_CONTEXT"))

    argv = sys.argv[1:]
    for index, arg in enumerate(argv):
        if arg == "--extra-context":
            if index + 1 >= len(argv):
                print(
                    "WARNING: ignoring missing value for --extra-context",
                    file=sys.stderr,
                )
                return context
            context.update(_parse_extra_context(argv[index + 1], "--extra-context"))
            return context
        if arg.startswith("--extra-context="):
            context.update(
                _parse_extra_context(arg.split("=", 1)[1], "--extra-context"),
            )
            return context

    return context


def merge_EXTRA_CONTEXT(record: dict[str, Any]) -> dict[str, Any]:
    extra_context = _get_extra_context()
    if not extra_context:
        return record
    return {**extra_context, **record}


def emit_process_ready(output_str: str = "") -> None:
    """Allow the next hook to start once this process has initialized."""
    record = {"type": "Process", "status": "ready"}
    if output_str:
        record["output_str"] = output_str
    print(json.dumps(record), flush=True)


def emit_archive_result_record(
    status: str,
    output_str: str,
    **extra: Any,
) -> None:
    record: dict[str, Any] = {
        "type": "ArchiveResult",
        "status": status,
        "output_str": output_str,
    }
    if extra:
        record.update(extra)
    # Bind the catalog's JSON-LD nodes only after the hook chooses its actual
    # file. A hook with multiple outputs can supply its own ordered graph.
    if status == "succeeded" and _is_snapshot_hook() and "output_json" not in record:
        config = Path(sys.argv[0]).resolve().with_name("config.json")
        if config.is_file() and (schema := _load_schema(config)).get(
            "canonical_outputs",
        ):
            path = output_str.removeprefix(config.parent.name + "/")
            if schema.get("output_str_type") == "text":
                path = schema.get("default_output_path")
            graph = []
            for node in schema["canonical_outputs"]:
                url = node.get("contentUrl", path)
                # Multi-format hooks can return text first while also saving
                # the declared HTML file. Skip formats disabled for this run.
                if encoding := node.get("encodingFormat"):
                    from mimetypes import guess_type

                    if not url or guess_type(url)[0] != encoding:
                        url = schema.get("default_output_path")
                        if (
                            not url
                            or guess_type(url)[0] != encoding
                            or not Path(url).is_file()
                        ):
                            continue
                if url and Path(url).is_file():
                    graph.append({**node, "contentUrl": url})
            if graph:
                record["output_json"] = {
                    "@context": "https://schema.org",
                    "@graph": graph,
                }
    print_and_flush(sys.stdout, json.dumps(merge_EXTRA_CONTEXT(record)))


def emit_installed_binary_record(
    name: str,
    abspath: str,
    version: str,
    sha256: str,
    binprovider: str,
    binary: Any | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Output Binary JSONL record for a resolved dependency."""
    if (
        env is None
        and binary is not None
        and getattr(binary, "loaded_binprovider", None)
    ):
        from abxpkg import BinProvider

        env = BinProvider.build_exec_env(
            providers=[binary.loaded_binprovider],
            base_env=os.environ,
        )

    record: dict[str, Any] = {
        "type": "Binary",
        "name": name,
        "abspath": abspath,
        "version": version,
        "sha256": sha256,
        "binprovider": binprovider,
    }
    if env:
        record["env"] = dict(env)
    print_and_flush(sys.stdout, json.dumps(merge_EXTRA_CONTEXT(record)))


def emit_tag_record(name: str, **extra: Any) -> None:
    record: dict[str, Any] = {
        **extra,
        "type": "Tag",
        "name": name,
    }
    print_and_flush(sys.stdout, json.dumps(merge_EXTRA_CONTEXT(record)))


def emit_snapshot_record(record: dict[str, Any]) -> None:
    snapshot_record = {key: value for key, value in record.items() if key != "type"}
    snapshot_record["type"] = "Snapshot"
    snapshot_record = merge_EXTRA_CONTEXT(snapshot_record)
    snapshot_record["id"] = (
        str(snapshot_record["id"])
        if "id" in snapshot_record and snapshot_record["id"]
        else ""
    )
    print_and_flush(sys.stdout, json.dumps(snapshot_record))


# ---------------------------------------------------------------------------
# Atomic file writing
# ---------------------------------------------------------------------------


def write_text_atomic(path: Path, text: str) -> None:
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(text, encoding="utf-8")
    tmp_path.replace(path)


# ---------------------------------------------------------------------------
# HTML source discovery (for extractors that process HTML from other plugins)
# ---------------------------------------------------------------------------


def _snapshot_output_dirs(base: Path) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Resolve existing captures from their producer manifests."""
    # Only inspect producers present in this snapshot. Reading the whole
    # catalog in every text hook adds many redundant filesystem operations.
    roots = [
        Path(value).expanduser()
        for value in os.environ.get("ABX_PLUGINS_DIR", "").split(os.pathsep)
        if value
    ]
    for directory in sorted(base.glob("*/")):
        # Older output directories can include a numeric hook-order prefix.
        name = re.sub(r"^[0-9]+_", "", directory.name)
        for root in [*reversed(roots), PLUGINS_DIR]:
            config = root / name / "config.json"
            if not config.is_file():
                continue
            yield directory, _load_schema(config)
            break


def html_output_dirs(base: Path) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Resolve existing HTML captures from their producer manifests."""
    for directory, schema in _snapshot_output_dirs(base):
        if schema.get("snapshot_output_group") == "html":
            yield directory, schema


def find_html_source(*, prefer_dom: bool = False) -> str | None:
    """Find HTML content from other extractors in the snapshot directory."""
    from concurrent.futures import ThreadPoolExecutor

    def provider_export(directory: Path) -> Path | None:
        # A literal */downloads.json glob repeats one remote lookup per missing
        # manifest in every extractor. A mount can reuse a shallow listing across
        # all of them, even when the directory contains no manifest.
        try:
            with os.scandir(directory) as entries:
                if not any(entry.name.lower() == "downloads.json" for entry in entries):
                    return None
        except OSError:
            # A directory may allow an exact lookup without allowing a listing.
            pass
        # Keep the original filesystem's case and symlink handling.
        return directory if next(directory.glob("downloads.json"), None) else None

    for base in (Path.cwd(), Path.cwd().parent):
        # Provider exports include virtualized content that the current
        # document may omit, so prefer their published HTML.
        with ThreadPoolExecutor(max_workers=8) as pool:
            exports = pool.map(provider_export, base.glob("*/"))
            providers = sorted(path for path in exports if path is not None)
        for provider in providers:
            for match in sorted((provider / "files").rglob("*")):
                if (
                    match.suffix.lower() in {".html", ".htm"}
                    and match.is_file()
                    and match.stat().st_size
                ):
                    return str(match)
        sources = []
        for directory, schema in html_output_dirs(base):
            default = schema.get("default_output_path")
            for output in schema.get("canonical_outputs", ()):
                if output.get("name") != "html":
                    continue
                # Crawler inputs are rendered documents without inlined
                # assets. Prefer them for article extraction, preserving
                # canonical ordering among other representations.
                rendered = default and default in schema.get("crawler_output_paths", ())
                priority = -1 if prefer_dom and rendered else output["position"]
                sources.append((priority, directory, default))
        for _, directory, default in sorted(sources):
            if default:
                match = directory / default
                if match.is_file() and match.stat().st_size > 0:
                    return str(match)
                patterns = ("*.html",)
            else:
                patterns = ("**/*.html", "**/*.htm")
            for pattern in patterns:
                for match in directory.glob(pattern):
                    if match.is_file() and match.stat().st_size > 0:
                        return str(match)

    return None


ARTICLE_HTML_BASE64_STRIP_SIZE = 14_000_000


def _article_html_buffer(
    source_file: BinaryIO,
    size: int,
    stack: ExitStack,
) -> mmap.mmap | bytes:
    try:
        return stack.enter_context(
            mmap.mmap(source_file.fileno(), size, access=mmap.ACCESS_READ),
        )
    except OSError as error:
        if error.errno != errno.ENODEV:
            raise
    if size <= ARTICLE_HTML_BASE64_STRIP_SIZE:
        source = source_file.read(size)
        if len(source) != size:
            raise OSError(errno.EIO, "Archived HTML ended before its recorded size")
        return source

    # A readable FUSE source may not support mmap. Keep large inputs out of
    # the Python heap by streaming them into a local temporary mapping.
    spool = stack.enter_context(tempfile.TemporaryFile())
    remaining = size
    while remaining:
        chunk = source_file.read(min(remaining, 1024**2))
        if not chunk:
            raise OSError(errno.EIO, "Archived HTML ended before its recorded size")
        spool.write(chunk)
        remaining -= len(chunk)
    spool.flush()
    return stack.enter_context(mmap.mmap(spool.fileno(), 0, access=mmap.ACCESS_READ))


def read_article_html(path: str) -> tuple[str, bool]:
    # Match readability-extractor's data URL policy before UTF-8 decoding:
    # one non-BMP character otherwise widens hundreds of MB of inline payload
    # in Python while Node holds another copy. Keep the original capture intact.
    # The regex accepts a read-only mapping: scan captured payloads without
    # allocating a second full-file heap buffer, and unmap before Node starts.
    # These are completed saved inputs, never writable browser capture streams.
    with Path(path).open("rb") as source_file:
        size = os.fstat(source_file.fileno()).st_size
        if not size:
            return "", False
        with ExitStack() as stack:
            source = _article_html_buffer(source_file, size, stack)
            strip_base64 = len(source) > ARTICLE_HTML_BASE64_STRIP_SIZE
            header = rb"data:[^,\s\"'<>:]*,"
            base64 = rb"data:[^,\s\"'<>:]*;base64,[A-Za-z0-9+/=\s]+"
            # Quoted base64 permits wrapping; generic URLs exclude whitespace so a
            # srcset's other candidates survive. Only bare CSS URLs end at ')'.
            urls = re.compile(
                rb'"('
                + base64
                + b"|"
                + header
                + rb'[^"\s<>]+)"'
                + rb"|'("
                + base64
                + b"|"
                + header
                + rb"[^'\s<>]+)'"
                + rb"|\b(url\(\s*)("
                + header
                + rb"[^\s\"'<>)]*)"
                + rb"|(?<![\w:-])("
                + header
                + rb"[^\s\"'<>]+)",
                re.I,
            )
            base64_header = re.compile(rb"data:[^,]*;base64,", re.I)
            stripped_urls = 0

            def replace(match: re.Match[bytes]) -> bytes:
                nonlocal stripped_urls
                group = next(index for index in (1, 2, 4, 5) if match.start(index) >= 0)
                start, end = match.span(group)
                # Inspect spans rather than copying an enormous group just to size it.
                if end - start <= 1024**2 and not (
                    strip_base64 and base64_header.match(source, start, end)
                ):
                    return match.group()
                stripped_urls += 1
                quote = b'"' if group == 1 else b"'" if group == 2 else b""
                prefix = match.group(3) if group == 4 else b""
                return (
                    quote
                    + prefix
                    + b"data:image/png;base64,inline-images-stripped-by-archivebox-because-size-limit-exceeded=="
                    + quote
                )

            cleaned = urls.sub(replace, source)
            if stripped_urls:
                print(
                    f"[!] WARNING: Stripped {stripped_urls} inline data URLs exceeding extraction size limits",
                    file=sys.stderr,
                )
            # Retain read_text's universal-newline behavior for article offset parsing.
            text = (
                cleaned.decode("utf-8", errors="replace")
                .replace("\r\n", "\n")
                .replace("\r", "\n")
            )
            return text, bool(stripped_urls)


def preserve_article_image_dimensions(content: str, source: str, url: str) -> str:
    """Keep explicit image sizes lost by article parsers, using their existing input.

    Only copy simple CSS dimensions, not arbitrary source styles. Ambiguous uses
    of the same image retain the extractor's output rather than guessing a size.
    """
    dimensions = ("width", "height", "max-width", "max-height")

    def sizes(attrs: dict[str, str | None]) -> dict[str, str]:
        styles = {
            key.strip().lower(): value.strip()
            for declaration in (attrs.get("style") or "").split(";")
            if ":" in declaration
            for key, value in [declaration.split(":", 1)]
        }
        result = {}
        for name in dimensions:
            value = styles.get(name, attrs.get(name) or "")
            value = re.sub(r"\s*!important\s*$", "", value, flags=re.I)
            if re.fullmatch(
                r"(?:\d+(?:\.\d+)?|\.\d+)(?:px|%|em|rem|vw|vh)?",
                value,
                re.I,
            ):
                result[name] = value + "px" if re.fullmatch(r"[\d.]+", value) else value
        return result

    originals: dict[str, dict[str, str] | None] = {}

    class ImageParser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag != "img":
                return
            attrs = dict(attrs)
            src = urljoin(url, attrs.get("src") or "")
            size = sizes(attrs)
            if src not in originals:
                originals[src] = size
            elif originals[src] != size:
                originals[src] = None

    ImageParser().feed(source)

    def restore(match: re.Match) -> str:
        tag = match.group(0)
        parsed_attrs = {}

        class TagParser(HTMLParser):
            def handle_starttag(self, tag, attrs):
                parsed_attrs.update(attrs)

        TagParser().feed(tag)
        attrs = parsed_attrs
        original = originals.get(urljoin(url, attrs.get("src") or "")) or {}
        size = {**sizes(attrs), **original}
        if not size:
            return tag
        style = attrs.get("style") or ""
        style = (
            style.rstrip(";")
            + ";"
            + ";".join(f"{key}:{value}" for key, value in size.items())
        )
        tag = re.sub(
            r"\sstyle\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+)",
            "",
            tag,
            flags=re.I,
        )
        return re.sub(
            r"\s*/?>$",
            lambda _: f' style="{html.escape(style.lstrip(";"), quote=True)}">',
            tag,
        )

    return re.sub(
        r"<img\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*>",
        restore,
        content,
        flags=re.I,
    )


def find_article_html_source(url: str = "") -> str | None:
    """Find the best HTML source for article/text extraction.

    For article extractors, the live DOM is usually a cleaner input than the
    SingleFile artifact because SingleFile can inline large amounts of CSS,
    images, and templated app-shell markup.
    """
    source = find_html_source(prefer_dom=True)
    if source or not url:
        return source
    from abx_plugins.plugins.base.wacz import find_wacz_html_source

    return find_wacz_html_source(url)


# ---------------------------------------------------------------------------
# Sibling plugin output checking
# ---------------------------------------------------------------------------


def is_non_html_document(navigation_path: str | None = None) -> bool:
    """Whether the main response is known to be a non-HTML document.

    Navigation records document.contentType before post-navigation hooks run.
    A 2xx attachment may abort browser navigation after its non-HTML response
    headers arrive. Other failed, missing, or older records do not suppress work.
    """
    navigation = _read_navigation(Path(".."), navigation_path)
    if navigation.get("error") and not (
        "ERR_ABORTED" in str(navigation["error"])
        and isinstance(navigation.get("status"), int)
        and 200 <= navigation["status"] < 300
    ):
        return False
    content_type = navigation.get("content_type")
    if not isinstance(content_type, str):
        return False
    mimetype = content_type.split(";", 1)[0].strip().lower()
    return "/" in mimetype and mimetype not in ("text/html", "application/xhtml+xml")


def has_staticfile_output(staticfile_dir: str = "../staticfile") -> bool:
    """Read portable completion metadata, or legacy logs from older captures."""
    sf_dir = Path(staticfile_dir)
    if not sf_dir.exists():
        return False
    result_path = sf_dir / "result.json"
    if result_path.exists():
        try:
            result = json.loads(result_path.read_text())
            if (
                not isinstance(result, dict)
                or result.get("type") != "ArchiveResult"
                or result.get("status") != "succeeded"
                or not isinstance(result.get("output_str"), str)
                or Path(result["output_str"]).is_absolute()
            ):
                return False
            snapshot = sf_dir.parent.resolve()
            output = (snapshot / result["output_str"]).resolve()
            return (
                output.is_relative_to(snapshot)
                and output.is_file()
                and output.stat().st_size > 0
            )
        except (ValueError, OSError):
            return False
    stdout_log = sf_dir / "stdout.log"
    if not stdout_log.exists():
        return False
    for line in stdout_log.read_text(errors="ignore").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            record.get("type") == "ArchiveResult"
            and record.get("status") == "succeeded"
        ):
            return True
    return False


# ---------------------------------------------------------------------------
# Config directory permission management
# ---------------------------------------------------------------------------


def enforce_lib_permissions(config_dir: Path | str | None = None) -> None:
    """Set permissions on ~/.config/abx so snapshot hooks can read but not write lib/.

    When running as root (e.g. during dependency preflight or crawl setup), this function
    sets ownership and permissions on the config directory so that:
      - lib/ and its contents are read+execute only (0o755 dirs, 0o644 files)
        for the data dir owner, preventing snapshot hooks from modifying
        installed binaries or node_modules
      - Everything else under ~/.config/abx (personas, etc.) is writable by
        the data dir owner

    This should be called at the end of preflight or crawl-setup work that modifies lib/.
    Snapshot hooks should NOT call this.

    Args:
        config_dir: Path to the abx config dir (default: ~/.config/abx)
    """
    if os.geteuid() != 0:
        return  # Only enforce when running as root

    if config_dir is None:
        config_dir = Path.home() / ".config" / "abx"
    else:
        config_dir = Path(config_dir)

    if not config_dir.exists():
        return

    lib_dir = config_dir / "lib"
    if not lib_dir.exists():
        return

    # Determine target uid/gid from SNAP_DIR or CRAWL_DIR ownership
    # (these represent the "data user" that snapshot hooks run as)
    config = load_config(BASE_CONFIG_PATH)
    data_dir = config.SNAP_DIR or config.CRAWL_DIR
    if data_dir and Path(data_dir).exists():
        data_stat = Path(data_dir).stat()
        target_uid = data_stat.st_uid
        target_gid = data_stat.st_gid
    else:
        target_uid = os.getuid()
        target_gid = os.getgid()

    # Set config dir itself to be owned by target user
    _chown_if_needed(config_dir, target_uid, target_gid)

    # lib/ tree: owner rwx on dirs, owner r-x on files (no write for anyone but root)
    for dirpath, _dirnames, filenames in os.walk(lib_dir):
        dp = Path(dirpath)
        _chown_if_needed(dp, target_uid, target_gid)
        dp.chmod(0o755)  # rwxr-xr-x
        for fname in filenames:
            fp = dp / fname
            _chown_if_needed(fp, target_uid, target_gid)
            # Preserve execute bit for binaries. Use lstat() so dangling
            # symlinks (which are valid, just unresolved) don't crash the
            # permission enforcer; skip chmod for symlinks since chmod()
            # would follow them and fail the same way.
            current = fp.lstat().st_mode
            if stat.S_ISLNK(current):
                continue
            if current & stat.S_IXUSR:
                fp.chmod(0o755)  # rwxr-xr-x (executable)
            else:
                fp.chmod(0o644)  # rw-r--r-- (non-executable)

    # Everything else under config_dir: writable by target user
    for entry in config_dir.iterdir():
        if entry.name == "lib":
            continue
        if entry.is_dir():
            for dirpath, _dirnames, filenames in os.walk(entry):
                dp = Path(dirpath)
                _chown_if_needed(dp, target_uid, target_gid)
                dp.chmod(0o755)
                for fname in filenames:
                    fp = dp / fname
                    _chown_if_needed(fp, target_uid, target_gid)
                    # Skip symlinks — chmod would follow them and raise on
                    # a dangling target, mirroring the lib/ tree walk above.
                    if stat.S_ISLNK(fp.lstat().st_mode):
                        continue
                    fp.chmod(0o644)
        elif entry.is_file():
            _chown_if_needed(entry, target_uid, target_gid)
            if stat.S_ISLNK(entry.lstat().st_mode):
                continue
            entry.chmod(0o644)


def _chown_if_needed(path: Path, uid: int, gid: int) -> None:
    """Change ownership only if it differs from target."""
    try:
        st = path.lstat()
        if st.st_uid != uid or st.st_gid != gid:
            os.lchown(str(path), uid, gid)
    except OSError:
        pass
