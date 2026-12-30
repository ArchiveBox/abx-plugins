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


def test_reply_permalink(tmp_path):
    url = "https://bsky.app/profile/isurusbichurus.bsky.social/post/3n5eemyjbm22x"
    result = capture_public(Path(__file__).resolve().parents[1], tmp_path, url)
    assert result["author"]["name"] == "@archive.org"
    reply = result["comment"][0]
    assert reply["url"] == url
    assert reply["parentItem"]["@id"] == result["@id"]
    assert "Any info" in reply["articleBody"]
