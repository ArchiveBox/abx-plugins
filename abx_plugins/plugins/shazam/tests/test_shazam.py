import json
import os
import subprocess
import sys
from collections import deque
from pathlib import Path

import pytest

from abx_plugins.plugins.base.audio import audio_streams, probe
from abx_plugins.plugins.base.testing import (
    install_required_binary_from_config,
    run_hook,
)
from abx_plugins.plugins.shazam.recognition import (
    MAX_REQUESTS,
    recognition_windows,
    single_song,
    window,
)


PLUGIN_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def ffmpeg_tools():
    # These tests create media before running any hook, so the hook's
    # abxpkg shebang has not installed the declared dependency yet.
    binary = install_required_binary_from_config(PLUGIN_DIR, "ffmpeg")
    assert binary and binary.loaded_abspath
    # The provider can project just ffmpeg into env/bin. Both tools ship
    # together in the actual package directory.
    ffmpeg = Path(binary.loaded_abspath).resolve(strict=True)
    ffprobe = ffmpeg.with_name("ffprobe")
    assert os.access(ffprobe, os.X_OK)
    return str(ffmpeg), str(ffprobe)


@pytest.mark.parametrize("seconds", [5, 5.01, 12, 12.1, 30, 30.01, 1800, 10800])
def test_saved_audio_duration_and_coverage(tmp_path, seconds, ffmpeg_tools):
    ffmpeg, ffprobe = ffmpeg_tools
    # Compressed silence makes the real three-hour boundary cheap to probe.
    path = tmp_path / "capture.flac"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=8000:cl=mono",
            "-t",
            str(seconds),
            str(path),
        ],
        check=True,
    )
    for low, high in [(5, 10800), (30, 1800)]:
        streams = probe(path, ffprobe, low, high)
        assert bool(streams) == (low < seconds < high)
        if streams:
            assert streams[0]["video"] is False
    if 5 < seconds < 1800:
        start, end, wav = window(path, ffmpeg, 0)
        assert start == 0
        assert end == pytest.approx(min(12, seconds))
        assert wav.startswith(b"RIFF")
    requests = deque(range(1, MAX_REQUESTS + 1))
    if 5 < seconds <= 600:
        # Consume every probe to exercise the worst case of no recognition.
        # Even then a short recording must never trigger a fourth request.
        [stream] = probe(path, ffprobe, 5, 10800)
        stream["path"] = path.name
        probes = list(recognition_windows(path, ffmpeg, stream, {}, requests))
        fractions = [0.5, 0.25, 0.75] if seconds >= 24 else [0.5]
        assert [middle for _, middle, _ in probes] == pytest.approx(
            [seconds * fraction for fraction in fractions],
        )
        for _, middle, (start, end, _) in probes:
            assert (start + end) / 2 == pytest.approx(middle, abs=0.01)
    if seconds == 1800:
        # A short file can consume three attempts before a long recording.
        # The latter must only get the remaining 27, even with no matches.
        clip = tmp_path / "a.flac"
        subprocess.run(
            [ffmpeg, "-v", "error", "-i", str(path), "-t", "30", str(clip)],
            check=True,
        )
        probes = [
            list(recognition_windows(media, ffmpeg, item, {}, requests))
            for media, item in audio_streams(tmp_path, ffprobe, 5, 10800)
        ]
        assert [len(group) for group in probes] == [3, 27]
        assert [n for group in probes for n, _, _ in group] == list(range(1, 31))
        assert [middle for _, middle, _ in probes[1][:3]] == [900, 450, 1350]
        assert not requests


def test_video_with_and_without_audio(tmp_path, ffmpeg_tools):
    from abx_plugins.plugins.base.audio import media_files

    ffmpeg, ffprobe = ffmpeg_tools
    root = tmp_path / "snapshot"
    root.mkdir()
    video = root / "clip.mp4"
    silent = root / "silent.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=size=64x64:rate=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=16000:cl=mono",
            "-t",
            "32",
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            str(video),
        ],
        check=True,
    )
    subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(video), "-an", "-c:v", "copy", str(silent)],
        check=True,
    )
    (root / "alias.mp4").symlink_to(video)
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(video.read_bytes())
    (root / "outside.mp4").symlink_to(outside)
    assert len(list(media_files(root))) == 2
    assert probe(silent, ffprobe, 30, 1800) == []
    stream = probe(video, ffprobe, 30, 1800)[0]
    assert stream["stream"] == 1
    assert stream["video"] is True

    # Different downloaders can rewrite only the container metadata. A
    # duplicate must not consume another lookup or produce a second song.
    remux = root / "remux.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-i",
            str(video),
            "-c",
            "copy",
            "-metadata",
            "comment=remux",
            str(remux),
        ],
        check=True,
    )
    assert video.read_bytes() != remux.read_bytes()
    assert probe(remux, ffprobe, 30, 1800) == [stream]
    assert len(list(audio_streams(root, ffprobe, 30, 1800))) == 1


def test_early_stop_requires_a_match_for_the_recording():
    # Real Marine Band capture. Shazam returned two unrelated candidates
    # and a shorter performance of the tagged march within 30 seconds.
    item = json.loads(
        (Path(__file__).parent / "fixtures/liberty-bell.json").read_text(),
    )
    assert [track["title"] for track in item["tracks"] if single_song(item, track)] == [
        "The Liberty Bell",
    ]


def test_disabled_hook(tmp_path):
    code, output, errors = run_hook(
        next(PLUGIN_DIR.glob("on_Snapshot*.py")),
        json.loads((PLUGIN_DIR / "screenshot.json").read_text())["url"],
        None,
        cwd=tmp_path,
        env=dict(os.environ, SNAP_DIR=str(tmp_path), SHAZAM_ENABLED="false"),
    )
    assert code == 0, errors
    assert json.loads(output)["status"] == "skipped"
    assert not (tmp_path / "shazam" / "shazam.json").exists()


def test_failed_rescan_preserves_matches(tmp_path):
    output = tmp_path / "shazam" / "shazam.json"
    output.parent.mkdir()
    saved = json.loads((PLUGIN_DIR / "tests/fixtures/liberty-bell.json").read_text())
    report = json.dumps({"files": [saved]})
    output.write_text(report)

    # A missing decoder on the new machine must not erase a previous capture.
    hook = next(PLUGIN_DIR.glob("on_Snapshot*.py"))
    url = json.loads((PLUGIN_DIR / "screenshot.json").read_text())["url"]
    # Run the script with this interpreter so dependency installation can't
    # replace the missing binary before the hook observes the failure.
    result = subprocess.run(
        [sys.executable, str(hook), f"--url={url}"],
        cwd=tmp_path,
        env=dict(
            os.environ,
            SNAP_DIR=str(tmp_path),
            SHAZAM_ENABLED="true",
            FFMPEG_BINARY=str(tmp_path / "ffmpeg"),
        ),
        text=True,
        capture_output=True,
    )
    assert result.returncode == 1, result.stderr
    assert json.loads(result.stdout)["status"] == "failed"
    assert output.read_text() == report
