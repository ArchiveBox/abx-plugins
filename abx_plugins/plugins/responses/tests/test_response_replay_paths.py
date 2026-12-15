import json
import os
import sys
from pathlib import Path

from abx_plugins.plugins.responses.presentation import (
    _encoded_responses_image_url,
    _index_responses_paths_for_html_images,
    rewrite_replay_document,
)


def test_indexed_replay_resolves_common_parent_once(tmp_path):
    responses = tmp_path / "responses"
    saved = responses / "all"
    saved.mkdir(parents=True)
    (responses / "index.jsonl").touch()
    paths = [f"{i}.png" for i in range(40)]
    for path in paths:
        (saved / path).touch()
    (saved / "internal.png").symlink_to(saved / paths[0])
    outside = tmp_path / "outside.png"
    outside.touch()
    (saved / "external.png").symlink_to(outside)
    (responses / "external-dir").symlink_to(tmp_path, target_is_directory=True)
    relative = [f"all/{path}" for path in paths]
    relative += [
        "all/internal.png",
        "all/external.png",
        "external-dir/outside.png",
        "all/missing.png",
    ]
    records: list[dict] = [
        {
            "method": "GET",
            "status": 200,
            "url": f"https://example.com/{path}",
            "path": path,
        }
        for path in relative
    ]
    encoded: list[str] = []
    for path in relative:
        key = _encoded_responses_image_url(f"https://example.com/{path}", None)
        assert key is not None
        encoded.append(key)

    # Several request URLs can share a saved body. A later valid response
    # wins, while a missing body cannot override a valid earlier record.
    records.extend(
        [
            {**records[0], "path": relative[1]},
            {**records[0], "path": relative[-1]},
        ],
    )
    resolved = []
    checked = []

    def observe(code, offset, callee, arg0):
        if callee is Path.resolve:
            resolved.append(arg0)
        if callee is (os.open if hasattr(os, "O_PATH") else Path.lstat):
            checked.append(arg0)

    tool_id = next(tool for tool in range(6) if sys.monitoring.get_tool(tool) is None)
    sys.monitoring.use_tool_id(tool_id, "response-path-lookups")
    sys.monitoring.register_callback(tool_id, sys.monitoring.events.CALL, observe)
    sys.monitoring.set_events(tool_id, sys.monitoring.events.CALL)
    try:
        actual = _index_responses_paths_for_html_images(
            tmp_path,
            "dom/output.html",
            set(encoded),
            records=records,
        )
    finally:
        sys.monitoring.set_events(tool_id, 0)
        sys.monitoring.register_callback(tool_id, sys.monitoring.events.CALL, None)
        sys.monitoring.free_tool_id(tool_id)

    assert actual == {
        **dict(zip(encoded[:40], (f"../responses/all/{path}" for path in paths))),
        encoded[0]: "../responses/all/1.png",
        encoded[40]: "../responses/all/0.png",
    }
    assert checked.count(saved / paths[1]) == 1
    # Linux opens each inode directly; portable systems resolve shared parents
    # once. Neither should rewalk the ancestors for every ordinary response.
    assert resolved.count(saved) == (0 if hasattr(os, "O_PATH") else 1)
    assert not any(path in resolved for path in (saved / name for name in paths))


def test_replay_uses_snapshot_urls_through_a_directory_symlink(tmp_path):
    snapshot = tmp_path / "snapshots" / "20261210" / "github.com" / "saved"
    responses = snapshot / "responses"
    responses.mkdir(parents=True)
    (responses / "logo.png").touch()
    url = "https://github.com/logo.png"
    (responses / "index.jsonl").write_text(
        json.dumps({"method": "GET", "status": 200, "url": url, "path": "logo.png"}),
    )
    alias = tmp_path / "1796924792.287771"
    alias.symlink_to(snapshot, target_is_directory=True)
    output, count = rewrite_replay_document(
        f'<img src="{url}">',
        snapshot_root=alias,
        rel_path="dom/output.html",
        content_type="text/html",
    )
    assert count == 1
    assert output == '<img src="../responses/logo.png">'


def test_replay_collects_aliases_from_the_original_dom(tmp_path):
    dom = tmp_path / "dom" / "output.html"
    dom.parent.mkdir()
    responses = tmp_path / "responses"
    responses.mkdir()
    original = "https://example.com/original.png"
    proxy = "https://example.com/proxy.png"
    source = (
        f'<html><body><img src="{proxy}" data-canonical-src="{original}" />'
        f'<img src="{original}"></body></html>'
    )
    dom.write_text(source)
    (responses / "saved.png").touch()
    (responses / "index.jsonl").write_text(
        json.dumps({"method": "GET", "status": 200, "url": proxy, "path": "saved.png"})
        + "\n",
    )
    args = dict(
        snapshot_root=tmp_path,
        rel_path="dom/output.html",
        content_type="text/html",
    )
    ordinary, count = rewrite_replay_document(source, source_text=source, **args)
    assert (ordinary, count) == rewrite_replay_document(source, **args)
    assert ordinary.count('src="../responses/saved.png"') == 2
    assert count == 2

    # A changed display string must not become the source of canonical aliases.
    display = source.replace("data-canonical-src", "data-display-only")
    rewritten, count = rewrite_replay_document(display, source_text=source, **args)
    assert rewritten.count('src="../responses/saved.png"') == 2
    assert count == 2
