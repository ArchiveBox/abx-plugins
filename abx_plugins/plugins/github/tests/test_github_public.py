# ci-environment: provider-public
from pathlib import Path

from abx_plugins.plugins.base.social_testing import capture_public


def test_github_capture(tmp_path):
    result = capture_public(Path(__file__).resolve().parents[1], tmp_path)
    assert result["headline"] == "Add full-text search"
    assert any(c.get("about") == "search.py" for c in result["comment"])
    assert "diff --git" in (tmp_path / "github/changes.diff").read_text()


def test_discussion(tmp_path):
    result = capture_public(
        Path(__file__).resolve().parents[1],
        tmp_path,
        "https://github.com/ArchiveBox/ArchiveBox/discussions/1933",
    )
    assert result["author"]["name"] == "moonbase25"
    reply = result["comment"][0]
    assert reply["author"]["name"] == "pirate"
    assert reply["interactionStatistic"][0]["userInteractionCount"] >= 1
    assert "Much appreciated" in reply["comment"][0]["articleBody"]


def test_release(tmp_path):
    result = capture_public(
        Path(__file__).resolve().parents[1],
        tmp_path,
        "https://github.com/cli/cli/releases/tag/v2.60.0",
    )
    assert result["version"] == "v2.60.0"
    assert any(asset["name"].endswith(".deb") for asset in result["hasPart"])
    assert not list((tmp_path / "github").glob("*.deb"))
