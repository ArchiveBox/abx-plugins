# ci-environment: provider-public
from pathlib import Path

from abx_plugins.plugins.base.social_testing import capture_public


def test_gitlab_capture(tmp_path):
    result = capture_public(Path(__file__).resolve().parents[1], tmp_path)
    first = result["comment"][0]
    assert first["parentItem"]["@id"] == result.get("@id", result["url"])
    assert first["articleBody"]
    assert result["author"]["name"] == "jacobvosmaer"
    assert first["author"]["name"] == "sytses"
    assert "#note_" in first["url"]
    assert result["comment"][1]["author"]["name"] == "vsizov"
