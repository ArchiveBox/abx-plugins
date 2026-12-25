# ci-environment: provider-public
"""Read an actual thread from the same capture used in the screenshot gallery."""

import json
import os
from pathlib import Path

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    install_required_binary_from_config,
    load_plugin_config,
    parse_jsonl_output,
    run_hook,
)
from abx_plugins.plugins.sociallist.presentation import (
    snapshot_preview_metadata,
    static_records,
)

PLUGIN = Path(__file__).resolve().parents[1]


def test_nested_forum_posts(tmp_path):
    config = load_plugin_config(PLUGIN)
    page = json.loads((PLUGIN / config["screenshot"]).read_text())["app_page"]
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
    records = snapshot_preview_metadata[path]((tmp_path / path).read_bytes(), url)
    # The portable reader must project exactly the same JSONL, including
    # nested replies, from the files available in the export.
    assert static_records(tmp_path, [path], url) == {path: records}
    posts = {r["item"]["data"]["id"]: r["item"] for r in records if r["type"] == "post"}
    assert posts[1]["data"]["title"] == "Y Combinator"
    assert posts[15]["data"]["parent"] == 1
    assert posts[17]["data"]["parent"] == 15
    assert posts[17]["author"] == "pg"
