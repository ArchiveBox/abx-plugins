import pytest
import json
import os
import sys
from pathlib import Path

from abx_plugins.plugins.responses.presentation import (
    _encoded_responses_image_url,
    _index_responses_paths_for_html_images,
    replay_asset_path,
    rewrite_replay_document,
)


@pytest.mark.parametrize(
    "script",
    ["0r-4a2b771052825f69.js", "ScrollTrigger.el9mRxnR.js", "client.pJ-PYQgA.js"],
)
def test_relative_module_imports_use_the_recorded_url(tmp_path, script):
    legacy = "all/20261024T192541__GET__0139ea00-41e7-4a17-8d24-cc44ebc55e05__https_3A_2F_2Fsea2.discourse-cdn.com_2Fflex002_2Ftheme-javascrip.js"
    assert replay_asset_path(tmp_path, legacy) == f"responses/{legacy}"
    assert replay_asset_path(tmp_path, "all/main.js") is None
    directory = tmp_path / "responses/all"
    directory.mkdir(parents=True)
    body = "all/20261029T153209__GET__0r-4a2b77105282.js"
    record = {
        "method": "GET",
        "status": 200,
        "url": f"https://github.githubassets.com/assets/{script}",
        "path": f"./{body}",
    }
    index = directory.parent / "index.jsonl"
    index.write_text(json.dumps(record) + "\n")
    mirrored = f"wget/github.githubassets.com/assets/{script}"
    relative = f"responses/all/{script}"
    assert replay_asset_path(tmp_path, mirrored) == f"responses/{body}"
    assert replay_asset_path(tmp_path, relative) == f"responses/{body}"
    assert replay_asset_path(tmp_path, mirrored.replace("/assets/", "/other/")) is None
    other = dict(record, url=f"https://github.com/{script}", path="all/other.js")
    with index.open("a") as output:
        output.write(json.dumps(other) + "\n")
    assert replay_asset_path(tmp_path, relative) is None
    assert replay_asset_path(tmp_path, mirrored) == f"responses/{body}"
    for changes in ({"path": "../private.js"}, {"status": 404}, {"method": "POST"}):
        index.write_text(json.dumps(record | changes) + "\n")
        assert replay_asset_path(tmp_path, mirrored) is None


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


def test_github_readme_attachment_matches_saved_image():
    original = "https://github.com/ArchiveBox/abxpkg/assets/511499/a9980217-f39e-434e-b266-20cd6feb17c3"
    saved = "https://private-user-images.githubusercontent.com/511499/332288580-a9980217-f39e-434e-b266-20cd6feb17c3.png"
    key = _encoded_responses_image_url(original, None)
    assert key and key == _encoded_responses_image_url(saved, None)
    assert key != _encoded_responses_image_url(saved.replace("511499", "511490"), None)
    assert key != _encoded_responses_image_url(
        saved.replace("githubusercontent.com", "github.com"),
        None,
    )


def test_replay_srcset_selects_only_saved_candidates(tmp_path):
    root = tmp_path / "responses"
    root.mkdir()
    records = []
    for width in (400, 1280):
        name = f"saved-{width}.webp"
        (root / name).touch()
        records.append(
            json.dumps(
                {
                    "method": "GET",
                    "status": 200,
                    "url": f"https://mistral.ai/_astro/news.webp?w={width}&v=1",
                    "path": name,
                },
            ),
        )
    (root / "index.jsonl").write_text("\n".join(records))
    candidates = ", ".join(
        f"/_astro/news.webp?w={w}&amp;v=1 {w}w" for w in (400, 768, 1280)
    )
    source = f'<picture><source srcset="{candidates}"><img srcset="data:image/gif;base64,R0lGODlh 1x, /_astro/news.webp?w=1280&amp;v=1 2x"></picture>'
    output, _ = rewrite_replay_document(
        source,
        snapshot_root=tmp_path,
        rel_path="dom/output.html",
        content_type="text/html",
        page_url="https://mistral.ai/news/",
    )
    assert output == (
        '<picture><source srcset="../responses/saved-400.webp 400w, ../responses/saved-1280.webp 1280w">'
        '<img srcset="data:image/gif;base64,R0lGODlh 1x, ../responses/saved-1280.webp 2x"></picture>'
    )


def test_replay_css_font_after_escaped_selector(tmp_path):
    root = tmp_path / "responses"
    root.mkdir()
    (root / "font.woff2").touch()
    (root / "index.jsonl").write_text(
        "\n".join(
            json.dumps(
                {
                    "method": "GET",
                    "status": 200,
                    "url": "https://mistral.ai/" + url,
                    "path": path,
                },
            )
            for url, path in (
                ("style.css", "style.css"),
                ("fonts/alt.woff2", "font.woff2"),
            )
        ),
    )
    text = r""".before\:content-\[\'\'\]:before{--tw-content:""}@font-face{src:url(/fonts/alt.woff2)format("woff2")}"""
    result, count = rewrite_replay_document(
        text,
        snapshot_root=tmp_path,
        rel_path="responses/style.css",
        content_type="text/css",
    )
    assert count == 1
    assert result == text.replace("/fonts/alt.woff2", '"font.woff2"')
    output, _ = rewrite_replay_document(
        '<link rel="preload" href="/fonts/alt.woff2" as="font">',
        snapshot_root=tmp_path,
        rel_path="dom/output.html",
        content_type="text/html",
        page_url="https://mistral.ai/news/",
    )
    assert 'href="../responses/font.woff2"' in output


def test_saved_app_uses_its_initial_path_for_requests_in_the_preview(tmp_path):
    path = "/osxfuse/filesystems/tree/master/filesystems-objc/AccessibilityFS"
    source = (
        '<html><head><script type="module" src="/assets/code-view.js"></script></head>'
        f'<body><react-app app-name="code-view" initial-path="{path}"></react-app></body></html>'
    )
    kwargs = dict(
        snapshot_root=tmp_path,
        rel_path="dom/output.html",
        content_type="text/html",
        page_url="https://github.com" + path,
    )
    preview = "https://snap-6d3d17009483.archivebox.localhost/dom/output.html"
    body, count = rewrite_replay_document(source, replay_url=preview, **kwargs)
    assert count == 1
    assert body.index(f'data-path="{path}"') < body.index('src="/assets/code-view.js"')
    assert "base.href = location.href" in body
    assert "location.origin + document.currentScript.dataset.path" in body
    assert rewrite_replay_document(source, **kwargs) == (source, 0)
    other = source.replace(path, "/other")
    assert rewrite_replay_document(other, replay_url=preview, **kwargs) == (other, 0)
