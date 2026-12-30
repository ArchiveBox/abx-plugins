# ci-environment: provider-public
from pathlib import Path

from abx_plugins.plugins.base.social_testing import capture_public


def test_mediawiki_capture(tmp_path):
    result = capture_public(Path(__file__).resolve().parents[1], tmp_path)
    assert result["@type"] == "Article"
    assert "space telescope" in result["articleBody"].lower()
    assert result["version"] and result["citation"]
    assert "{{" in (tmp_path / "mediawiki/source.wiki").read_text()
    assert (tmp_path / "mediawiki/history.json").is_file()
    assert (tmp_path / "mediawiki/talk.wiki").is_file()
    assert result["headline"] in (tmp_path / "mediawiki/content.html").read_text()
    assert (tmp_path / "mediawiki/content.txt").read_text() == result["articleBody"]


def test_historical_revision(tmp_path):
    result = capture_public(
        Path(__file__).resolve().parents[1],
        tmp_path,
        "https://en.wikipedia.org/w/index.php?title=Web_archiving&oldid=1387506547",
    )
    assert result["version"] == 1387506547
    assert result["headline"] == "Web archiving"
    source = (tmp_path / "mediawiki/source.wiki").read_text()
    assert "[[" in source and "[[" not in result["articleBody"]
    assert "Web archiving" in result["articleBody"]
    assert (tmp_path / "mediawiki/content.txt").read_text() == result["articleBody"]
    assert result["hasPart"][0]["version"] == result["version"]
