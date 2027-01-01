"""Shared test utilities for abx plugins.

Provides common helpers used across plugin test files:
- Plugin/hook discovery (get_plugin_dir, get_hook_script)
- Plugin config helpers (load_plugin_config, get_required_binaries)
- JSONL output parsing (parse_jsonl_output, parse_jsonl_records)
- Hook execution (run_hook, run_hook_and_parse)

Usage::

    from abx_plugins.plugins.base.testing import (
        get_plugin_dir, get_hook_script,
        parse_jsonl_output, parse_jsonl_records,
        run_hook, run_hook_and_parse,
    )
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, TextIO

SNAPSHOT_ISOLATION_ENV_KEYS = ("HOME", "SNAP_DIR", "ABXPKG_LIB_DIR", "PERSONAS_DIR")


def start_process_and_wait_for_ready(
    command: list[str],
    *,
    cwd: Path | str,
    env: Mapping[str, str],
    stderr: TextIO | int = subprocess.PIPE,
    timeout: float = 30.0,
) -> subprocess.Popen[str]:
    """Wait for the current hook's Process record before starting navigation."""
    process = subprocess.Popen(
        command,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=stderr,
        text=True,
        env=dict(env),
    )
    # A previous capture can leave a complete output file behind. Only the
    # readiness signal from this process establishes that listeners are live.
    assert process.stdout is not None
    line = ""
    try:
        if select.select([process.stdout], [], [], timeout)[0]:
            line = process.stdout.readline()
            record = json.loads(line) if line else {}
            if record.get("type") == "Process" and record.get("status") == "ready":
                return process
    except (ValueError, AttributeError):
        pass
    if process.poll() is None:
        process.kill()
    output, errors = process.communicate(timeout=5)
    raise AssertionError(
        f"Hook did not signal readiness within {timeout}s, rc={process.returncode}\n{line}{output}\n{errors}",
    )


def start_process_and_wait_for_file(
    command: list[str],
    path: Path,
    *,
    cwd: Path | str,
    env: Mapping[str, str],
    stderr: TextIO | int = subprocess.PIPE,
    ready: Callable[[Path], bool] | None = None,
    timeout: float = 30.0,
) -> subprocess.Popen[str]:
    """Start a real hook after arming an OS watcher for its readiness file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    process = subprocess.Popen(
        command,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=stderr,
        text=True,
        env=dict(env),
    )
    wait_for_file(path, process=process, ready=ready, timeout=timeout)
    return process


def wait_for_file(
    path: Path,
    *,
    process: subprocess.Popen[str],
    ready: Callable[[Path], bool] | None = None,
    timeout: float = 30.0,
) -> None:
    """Wait for a real hook's filesystem output or its process exit."""
    ready = ready or (lambda candidate: candidate.exists())
    deadline = time.monotonic() + timeout
    while not ready(path) and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if ready(path):
        return
    if process.poll() is None:
        process.kill()
    stdout, stderr = process.communicate(timeout=5)
    raise AssertionError(
        f"Hook did not publish {path} within {timeout}s; rc={process.returncode}\nstdout:\n{stdout}\nstderr:\n{stderr}",
    )


def get_plugin_dir(test_file: str) -> Path:
    """Get the plugin directory from a test file path.

    Usage:
        PLUGIN_DIR = get_plugin_dir(__file__)

    Args:
        test_file: The __file__ of the test module (e.g., test_screenshot.py)

    Returns:
        Path to the plugin directory (e.g., plugins/screenshot/)
    """
    return Path(test_file).parent.parent


def get_hook_script(plugin_dir: Path, pattern: str) -> Path | None:
    """Find a hook script in a plugin directory by pattern.

    Usage:
        HOOK = get_hook_script(PLUGIN_DIR, 'on_Snapshot__*_screenshot.*')

    Args:
        plugin_dir: Path to the plugin directory
        pattern: Glob pattern to match

    Returns:
        Path to the hook script or None if not found
    """
    matches = [
        path
        for path in plugin_dir.glob(pattern)
        if path.is_file() and os.access(path, os.X_OK)
    ]
    return matches[0] if matches else None


def load_plugin_config(plugin_dir: Path) -> dict[str, Any]:
    """Load a plugin's config.json."""
    return json.loads((plugin_dir / "config.json").read_text(encoding="utf-8"))


def get_required_binaries(plugin_dir: Path) -> list[dict[str, Any]]:
    """Return normalized required_binaries entries from config.json."""
    config = load_plugin_config(plugin_dir)
    required_binaries = config.get("required_binaries")
    if not isinstance(required_binaries, list):
        return []
    return [item for item in required_binaries if isinstance(item, dict)]


def get_hydrated_required_binaries(
    plugin_dir: Path,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return required_binaries hydrated through the runtime config implementation."""
    from abx_plugins.plugins.base.utils import (
        get_hydrated_required_binaries as runtime_required_binaries,
    )

    return runtime_required_binaries(plugin_dir / "config.json", environ=env)


def get_hydrated_required_binary(
    plugin_dir: Path,
    name: str,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return one hydrated required_binaries record by resolved binary name."""
    from abx_plugins.plugins.base.utils import (
        get_hydrated_required_binary as runtime_required_binary,
    )

    try:
        return runtime_required_binary(name, plugin_dir / "config.json", environ=env)
    except KeyError as err:
        raise AssertionError(
            f"{plugin_dir.name} config missing required_binaries entry for {name}",
        ) from err


def install_required_binary_from_config(
    plugin_dir: Path,
    name: str,
    env: Mapping[str, str] | None = None,
):
    """Install/load a binary using one hydrated config.json required_binaries record."""
    from abx_plugins.plugins.base.utils import load_required_binary_from_config

    return load_required_binary_from_config(
        name,
        plugin_dir / "config.json",
        environ=env,
        install=True,
    )


def install_binary_with_abxpkg(
    name: str,
    *,
    binproviders: str = "env",
    env: Mapping[str, str] | None = None,
    overrides: Mapping[str, Any] | None = None,
):
    """Install/load a binary directly with abxpkg providers."""
    from abxpkg import Binary
    from abx_plugins.plugins.base.utils import (
        abxpkg_native_overrides,
        build_binproviders,
    )

    binary = Binary(
        name=name,
        binproviders=build_binproviders(binproviders, environ=env),
        overrides=abxpkg_native_overrides(overrides),
    )
    try:
        return binary.load()
    except Exception:
        return binary.install()


def parse_jsonl_output(
    stdout: str,
    record_type: str = "ArchiveResult",
) -> dict[str, Any] | None:
    """Parse one hook's stdout. Use parse_jsonl_records for combined streams.

    Usage:
        result = parse_jsonl_output(stdout)
        if result and result['status'] == 'succeeded':
            print("Success!")

    Args:
        stdout: The stdout from a hook execution
        record_type: The record type to find (default: 'ArchiveResult')

    Returns:
        The parsed JSON dict or None if not found
    """
    matches = [
        record
        for record in parse_jsonl_records(stdout)
        if record.get("type") == record_type
    ]
    # The runner supplies a missing result. A second explicit result can hide
    # a cleanup failure behind an earlier success.
    if record_type == "ArchiveResult":
        assert len(matches) <= 1, f"Multiple ArchiveResult records: {matches}"
    return matches[0] if matches else None


def parse_jsonl_records(stdout: str) -> list[dict[str, Any]]:
    """Parse every record so diagnostics on stdout fail the hook's test."""
    records = []
    for line in stdout.split("\n"):
        if not line.strip():
            continue
        record = json.loads(line)
        assert isinstance(record, dict), f"Expected a JSON object on stdout: {line}"
        records.append(record)
    return records


def find_snapshot_env_path_collisions(
    env: Mapping[str, str | os.PathLike[str]],
) -> list[str]:
    """Return collisions where runtime support dirs overlap with SNAP_DIR."""
    raw_paths = {
        key: value for key in SNAPSHOT_ISOLATION_ENV_KEYS if (value := env.get(key))
    }
    if "SNAP_DIR" not in raw_paths:
        return []

    paths = {
        key: Path(value).expanduser().resolve(strict=False)
        for key, value in raw_paths.items()
    }
    snap_dir = paths["SNAP_DIR"]
    collisions: list[str] = []

    for key, path in paths.items():
        if key == "SNAP_DIR":
            continue
        if path == snap_dir:
            collisions.append(f"{key} must not equal SNAP_DIR ({snap_dir})")
            continue
        if snap_dir in path.parents:
            collisions.append(f"{key} must not be nested under SNAP_DIR ({path})")

    return collisions


def assert_isolated_snapshot_env(
    env: Mapping[str, str | os.PathLike[str]],
) -> None:
    """Assert that support dirs cannot pollute SNAP_DIR in tests."""
    collisions = find_snapshot_env_path_collisions(env)
    if collisions:
        details = "; ".join(collisions)
        raise AssertionError(
            f"Test runtime directories must stay isolated from SNAP_DIR. {details}",
        )


def run_hook(
    hook_script: Path,
    url: str,
    snapshot_id: str | None,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 60,
    extra_args: list[str] | None = None,
) -> tuple[int, str, str]:
    """Run a hook script and return (returncode, stdout, stderr).

    Usage:
        returncode, stdout, stderr = run_hook(
            HOOK, 'https://example.com', 'test-snap-123',
            cwd=tmpdir, env=os.environ.copy()
        )

    Args:
        hook_script: Path to the hook script
        url: URL to process
        snapshot_id: Explicit snapshot ID input (omit only if the hook does not need it)
        cwd: Working directory (default: current dir)
        env: Environment dict (default: os.environ copy)
        timeout: Timeout in seconds
        extra_args: Additional arguments to pass

    Returns:
        Tuple of (returncode, stdout, stderr)
    """
    if env is None:
        env = os.environ.copy()

    assert_isolated_snapshot_env(env)

    cmd = [str(hook_script)]

    cmd.append(f"--url={url}")
    if snapshot_id is not None:
        cmd.append(f"--snapshot-id={snapshot_id}")
    if extra_args:
        cmd.extend(extra_args)

    try:
        result = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        # TimeoutExpired.__str__ omits the captured hook output, leaving CI
        # unable to identify the operation that stalled.
        stdout = error.stdout or b""
        stderr = error.stderr or b""
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        raise AssertionError(
            f"Hook timed out after {timeout}s: {hook_script}\nstdout:\n{stdout}\nstderr:\n{stderr}",
        ) from error
    return result.returncode, result.stdout, result.stderr


def run_hook_and_parse(
    hook_script: Path,
    url: str,
    snapshot_id: str | None,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 60,
    extra_args: list[str] | None = None,
    record_type: str = "ArchiveResult",
) -> tuple[int, dict[str, Any] | None, str]:
    """Run a hook and parse the first matching JSONL record.

    Convenience wrapper combining run_hook() + parse_jsonl_output().

    Returns:
        Tuple of (returncode, parsed_record_or_None, stderr)
    """
    returncode, stdout, stderr = run_hook(
        hook_script,
        url,
        snapshot_id,
        cwd=cwd,
        env=env,
        timeout=timeout,
        extra_args=extra_args,
    )
    record = parse_jsonl_output(stdout, record_type=record_type)
    return returncode, record, stderr
