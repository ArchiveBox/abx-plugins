# ci-environment: provider-public
"""Exercise the same cross-origin frames and saved metadata as the library."""

from pathlib import Path

import pytest
from abx_plugins.plugins.base.testing import (
    get_hook_script,
    parse_jsonl_output,
    run_hook,
)
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session
from abx_plugins.plugins.sociallist.presentation import snapshot_preview_metadata


@pytest.mark.parametrize(
    ("url", "author", "permalink"),
    [
        (
            "https://www.troyhunt.com/introducing-have-i-been-pwned/",
            "Joshka",
            "#comment-1150007346",
        ),
        (
            "https://haxe.org/manual/introduction.html",
            "limebuilder",
            "#issuecomment-985954878",
        ),
        (
            "https://os.phil-opp.com/freestanding-rust-binary/",
            "sunjay",
            "#discussioncomment-861777",
        ),
        (
            "https://css-tricks.com/snippets/css/a-guide-to-flexbox/",
            "Bill Webb",
            "#comment-355721",
        ),
    ],
)
def test_article_comments(tmp_path, ensure_chrome_test_prereqs, url, author, permalink):
    plugins = Path(__file__).resolve().parents[2]
    with chrome_session(tmp_path, test_url=url, timeout=45) as (_, _, chrome, env):
        for name in ("seo", "comments"):
            hook = get_hook_script(plugins / name, f"on_Snapshot__*_{name}.js")
            assert hook
            target = chrome.parent / name
            target.mkdir(exist_ok=True)
            code, out, err = run_hook(hook, url, None, cwd=target, env=env)
            assert code == 0, err
            record = parse_jsonl_output(out)
            assert record and record["status"] == "succeeded", out
        path = record["output_str"]
        assert path == "comments/comments.json"
        post = snapshot_preview_metadata[path]((chrome.parent / path).read_bytes(), url)
        assert post["@context"] == "https://schema.org"
        assert post["@type"] == "SocialMediaPosting" and post["url"] == url
        assert post["headline"] and post["articleBody"]
        comment = next(c for c in post["comment"] if c["url"].endswith(permalink))
        assert comment["author"]["name"] == author
        assert comment["text"] and comment["parentItem"]["@id"] == url
        if author == "limebuilder":
            assert any(s["name"] == "👍" for s in comment["interactionStatistic"])
        else:
            child = comment["comment"][0]
            assert child["text"] and child["parentItem"]["@id"] == comment["url"]
