# ci-environment: provider-public
from pathlib import Path

from abx_plugins.plugins.base.social_testing import capture_public


def test_mastodon_capture(tmp_path):
    result = capture_public(Path(__file__).resolve().parents[1], tmp_path)
    first = result["comment"][0]
    assert first["parentItem"]["@id"] == result.get("@id", result["url"])
    assert first["articleBody"]
    assert result["author"]["name"] == "@Gargron"
    assert first["author"]["url"].startswith("https://")
    assert any(c.get("comment") for c in result["comment"])
    assert "<p>" not in first["articleBody"]
