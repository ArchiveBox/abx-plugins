import subprocess

import pytest

from abx_plugins.plugins.base.audio import windows, probe


@pytest.mark.parametrize("seconds", [5, 5.01, 12, 12.1, 30, 30.01, 1800, 10800])
def test_saved_audio_duration_and_coverage(tmp_path, seconds):
    # Compressed silence makes the real three-hour boundary cheap to probe.
    path = tmp_path / "capture.flac"
    subprocess.run(
        [
            "ffmpeg",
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
        streams = probe(path, "ffprobe", low, high)
        assert bool(streams) == (low < seconds < high)
    if 5 < seconds < 1800:
        spans = [(start, end) for start, end, _ in windows(path, "ffmpeg", 0)]
        assert spans[0][0] == 0
        assert spans[-1][1] == pytest.approx(seconds)
        assert all(5 < end - start <= 12 for start, end in spans)
        assert all(first[1] > second[0] for first, second in zip(spans, spans[1:]))


def test_video_with_and_without_audio(tmp_path):
    from abx_plugins.plugins.base.audio import media_files

    root = tmp_path / "snapshot"
    root.mkdir()
    video = root / "clip.mp4"
    silent = root / "silent.mp4"
    subprocess.run(
        [
            "ffmpeg",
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
        ["ffmpeg", "-v", "error", "-i", str(video), "-an", "-c:v", "copy", str(silent)],
        check=True,
    )
    (root / "alias.mp4").symlink_to(video)
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(video.read_bytes())
    (root / "outside.mp4").symlink_to(outside)
    assert len(list(media_files(root))) == 2
    assert probe(silent, "ffprobe", 30, 1800) == []
    assert probe(video, "ffprobe", 30, 1800)[0]["stream"] == 1
