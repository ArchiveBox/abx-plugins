"""Exercise podcast-archiver against the gallery's public podcast feed."""

import json
import os
import subprocess
import sys
from pathlib import Path

from abx_plugins.plugins.base.testing import install_required_binary_from_config

PLUGIN = Path(__file__).resolve().parent.parent
HOOK = next(PLUGIN.glob("on_Snapshot__*"))


def test_live_podcast_capture(tmp_path):
    env = os.environ.copy()
    env.update(
        SNAP_DIR=str(tmp_path),
        ABXPKG_LIB_DIR=str(tmp_path / "lib"),
        PODCAST_ARCHIVER_MAX_EPISODES="1",
        PODCAST_ARCHIVER_TIMEOUT="180",
    )
    binary = install_required_binary_from_config(PLUGIN, "podcast-archiver", env=env)
    assert binary and binary.loaded_abspath
    env["PODCAST_ARCHIVER_BINARY"] = str(binary.loaded_abspath)
    result = subprocess.run(
        [sys.executable, str(HOOK), "--url=https://feeds.npr.org/510289/podcast.xml"],
        env=env,
        capture_output=True,
        text=True,
        timeout=200,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert json.loads(lines[0]) == {
        "type": "Process",
        "status": "ready",
        "output_str": "Podcast Archiver ready",
    }
    record = json.loads(lines[-1])
    assert record["status"] == "succeeded"
    audio = tmp_path / record["output_str"]
    assert audio.is_file() and audio.stat().st_size > 1000
    assert list(audio.parent.glob("*.info.json"))
    assert json.loads(audio.with_suffix(".info.json").read_text())["author"]
    (cover,) = audio.parent.glob("cover.*")
    assert cover.stat().st_size > 1000
    assert cover.read_bytes().startswith((b"\xff\xd8\xff", b"\x89PNG", b"RIFF"))


def test_disabled(tmp_path):
    env = os.environ.copy()
    env.update(SNAP_DIR=str(tmp_path), PODCAST_ARCHIVER_ENABLED="false")
    result = subprocess.run(
        [sys.executable, str(HOOK), "--url=https://example.com"],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0
    assert json.loads(result.stdout.splitlines()[-1])["status"] == "skipped"


def test_unreachable_source_is_not_fetched_again(tmp_path, ensure_chrome_test_prereqs):
    import socket

    from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
        CHROME_NAVIGATE_HOOK,
        chrome_session,
    )

    # A closed local port yields a real failed Chrome navigation.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/feed"
    with chrome_session(tmp_path, test_url=url, navigate=False) as (_, _, chrome, env):
        navigation = subprocess.run(
            [str(CHROME_NAVIGATE_HOOK), f"--url={url}"],
            cwd=chrome,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert navigation.returncode != 0, navigation.stdout
        state = json.loads((chrome / "navigation.json").read_text())
        assert "ERR_CONNECTION_REFUSED" in state["error"], state
        result = subprocess.run(
            [sys.executable, str(HOOK), f"--url={url}"],
            cwd=chrome.parent,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 1, result.stderr
        assert json.loads(result.stdout.splitlines()[-1]) == {
            "type": "ArchiveResult",
            "status": "failed",
            "output_str": "Source navigation failed",
        }
