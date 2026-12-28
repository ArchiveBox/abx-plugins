# ci-environment: provider-public
"""Read an actual thread from the same capture used in the screenshot gallery."""

import json
import os
from pathlib import Path

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    install_required_binary_from_config,
    parse_jsonl_output,
    run_hook,
)
from abx_plugins.plugins.jsonld.cards import static_records, read_document

PLUGIN = Path(__file__).resolve().parents[1]


def test_nested_forum_posts(tmp_path):
    page = json.loads((PLUGIN / "screenshot.json").read_text())["app_page"]
    url = next(url for url in page["urls"] if url.endswith("/item?id=1"))
    forum = PLUGIN.parent / "forumdl"
    hook = get_hook_script(forum, "on_Snapshot__*_forumdl.*")
    assert hook
    binary = install_required_binary_from_config(forum, "forum-dl")
    assert binary and binary.abspath
    code, stdout, stderr = run_hook(
        hook,
        url,
        None,
        cwd=tmp_path,
        env=dict(
            os.environ,
            SNAP_DIR=str(tmp_path),
            FORUMDL_BINARY=str(binary.abspath),
        ),
        timeout=90,
    )
    assert code == 0, stderr
    result = parse_jsonl_output(stdout)
    assert result and result["status"] == "succeeded", stdout
    path = result["output_str"]
    assert path == "forumdl/discussion-forum-posting.jsonld"
    topic = read_document((tmp_path / path).read_bytes(), url)
    assert static_records(tmp_path, [path]) == {path: topic}
    assert topic["@type"] == "DiscussionForumPosting"
    assert topic["identifier"] == "1" and topic["headline"] == "Y Combinator"
    parent = next(p for p in topic["comment"] if p["identifier"] == "15")
    reply = next(c for c in parent["comment"] if c["identifier"] == "17")
    assert reply["@type"] == "Comment" and reply["author"]["name"] == "pg"
