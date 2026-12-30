"""Live frames and retained frames belong to a single capture attempt."""

import hashlib
import json
import subprocess
import time
from pathlib import Path

import pytest

from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session

HOOK = Path(__file__).parents[1] / "on_Snapshot__02_chrome_screencast.daemon.bg.js"


@pytest.mark.usefixtures("ensure_chrome_test_prereqs")
def test_retained_frames_follow_keep_across_recaptures(tmp_path, chrome_test_url):
    with chrome_session(
        tmp_path,
        test_url=chrome_test_url,
        env_overrides={"TMP_DIR": str(tmp_path / "runtime")},
    ) as (_, _, chrome, env):
        live = (
            Path(env["TMP_DIR"])
            / "chrome_screencast"
            / hashlib.sha256(env["SNAP_DIR"].encode()).hexdigest()
        )
        output = chrome.parent / "chrome_screencast"
        # Frame 15 triggers live pruning. The default live buffer held ten,
        # so this boundary exercises retention above the former limit.
        for keep, count in ((15, 15), (1, 2), (0, 1)):
            cast = subprocess.Popen(
                [str(HOOK), f"--url={chrome_test_url}"],
                cwd=chrome.parent,
                env=env
                | {"CHROME_SCREENCAST_KEEP": str(keep), "CHROME_SCREENCAST_FPS": "5"},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 20
                frame = live / f"frame-{count:06d}.jpg"
                while (
                    cast.poll() is None
                    and not frame.is_file()
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.05)
            finally:
                cast.terminate()
                stdout, stderr = cast.communicate(timeout=10)
            assert cast.returncode == 0, stderr
            ready, result = map(json.loads, stdout.splitlines())
            assert (ready["type"], ready["status"]) == ("Process", "ready")
            assert result["status"] == "succeeded", result
            assert int(result["output_str"].split()[0]) >= count, result
            files = list(output.glob("frame-*.jpg"))
            assert len(files) == keep
            assert all(p.read_bytes().startswith(b"\xff\xd8\xff") for p in files)
            assert not list(live.glob("*.jpg"))
