from pathlib import Path

import pytest
from abxpkg import BinaryLoadError

from abx_plugins.plugins.base.utils import load_required_binary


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
        PLUGINS_DIR,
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
