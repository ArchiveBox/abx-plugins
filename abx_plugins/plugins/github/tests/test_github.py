from pathlib import Path

from abx_plugins.plugins.base.social_testing import check_url_hook


def test_github_hook(tmp_path):
    check_url_hook(
        Path(__file__).resolve().parents[1],
        tmp_path,
        filename="DiscussionForumPosting.jsonld",
    )
