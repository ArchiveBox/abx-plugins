# ci-environment: provider-public
from pathlib import Path

from abx_plugins.plugins.base.social_testing import capture_public


def test_stackexchange_capture(tmp_path):
    result = capture_public(Path(__file__).resolve().parents[1], tmp_path)
    assert result["@type"] == "Question"
    assert result["acceptedAnswer"]["@type"] == "Answer"
    assert (
        result["acceptedAnswer"]["interactionStatistic"][0]["userInteractionCount"] > 0
    )
    assert any(a.get("comment") for a in result["suggestedAnswer"])
    assert (tmp_path / "stackexchange/revisions.json").stat().st_size > 100
    assert result["encoding"]["contentUrl"] == "revisions.json"
