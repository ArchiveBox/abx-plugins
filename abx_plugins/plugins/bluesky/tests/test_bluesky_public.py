# ci-environment: provider-public
from pathlib import Path

from abx_plugins.plugins.base.social_testing import capture_public


def test_bluesky_capture(tmp_path):
    result = capture_public(Path(__file__).resolve().parents[1], tmp_path)
    assert result["author"]["name"] == "@archive.org"
    assert result["interactionStatistic"][0]["interactionType"].endswith("/LikeAction")
    assert (
        tmp_path / "bluesky" / result["image"][0]["contentUrl"]
    ).stat().st_size > 1000
    assert any(c["interactionStatistic"] for c in result["comment"])
