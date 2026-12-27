from pathlib import Path

import pytest
from abxpkg import BinaryLoadError

from abx_plugins.plugins.base.utils import (
    PLUGINS_DIR,
    get_hydrated_required_binary,
    load_config,
    load_required_binary,
    load_required_binary_path,
)


@pytest.mark.parametrize("absolute_path", [False, True])
def test_required_binary_rejects_newer_installed_version(absolute_path: bool) -> None:
    record = {"name": "uv", "binproviders": "env"}
    installed = load_required_binary(record)
    assert installed.loaded_abspath
    assert Path(installed.loaded_abspath).is_file()
    assert installed.loaded_version
    if absolute_path:
        record["name"] = str(installed.loaded_abspath)

    # A real installed executable must not satisfy an incompatible ceiling,
    # including when a runner has already projected its absolute path.
    with pytest.raises(BinaryLoadError):
        load_required_binary({**record, "max_version": "0.0.1"})

    exact = str(installed.loaded_version)
    selected = load_required_binary(
        {**record, "min_version": exact, "max_version": exact},
    )
    assert selected.loaded_abspath == installed.loaded_abspath
    assert selected.loaded_version == installed.loaded_version


@pytest.mark.parametrize("install", [False, True])
def test_required_binary_pins_configured_path(tmp_path: Path, install: bool) -> None:
    import shutil

    uv = shutil.which("uv")
    assert uv
    # A package can supply a private executable outside PATH, even when
    # another version with the same name is already available globally.
    path = tmp_path / "bin" / "uv"
    path.parent.mkdir()
    path.symlink_to(uv)
    record = {"name": "{UV_BINARY}", "binproviders": "env,brew"}
    config = {"UV_BINARY": str(path), "ABXPKG_LIB_DIR": str(tmp_path / "lib")}
    loaded = load_required_binary(record, config=config, install=install)
    assert loaded.loaded_abspath == path
    assert loaded.exec(cmd=["--version"]).returncode == 0

    path.unlink()
    with pytest.raises(BinaryLoadError):
        load_required_binary(record, config=config, install=install)


def test_required_binary_respects_empty_path(tmp_path: Path) -> None:
    from abx_plugins.plugins.base.utils import build_binproviders

    # An isolated hook can supply only absolute executables. It must not
    # inherit unrelated package managers from the process invoking it.
    env = {"PATH": "", "ABXPKG_LIB_DIR": str(tmp_path)}
    (provider,) = build_binproviders("env", environ=env)
    assert provider.PATH == ""


def test_git_binary_preserves_configured_launcher(tmp_path: Path) -> None:
    import shutil

    from abx_plugins.plugins.base.utils import (
        load_required_binary_from_config,
    )

    git = shutil.which("git")
    assert git
    executable = tmp_path / "private git"
    executable.symlink_to(git)
    env = {"GIT_BINARY": str(executable), "ABXPKG_LIB_DIR": str(tmp_path / "lib")}
    config = PLUGINS_DIR / "git" / "config.json"
    loaded = load_required_binary_from_config("git", config, environ=env)
    assert loaded.loaded_abspath == executable
    result = loaded.exec(cmd=["--version"])
    assert result.returncode == 0
    executable.unlink()
    with pytest.raises(BinaryLoadError):
        load_required_binary_from_config("git", config, environ=env, install=True)


def test_hook_reuses_binary_service_projection(tmp_path: Path) -> None:
    import asyncio
    import os
    import sys

    import abxbus
    from abxpkg import EnvProvider
    from abxpkg.binary_service import BinaryRequestEvent, BinaryService

    lib = tmp_path / "lib"
    provider = EnvProvider(install_root=lib / "env")
    installed = provider.load("uv")
    assert installed is not None
    path = provider.project_binary(installed, "uv")
    assert path is not None
    env = {**os.environ, "ABXPKG_LIB_DIR": str(lib), "UV_BINARY": "uv"}

    git_config = PLUGINS_DIR / "git/config.json"
    env.pop("GIT_BINARY", None)

    async def prepare_image() -> None:
        bus = abxbus.EventBus(name="prepare_image")
        BinaryService(bus, auto_install=False, lib_dir=lib)
        await bus.emit(
            BinaryRequestEvent(name="uv", binproviders="env", base_env=env),
        ).now()
        spec = get_hydrated_required_binary("git", git_config, environ=env)
        await bus.emit(BinaryRequestEvent(**spec, base_env=env)).now()
        await bus.wait_until_idle()
        await bus.destroy(clear=False)

    asyncio.run(prepare_image())
    # The hook receives the absolute path after image setup by name.
    # Equal metadata alone cannot distinguish a cache hit from a fresh probe.
    probes = []

    def trace(frame, event, arg):
        if event == "call" and frame.f_code.co_name in {
            "_run_exec",
            "get_sha256",
            "file_digest",
        }:
            probes.append(frame.f_code.co_name)

    previous = sys.getprofile()
    sys.setprofile(trace)
    try:
        # Loading the real config must reuse the request prepared without
        # GIT_BINARY set, even though the schema supplies a default of git.
        cfg = load_config(git_config, environ=env, hydrate_user_agent=False)
        assert Path(cfg.GIT_BINARY).is_file()
        resolved = load_required_binary_path(
            {"name": "uv", "binproviders": "env"},
            environ=env,
        )
        assert not probes
        loaded = load_required_binary(
            {"name": "{UV_BINARY}", "binproviders": "env"},
            environ={**env, "UV_BINARY": str(path)},
        )
    finally:
        sys.setprofile(previous)

    assert resolved == path
    assert loaded.loaded_abspath == path
    assert loaded.loaded_version == installed.loaded_version
    assert loaded.loaded_sha256 == installed.loaded_sha256
    assert not probes

    # A forced refresh must reach the provider even for a valid projection.
    sys.setprofile(trace)
    try:
        refreshed = load_required_binary_path(
            {"name": "uv", "binproviders": "env"},
            environ={**env, "ABXPKG_NO_CACHE": "true"},
        )
    finally:
        sys.setprofile(previous)
    assert refreshed.is_file()
    assert probes
