from __future__ import annotations

import json
import base64
import os
from html import escape as html_escape
import struct
import sys
import zipfile
from pathlib import Path

import pytest

from abx_plugins.plugins.archivewebpage import cards, staticfiles


def test_replay_uses_supplied_asset_base_without_inferring_host_routes():
    fixture = Path(__file__).parent / "fixtures/replay/iframetest.wacz"
    response = cards.render_full_response(
        "capture.wacz",
        "/saved/capture.wacz",
        source_path=fixture,
        static_base="/assets/_static/",
    )
    assert response is not None
    body, mime, _headers = response
    assert mime == "text/html; charset=utf-8"
    assert '<script src="/assets/_static/ui.js"></script>' in body
    assert 'data-replaybase="/assets/_static/"' in body
    assert "scope: '/assets/_static/'" in body


def test_replay_pins_the_served_generation_without_mutating_cached_zip_metadata():
    fixture = Path(__file__).parent / "fixtures/replay/iframetest.wacz"
    for etag in ('"generation-1"', '"generation-2"', ""):
        response = cards.render_full_response(
            "capture.wacz",
            "/saved/capture.wacz",
            source_path=fixture,
            static_base="/assets/_static/",
            etag=etag,
        )
        assert response is not None
        body, _, headers = response
        index, _ = json.JSONDecoder().raw_decode(body.split("const index = ", 1)[1])
        assert index["size"] == fixture.stat().st_size
        assert index.get("etag", "") == etag
        assert "ETag" not in headers


@pytest.mark.parametrize(
    "supported, missing_record, shared_host",
    [
        (True, False, False),
        (False, False, False),
        (True, True, False),
        (True, False, True),
    ],
)
def test_replay_reports_real_document_or_unsupported_platform(
    tmp_path,
    httpserver,
    require_chrome_runtime,
    supported,
    missing_record,
    shared_host,
):
    """Use an actual insecure origin to exercise absent SW, without API overrides."""
    from time import monotonic

    from playwright.sync_api import sync_playwright
    from werkzeug.wrappers import Response
    from abx_plugins.plugins.base.testing import install_required_binary_from_config
    from abx_plugins.plugins.base.utils import load_config

    plugin_dir = Path(cards.__file__).parent
    install_required_binary_from_config(
        plugin_dir,
        "archivewebpage",
        env=dict(os.environ),
    )
    config = load_config(plugin_dir / "config.json", hydrate_binaries=False)
    fixture = Path(__file__).parent / "fixtures/replay/iframetest.wacz"
    if shared_host:
        # Real output of ArchiveBox's all-plugin browser test. The caption
        # only changes on a click handled by a recorded external script.
        fixture = fixture.with_name("caption.wacz")
        config = config.model_copy(update={"SHOULD_NEUTER_RISKY_REPLAY": True})
    source = "/archivewebpage/capture.wacz"
    for asset in ("ui.js", "sw-index.js", "sw.js", "replay.html"):
        response = staticfiles.serve_static_asset(f"_static/{asset}", config)
        assert response is not None
        body, content_type, headers = response
        httpserver.expect_request(f"/_static/{asset}").respond_with_data(
            body,
            content_type=content_type,
            headers=headers,
        )
    archive = fixture.read_bytes()
    viewer_html = cards.render_wacz_html(
        "capture.wacz",
        source,
        None if missing_record else fixture,
        fallback_url="https://example.invalid/not-in-archive" if missing_record else "",
    )

    def serve_capture(request):
        # Match the real preview/raw URL contract: the worker only accepts an
        # inline index from preview=1 at the same path as the actual archive.
        if request.args.get("preview") == "1":
            return Response(viewer_html, content_type="text/html")
        if byte_range := request.headers.get("Range"):
            start, end = byte_range.removeprefix("bytes=").split("-")
            first = int(start) if start else max(0, len(archive) - int(end))
            last = (
                min(int(end), len(archive) - 1) if start and end else len(archive) - 1
            )
            return Response(
                archive[first : last + 1],
                status=206,
                headers={
                    "Content-Range": f"bytes {first}-{last}/{len(archive)}",
                    "Accept-Ranges": "bytes",
                },
                content_type="application/wacz",
            )
        return Response(
            archive,
            content_type="application/wacz",
            headers={"Accept-Ranges": "bytes"},
        )

    httpserver.expect_request(source).respond_with_handler(serve_capture)
    httpserver.expect_request("/").respond_with_data(
        f'<!doctype html><iframe id="replay" name="preview" src="{source}?preview=1" style="width:100%;height:90vh"></iframe>'
        '<script>window.messages=[];addEventListener("message",event=>{'
        'if(event.source===document.getElementById("replay").contentWindow) {messages.push(event.data); if(event.data.type==="archivebox-preview-height") document.getElementById("replay").style.height=event.data.height+"px";}});</script>',
        content_type="text/html",
    )
    url = httpserver.url_for("/")
    if not supported:
        url = url.replace("localhost", "replay.invalid")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ["CHROME_BINARY"],
            args=[
                "--no-sandbox",
                "--host-resolver-rules=MAP replay.invalid 127.0.0.1",
                "--no-proxy-server",
            ],
        )
        page = browser.new_page()
        page.goto(url, wait_until="domcontentloaded")
        if supported and not missing_record:
            page.wait_for_function(
                "messages.some(message => message.type === 'archivebox-replay-painted')",
            )
            replay = next(frame for frame in page.frames if "/_static/w/" in frame.url)
            if shared_host:
                from playwright.sync_api import expect

                expect(replay.locator("#caption")).to_have_text("Change caption")
                viewer = next(
                    frame for frame in page.frames if "preview=1" in frame.url
                )
                active = viewer.locator('iframe[title="Archived page"]')
                expect(active).to_have_attribute("sandbox", "allow-scripts")
                recorded = active.element_handle().content_frame()
                assert recorded is not None
                assert recorded.evaluate("self.origin") == "null"
                recorded.get_by_role("button", name="Change caption").click()
                expect(recorded.locator("#caption")).to_have_text("Caption changed")
                expect(replay.locator("#caption")).to_have_text("Change caption")
                expect(recorded.locator("img")).to_have_js_property("naturalWidth", 20)
            else:
                assert "Outside iframe" in replay.locator("body").inner_text()
            for width, height in ((390, 240), (768, 1024), (1440, 900), (320, 568)):
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_function(
                    "messages.some(message => message.type === 'archivebox-preview-height')",
                )
                # Poll from Playwright. wait_for_function uses eval on later
                # animation frames, which the recorded document's CSP blocks.
                # Wait for the new width to propagate before testing overflow.
                target = page.locator("#replay").evaluate("el => el.clientWidth")
                deadline = monotonic() + 30
                for frame in page.frames:
                    if frame == page.main_frame or frame.parent_frame == replay:
                        continue
                    while True:
                        layout = frame.evaluate(
                            "[innerWidth, innerHeight, document.documentElement.scrollHeight]",
                        )
                        if layout[0] == target and layout[2] <= layout[1] + 1:
                            break
                        assert monotonic() < deadline, (frame.url, target, layout)
                        page.wait_for_timeout(50)
            assert not page.evaluate(
                "messages.some(message => message.type === 'archivebox-replay-error')",
            )
        else:
            page.wait_for_function(
                "messages.some(message => message.type === 'archivebox-replay-error')",
            )
            viewer = next(frame for frame in page.frames if "preview=1" in frame.url)
            if missing_record:
                assert viewer.evaluate("'serviceWorker' in navigator") is True
                assert viewer.evaluate("window.archiveboxReplayError") == (
                    "Requested page was not found in the saved WACZ"
                )
            else:
                assert viewer.evaluate("'serviceWorker' in navigator") is False
                assert viewer.get_by_role("link", name="Open in browser").is_visible()
            assert not page.evaluate(
                "messages.some(message => message.type === 'archivebox-replay-painted')",
            )
        page.screenshot(path=str(tmp_path / "replay.png"))
        browser.close()


def test_replay_storage_fix_preserves_installed_bundle_and_rejects_changes(tmp_path):
    from abx_plugins.plugins.base.testing import install_required_binary_from_config
    from abx_plugins.plugins.base.utils import load_config

    plugin_dir = Path(cards.__file__).parent
    env = {**os.environ, "ABXPKG_LIB_DIR": str(tmp_path / "lib")}
    install_required_binary_from_config(plugin_dir, "archivewebpage", env=env)
    config = load_config(
        plugin_dir / "config.json",
        environ=env,
        hydrate_binaries=False,
    )
    extension_dir = staticfiles.find_extension_dir(config)
    assert extension_dir is not None
    source = extension_dir / "sw.js"
    original = source.read_bytes()
    result = staticfiles.serve_static_asset("_static/sw.js", config)
    assert result is not None
    transformed, content_type, headers = result
    assert transformed != original
    # A browser upgrade and the final HTTP document may share the same
    # second. The WACZ redirect must retain the exact record timestamp.
    assert b"r=(0,M.QH)(l.date.toISOString()),c=t,s=l" in transformed
    # A media fragment sets a playback offset, never a WACZ record key.
    assert (
        b'this.hash=this.url.slice(g),this.url=this.url.substring(0,g),this.loadUrl=this.loadUrl.split("#",1)[0]'
        in transformed
    )
    assert b"r=(0,M.ap)(l.date.toISOString()),c=t,s=l" not in transformed
    assert b"var proto = Object.getPrototypeOf(target);" in transformed
    assert b"var proto = target.__proto__;" not in transformed
    assert b"if (target.__proto__.hasOwnProperty(prop))" not in transformed
    assert source.read_bytes() == original
    assert content_type == "application/javascript; charset=utf-8"
    assert headers["Service-Worker-Allowed"] == "/"
    assert headers["Cache-Control"] == "public, no-cache"
    indexed_result = staticfiles.serve_static_asset("_static/sw-index.js", config)
    assert indexed_result is not None
    assert indexed_result[0] == transformed
    with pytest.raises(
        RuntimeError,
        match="requires a pinned 0.17.4 or 0.17.5 worker bundle",
    ):
        staticfiles._wacz_worker_body(original + b"\n")


def test_wacz_index_stops_file_reads_after_metadata_budget(tmp_path):
    """Profile real ZIP reads: a full inline budget must stop the header scan."""
    path = tmp_path / "capture.wacz"
    name = "pages/pages.jsonl"
    budget = 512 * 1024
    page = b'{"url":"https://example.com/"}\n'
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(name, page.ljust(budget - 30 - len(name), b"\n"))
        for number in range(10):
            archive.writestr(f"indexes/index-{number}.cdxj", b"index\n")

    reads = []

    def profile(frame, event, function):
        if (
            event == "c_call"
            and frame.f_code is cards._wacz_index.__code__
            and getattr(function, "__name__", "") == "read"
        ):
            reads.append(function.__self__.tell())

    previous = sys.getprofile()
    try:
        sys.setprofile(profile)
        index = cards._wacz_index(path)
    finally:
        sys.setprofile(previous)

    assert index["size"] == path.stat().st_size
    assert len(index["ranges"]) == 1
    assert len(base64.b64decode(index["ranges"][0][1])) == budget
    assert reads == [0, 0], reads  # Read its header, then its exact inline bytes.


def test_wacz_index_does_not_read_warc_local_headers():
    """A viewer bootstrap must not seek into every remote response member."""
    path = Path(__file__).parent / "fixtures/replay/iframetest.wacz"
    with zipfile.ZipFile(path) as archive:
        warc_offsets = {
            entry.header_offset
            for entry in archive.infolist()
            if entry.filename.startswith("archive/")
        }
    assert warc_offsets
    reads = []

    def profile(frame, event, function):
        if (
            event == "c_call"
            and frame.f_code is cards._wacz_index.__code__
            and getattr(function, "__name__", "") == "read"
        ):
            reads.append(function.__self__.tell())

    previous = sys.getprofile()
    try:
        sys.setprofile(profile)
        index = cards._wacz_index(path)
    finally:
        sys.setprofile(previous)
    assert index["ranges"]
    assert warc_offsets.isdisjoint(reads), reads


def test_wacz_index_bounds_tail_read_when_archive_grows(tmp_path):
    path = tmp_path / "capture.wacz"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("pages/pages.jsonl", b'{"url":"https://example.com/"}\n')
    with zipfile.ZipFile(path) as archive:
        directory_offset = archive.start_dir
    original_size = path.stat().st_size
    positions = []

    def profile(frame, event, function):
        if (
            frame.f_code is not cards._wacz_index.__code__
            or getattr(function, "__name__", "") != "read"
        ):
            return
        if event == "c_call" and function.__self__.tell() == directory_offset:
            positions.append(directory_offset)
            # Append real bytes after the size check but before the tail read.
            # The later stat must reject the change without first reading it all.
            with path.open("ab") as writer:
                writer.write(b"x" * 1024 * 1024)
        elif event == "c_return" and positions:
            positions.append(function.__self__.tell())

    previous = sys.getprofile()
    try:
        sys.setprofile(profile)
        index = cards._wacz_index(path)
    finally:
        sys.setprofile(previous)
    assert path.stat().st_size == original_size + 1024 * 1024
    assert index == {}
    assert positions == [directory_offset, original_size]


def test_replay_prefers_requested_page_over_unrelated_first_page(
    tmp_path: Path,
) -> None:
    wacz_path = tmp_path / "capture.wacz"
    with zipfile.ZipFile(wacz_path, "w") as zf:
        zf.writestr(
            "pages/pages.jsonl",
            "\n".join(
                json.dumps(page)
                for page in [
                    {"format": "json-pages-1.0"},
                    {"url": "https://x.com/explore/tabs/for-you"},
                    {"url": "https://x.com/theSquashSH"},
                ]
            ),
        )
    html = cards.render_wacz_html(
        "archivewebpage.wacz",
        "/archivewebpage/archivewebpage.wacz",
        source_path=wacz_path,
        fallback_url="https://x.com/theSquashSH",
    )
    assert 'data-url="https://x.com/theSquashSH"' in html


def test_replay_prefers_latest_capture_of_requested_page_including_post(
    tmp_path: Path,
) -> None:
    # A bot-check interstitial (here Cloudflare's) is recorded first as a GET of
    # the URL; the cleared page is a later form POST back to it, which the
    # recorder lists with a __wb_method=POST suffix. Replay the final document:
    # the recorded 307 of that GET to itself would loop forever.
    url = "https://www.science.org/content/article/brain?id=1"
    cleared = f"{url}&__wb_method=POST&7f74c57f=YVIudVq5-1791806206-1.2.1.1"
    wacz_path = tmp_path / "capture.wacz"
    with zipfile.ZipFile(wacz_path, "w") as zf:
        zf.writestr(
            "pages/pages.jsonl",
            "\n".join(
                json.dumps(page, ensure_ascii=False)
                for page in [
                    {"format": "json-pages-1.0"},
                    {
                        "url": url,
                        "ts": "2026-10-12T11:56:46.548Z",
                        "title": "Just a moment...",
                    },
                    {
                        "url": "https://www.science.org/other",
                        "ts": "2026-10-12T11:58:00.000Z",
                    },
                    {
                        "url": cleared,
                        "ts": "2026-10-12T11:57:05.819Z",
                        "title": "Brain | Science",
                        "text": "Article paragraph\u2028Next paragraph\u2029More text\u0085End",
                    },
                ]
            ),
        )
    html = cards.render_wacz_html(
        "archivewebpage.wacz",
        "/archivewebpage/archivewebpage.wacz",
        source_path=wacz_path,
        fallback_url=url,
    )
    assert f'data-url="{html_escape(cleared, quote=True)}"' in html


@pytest.mark.parametrize("source_revision", ["", "same-hash-generation"])
def test_replay_prefers_recorded_final_navigation_over_initial_document(
    tmp_path,
    source_revision,
):
    original = "https://example.com/article"
    final = original + "?referrer=https%3A%2F%2Fexample.com%2Farticle"
    capture = tmp_path / "archivewebpage" / "archivewebpage.wacz"
    capture.parent.mkdir()
    with zipfile.ZipFile(capture, "w") as archive:
        archive.writestr(
            "pages/pages.jsonl",
            "\n".join(
                json.dumps(page)
                for page in [
                    {"format": "json-pages-1.0"},
                    {
                        "url": "https://example.com/unrelated",
                        "ts": "2026-10-23T17:22:00Z",
                    },
                    {
                        "url": original,
                        "ts": "2026-10-23T17:21:15Z",
                        "title": "Verification",
                    },
                    {
                        "url": final,
                        "ts": "2026-10-23T17:21:24Z",
                        "title": "Original article",
                    },
                ]
            ),
        )
    navigation = tmp_path / "chrome" / "navigation.json"
    navigation.parent.mkdir()
    navigation.write_text(
        json.dumps({"url": original, "finalUrl": final, "status": 200}),
    )
    html = cards.render_wacz_html(
        "archivewebpage.wacz",
        "/archivewebpage/archivewebpage.wacz",
        source_path=capture,
        fallback_url=original,
        source_revision=source_revision,
    )
    assert f'data-url="{html_escape(final, quote=True)}"' in html

    # Unrelated, absent, or malformed metadata must preserve ordinary selection.
    for metadata in [
        {"url": "https://example.com/other", "finalUrl": final, "status": 200},
        {
            "url": original,
            "finalUrl": "https://example.com/not-recorded",
            "status": 200,
        },
        {"url": original, "finalUrl": None},
        [],
    ]:
        navigation.write_text(json.dumps(metadata))
        html = cards.render_wacz_html(
            "archivewebpage.wacz",
            "/archivewebpage/archivewebpage.wacz",
            source_path=capture,
            fallback_url=original,
            source_revision=source_revision,
        )
        assert f'data-url="{original}"' in html
    navigation.write_text("{")
    html = cards.render_wacz_html(
        "archivewebpage.wacz",
        "/archivewebpage/archivewebpage.wacz",
        source_path=capture,
        fallback_url=original,
        source_revision=source_revision,
    )
    assert f'data-url="{original}"' in html

    navigation.unlink()

    def trace(frame, event, arg):
        if event == "call" and frame.f_code is cards._first_archived_url.__code__:
            # A navigation record arriving after the cache key was sampled must
            # not leave its final URL cached under the missing-file identity.
            navigation.write_text(json.dumps({"url": original, "finalUrl": final}))

    previous = sys.getprofile()
    sys.setprofile(trace)
    try:
        changed = cards.render_wacz_html(
            "archivewebpage.wacz",
            "/archivewebpage/archivewebpage.wacz",
            source_path=capture,
            fallback_url=original,
            source_revision=source_revision,
        )
    finally:
        sys.setprofile(previous)
    assert "noCache" in changed
    navigation.unlink()
    stable = cards.render_wacz_html(
        "archivewebpage.wacz",
        "/archivewebpage/archivewebpage.wacz",
        source_path=capture,
        fallback_url=original,
        source_revision=source_revision,
    )
    assert "noCache" not in stable
    assert f'data-url="{original}"' in stable


def test_replay_bootstrap_gates_ui_on_worker_and_exposes_readiness(
    tmp_path: Path,
) -> None:
    wacz_path = tmp_path / "capture.wacz"
    pages = [
        {"format": "json-pages-1.0", "id": "pages", "title": "All Pages"},
        {"url": "https://example.com/", "title": "Example Domain"},
    ]
    with zipfile.ZipFile(wacz_path, "w") as zf:
        zf.writestr(
            "pages/pages.jsonl",
            "\n".join(json.dumps(page) for page in pages),
        )

    html = cards.render_wacz_html(
        "archivewebpage.wacz",
        "/archivewebpage/archivewebpage.wacz",
        source_path=wacz_path,
        fallback_url="https://fallback.example/",
        source_revision="completed-hashes-revision",
    )

    assert 'data-source="/archivewebpage/archivewebpage.wacz?replay-cache=' in html
    assert 'data-url="https://example.com/"' in html
    assert "navigator.serviceWorker.register(" in html
    assert "await registration.update()" in html
    assert "customElements.whenDefined('replay-web-page')" in html
    assert ".then(mountReplay)" in html
    assert "noWebWorker" in html
    assert "noCache" not in html
    assert "rwp-page-loading" in html
    assert "archivebox-replay-ready" in html
    assert "openBrowser.href = window.location.href" in html
    assert "openBrowser.target = '_blank'" in html
    assert "openBrowser.rel = 'external noopener'" in html
    assert "openBrowser.textContent = 'Open in browser'" in html
    assert "You must view this snapshot in a browser." in html
    assert (
        "For technical reasons, WACZ requires service workers to view, and some platforms limit where service workers are available. "
        "You may need to make sure your ArchiveBox server is hosted with HTTPS and open this output in your default browser instead of within this app."
    ) in html
    assert (
        "#replay-root.replay-unavailable { box-sizing:border-box;min-height:100vh;display:grid;place-items:center"
        in html
    )
    assert '<script src="/_static/ui.js"></script>' in html
    assert "#replay-root, replay-web-page" in html

    onedomain_html = cards.render_wacz_html(
        "archivewebpage.wacz",
        "/snapshot/06a219240eb5778d8000f850baa5d427/archivewebpage/archivewebpage.wacz",
        source_path=wacz_path,
        static_base="/snapshot/06a219240eb5778d8000f850baa5d427/_static/",
    )

    assert (
        '<script src="/snapshot/06a219240eb5778d8000f850baa5d427/_static/ui.js"></script>'
        in onedomain_html
    )
    assert (
        "scope: '/snapshot/06a219240eb5778d8000f850baa5d427/_static/'" in onedomain_html
    )
    assert (
        'data-replaybase="/snapshot/06a219240eb5778d8000f850baa5d427/_static/"'
        in onedomain_html
    )


def test_hashed_replay_metadata_is_cached_by_generation(tmp_path):
    import sys
    import shutil

    source = tmp_path / "capture.wacz"
    shutil.copyfile(Path(__file__).parent / "fixtures/replay/iframetest.wacz", source)
    reads = []

    def trace(frame, event, arg):
        if event == "call" and frame.f_code is cards._wacz_index.__code__:
            reads.append(source)

    previous = sys.getprofile()
    sys.setprofile(trace)
    try:
        first = cards.render_wacz_html(
            "capture.wacz",
            "/capture.wacz",
            source,
            source_revision="hash-generation-1",
        )
        repeat = cards.render_wacz_html(
            "capture.wacz",
            "/capture.wacz",
            source,
            source_revision="hash-generation-1",
        )
        assert first == repeat
        assert len(reads) == 1
        changed = cards.render_wacz_html(
            "capture.wacz",
            "/capture.wacz",
            source,
            source_revision="hash-generation-2",
        )
        assert len(reads) == 2
        assert 'source="/capture.wacz?replay-cache=hash-generation-2-' in changed
        assert "noCache" not in changed
        unsealed = cards.render_wacz_html(
            "capture.wacz",
            "/capture.wacz",
            source,
        )
        assert "noCache" not in unsealed
        assert "replay-cache=" in unsealed
        assert len(reads) == 3
        assert (
            cards.render_wacz_html("capture.wacz", "/capture.wacz", source) == unsealed
        )
        assert len(reads) == 3
    finally:
        sys.setprofile(previous)


@pytest.mark.parametrize("source_revision", ["", "same-hash-generation"])
@pytest.mark.parametrize("change", ["size", "mtime"])
def test_replay_metadata_and_payload_version_follow_file_stat(
    tmp_path,
    source_revision,
    change,
):
    import re
    import shutil

    source = tmp_path / "capture.wacz"
    shutil.copyfile(Path(__file__).parent / "fixtures/replay/iframetest.wacz", source)
    reads = []

    def trace(frame, event, arg):
        if event == "call" and frame.f_code is cards._wacz_index.__code__:
            reads.append(source)

    def render():
        previous = sys.getprofile()
        sys.setprofile(trace)
        try:
            return cards.render_wacz_html(
                "capture.wacz",
                "/capture.wacz",
                source,
                source_revision=source_revision,
            )
        finally:
            sys.setprofile(previous)

    first = render()
    assert render() == first
    assert len(reads) == 1
    match = re.search(r'data-source="([^"]+)"', first)
    assert match is not None
    before = source.stat()
    if change == "size":
        with zipfile.ZipFile(source, "a") as archive:
            archive.comment = b"different-sized-archive"
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert source.stat().st_mtime_ns == before.st_mtime_ns
        assert source.stat().st_size != before.st_size
    else:
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
        assert source.stat().st_size == before.st_size
        assert source.stat().st_mtime_ns != before.st_mtime_ns
    changed = render()
    assert match.group(0) not in changed
    # Invalidate the cached ZIP directory as well as the browser collection.
    assert f'"size":{source.stat().st_size},' in changed
    assert render() == changed
    assert len(reads) == 2


@pytest.mark.parametrize("source_revision", ["", "same-hash-generation"])
def test_replay_does_not_cache_metadata_from_different_file_versions(
    tmp_path,
    source_revision,
):
    source = tmp_path / "capture.wacz"
    replacement = tmp_path / "replacement.wacz"
    for path, url in (
        (source, "https://example.com/first"),
        (replacement, "https://example.com/later"),
    ):
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("pages/pages.jsonl", json.dumps({"url": url}))
    before = source.stat()

    def trace(frame, event, arg):
        if event == "return" and frame.f_code is cards._first_archived_url.__code__:
            # Replace the real file between page selection and ZIP inspection,
            # as an upload can, while preserving its size and modification time.
            replacement.replace(source)
            os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))

    previous = sys.getprofile()
    sys.setprofile(trace)
    try:
        changed = cards.render_wacz_html(
            "capture.wacz",
            "/capture.wacz",
            source,
            source_revision=source_revision,
        )
    finally:
        sys.setprofile(previous)
    after = source.stat()
    assert after.st_size == before.st_size
    assert after.st_mtime_ns == before.st_mtime_ns
    assert (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
    assert "noCache" in changed
    assert "replay-cache=" not in changed
    stable = cards.render_wacz_html(
        "capture.wacz",
        "/capture.wacz",
        source,
        source_revision=source_revision,
    )
    assert 'data-url="https://example.com/later"' in stable
    assert "noCache" not in stable


def test_hashed_incomplete_wacz_never_reuses_hash_only_payload_cache(tmp_path):
    source = tmp_path / "capture.wacz"
    for content in (b"incomplete ZIP", b"incomplete ZIP with more bytes"):
        source.write_bytes(content)
        before = source.stat()
        for modified in (before.st_mtime_ns, before.st_mtime_ns + 1_000_000_000):
            os.utime(source, ns=(before.st_atime_ns, modified))
            html = cards.render_wacz_html(
                "capture.wacz",
                "/capture.wacz",
                source,
                source_revision="unchanged-hashes",
            )
            assert "noCache" in html
            assert "replay-cache=" not in html
    # Raw WARC replay has no ZIP metadata. Its supplied revision remains usable.
    warc = cards.render_wacz_html(
        "capture.warc.gz",
        "/capture.warc.gz",
        source_revision="warc-revision",
    )
    assert "noCache" not in warc
    assert "replay-cache=warc-revision" in warc


def test_replay_without_hashes_reuses_payloads_until_file_changes(tmp_path):
    import re
    import shutil

    source = tmp_path / "capture.wacz"
    shutil.copyfile(Path(__file__).parent / "fixtures/replay/iframetest.wacz", source)

    def render():
        return cards.render_wacz_html("capture.wacz", "/capture.wacz", source)

    # A ZIP comment can change without changing member payloads or total size.
    with zipfile.ZipFile(source, "a") as archive:
        archive.comment = b"initial"
    first = render()
    assert "noCache" not in first
    assert render() == first
    # File replacement tools can preserve the archive's mtime and size.
    # Switching to a different file must still select a new collection.
    replacement = tmp_path / "replacement.wacz"
    shutil.copyfile(source, replacement)
    with zipfile.ZipFile(replacement, "a") as archive:
        archive.comment = b"changed"
    match = re.search(r'data-source="/capture.wacz\?replay-cache=([^"&]+)', first)
    assert match is not None
    version = match.group(1)
    before = source.stat()
    replacement.replace(source)
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = source.stat()
    assert after.st_size == before.st_size
    assert after.st_mtime_ns == before.st_mtime_ns
    assert (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
    assert f"replay-cache={version}" not in render()
    source.write_bytes(b"incomplete WACZ")
    assert "noCache" in render()
    assert "replay-cache=" not in render()


def test_wacz_index_contains_exact_metadata_but_no_warc_response_bytes():
    path = Path(__file__).parent / "fixtures/replay/iframetest.wacz"
    raw = path.read_bytes()
    index = cards._wacz_index(path)
    assert index["size"] == len(raw)
    ranges = [
        (offset, base64.b64decode(encoded)) for offset, encoded in index["ranges"]
    ]
    assert 0 < sum(len(data) for _, data in ranges) <= 512 * 1024
    with zipfile.ZipFile(path) as archive:
        for offset, data in ranges:
            assert data == raw[offset : offset + len(data)]
            for entry in archive.infolist():
                if not entry.filename.startswith("archive/"):
                    continue
                name_size, extra_size = struct.unpack_from(
                    "<HH",
                    raw,
                    entry.header_offset + 26,
                )
                start = entry.header_offset + 30 + name_size + extra_size
                end = start + entry.compress_size
                assert offset + len(data) <= start or offset >= end
        for name in ("pages/pages.jsonl", "datapackage.json"):
            entry = archive.getinfo(name)
            assert any(
                offset == entry.header_offset and len(data) > entry.compress_size
                for offset, data in ranges
            )


@pytest.mark.parametrize("scheme", ["auto", "light", "dark"])
@pytest.mark.parametrize("preference", ["light", "dark"])
def test_replay_canvas_preserves_recorded_color_scheme(
    tmp_path,
    httpserver,
    require_chrome_runtime,
    scheme,
    preference,
):
    """Check composited pixels: transparent dark documents can have white text on white."""
    from playwright.sync_api import sync_playwright
    from werkzeug.wrappers import Response
    from abx_plugins.plugins.base.testing import install_required_binary_from_config
    from abx_plugins.plugins.base.utils import load_config

    plugin_dir = Path(cards.__file__).parent
    install_required_binary_from_config(
        plugin_dir,
        "archivewebpage",
        env=dict(os.environ),
    )
    config = load_config(plugin_dir / "config.json", hydrate_binaries=False)
    fixture = Path(__file__).parent / f"fixtures/replay/color-scheme-{scheme}.wacz"
    original = fixture.read_bytes()
    source = "/archivewebpage/capture.wacz"
    for asset in ("ui.js", "sw-index.js", "sw.js", "replay.html"):
        response = staticfiles.serve_static_asset(f"_static/{asset}", config)
        assert response is not None
        body, content_type, headers = response
        httpserver.expect_request(f"/_static/{asset}").respond_with_data(
            body,
            content_type=content_type,
            headers=headers,
        )
    viewer = cards.render_wacz_html("capture.wacz", source, fixture)

    def serve_capture(request):
        if request.args.get("preview") == "1":
            return Response(viewer, content_type="text/html")
        if byte_range := request.headers.get("Range"):
            start, end = byte_range.removeprefix("bytes=").split("-")
            first = int(start) if start else max(0, len(original) - int(end))
            last = (
                min(int(end), len(original) - 1) if start and end else len(original) - 1
            )
            return Response(
                original[first : last + 1],
                status=206,
                headers={
                    "Content-Range": f"bytes {first}-{last}/{len(original)}",
                    "Accept-Ranges": "bytes",
                },
                content_type="application/wacz",
            )
        return Response(
            original,
            content_type="application/wacz",
            headers={"Accept-Ranges": "bytes"},
        )

    httpserver.expect_request(source).respond_with_handler(serve_capture)
    httpserver.expect_request("/").respond_with_data(
        f'<!doctype html><iframe id="replay" src="{source}?preview=1" style="width:100%;height:90vh"></iframe>'
        '<script>window.painted=false;addEventListener("message",event=>{'
        'if(event.source===document.getElementById("replay").contentWindow && '
        'event.data.type==="archivebox-replay-painted") painted=true;});</script>',
        content_type="text/html",
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ["CHROME_BINARY"],
            args=["--no-sandbox"],
        )
        page = browser.new_page(
            color_scheme=preference,
            viewport={"width": 800, "height": 600},
        )
        timings = {}
        ui_requests = 0
        for load in ("cold", "warm"):
            response = (
                page.goto(httpserver.url_for("/"), wait_until="domcontentloaded")
                if load == "cold"
                else page.reload(wait_until="domcontentloaded")
            )
            assert response is not None
            timings[load] = (
                response.request.timing["responseStart"]
                - response.request.timing["requestStart"]
            )
            page.wait_for_function("window.painted")
            replay = next(frame for frame in page.frames if "/_static/w/" in frame.url)
            assert replay.locator("p").inner_text() == "Readable archived text"
            screenshot = replay.locator("body").screenshot(
                path=str(tmp_path / f"replay-canvas-{load}.png"),
            )
            # Decode the actual screenshot using the browser's image decoder. DOM
            # colors alone miss transparent iframe compositing onto the host UI.
            pixels = page.evaluate(
                """async encoded => {
                const bytes = Uint8Array.from(atob(encoded), char => char.charCodeAt(0));
                const bitmap = await createImageBitmap(new Blob([bytes], {type: 'image/png'}));
                const canvas = new OffscreenCanvas(bitmap.width, bitmap.height);
                const context = canvas.getContext('2d');
                context.drawImage(bitmap, 0, 0);
                return [[48, 48], [120, 120]].map(([x,y]) => Array.from(context.getImageData(x,y,1,1).data));
            }""",
                base64.b64encode(screenshot).decode(),
            )
            (tmp_path / f"pixels-{load}.json").write_text(json.dumps(pixels))
            ink, canvas = pixels
            dark = scheme == "dark" or (scheme == "auto" and preference == "dark")
            assert all(value > 200 if dark else value < 50 for value in ink[:3]), pixels
            assert all(value < 50 if dark else value > 200 for value in canvas[:3]), (
                pixels
            )
            assert sum(abs(a - b) for a, b in zip(ink[:3], canvas[:3])) > 500, pixels
            assert fixture.read_bytes() == original
            requests = sum(
                request.path == "/_static/ui.js" for request, _ in httpserver.log
            )
            if load == "cold":
                assert requests > 0
                ui_requests = requests
            else:
                # The fix lives in the current preview, so an immutable cached UI
                # bundle must not prevent already-viewed captures from recovering.
                assert requests == ui_requests
        (tmp_path / "ttfb-ms.json").write_text(json.dumps(timings))
        browser.close()


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_replay_streams_large_page_member_with_unchanged_fallback(
    tmp_path,
    compression,
):
    import tracemalloc

    capture = tmp_path / "capture.wacz"
    initial = b'{"url":"https://example.invalid/first"}\n'
    ordinary = (
        b'{"url":"https://example.invalid/another","text":"'
        + b"ordinary excerpt " * 120
        + b'"}\n'
    )
    with (
        zipfile.ZipFile(capture, "w", compression=compression) as archive,
        archive.open("pages/pages.jsonl", "w") as pages,
    ):
        pages.write(initial)
        for _ in range(4096):
            pages.write(ordinary)
    tracemalloc.start()
    try:
        assert (
            cards._first_archived_url(capture, "https://example.invalid/absent")
            == "https://example.invalid/first"
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # The real member holds over 8 MiB but selection only needs a record.
    assert peak < 2 * 1024 * 1024, peak


def test_replay_pages_stream_keeps_latest_tie_and_invalid_utf8_replacement(tmp_path):
    capture = tmp_path / "capture.wacz"
    url = "https://example.invalid/article"
    invalid = b'{"url":"https://example.invalid/article?__wb_method=POST&note=\xff","ts":"2026-11-19T18:00:00Z"}'
    with zipfile.ZipFile(capture, "w") as archive:
        archive.writestr(
            "pages/pages.jsonl",
            b'\n \r\n{malformed}\n{"format":"json-pages-1.0"}\n'
            + json.dumps({"url": url, "ts": "2026-11-19T18:00:00Z"}).encode(),
        )
        archive.writestr("pages/extraPages.jsonl", b"\r\ninvalid\n" + invalid)
    actual = cards.render_wacz_html(
        "capture.wacz",
        "/capture.wacz",
        source_path=capture,
        fallback_url=url,
    )
    assert (
        f'data-url="{html_escape(url + "?__wb_method=POST&note=�", quote=True)}"'
        in actual
    )


def test_replay_does_not_keep_early_match_from_corrupt_page_member(tmp_path):
    capture = tmp_path / "capture.wacz"
    url = "https://example.invalid/article"
    extra = b'{"url":"https://example.invalid/article?__wb_method=POST&record=new","ts":"2026-11-19T18:01:00Z"}\n'
    extra += (
        b'{"url":"https://example.invalid/other","text":"ordinary archived text"}\n'
        * 240
    )
    extra += b'{"url":"https://example.invalid/crc-test-marker"}\n'
    with zipfile.ZipFile(capture, "w") as archive:
        archive.writestr(
            "pages/pages.jsonl",
            json.dumps({"url": url, "ts": "2026-11-19T18:00:00Z"}),
        )
        archive.writestr("pages/extraPages.jsonl", extra)
    contents = capture.read_bytes()
    assert contents.count(b"crc-test-marker") == 1
    capture.write_bytes(contents.replace(b"crc-test-marker", b"crc-test-parsex"))
    with zipfile.ZipFile(capture) as archive:
        assert archive.testzip() == "pages/extraPages.jsonl"
    assert cards._first_archived_url(capture, url) == url


def test_prepared_replay_assets_reuse_a_bounded_installed_representation(
    tmp_path,
    monkeypatch,
):
    import gzip
    from types import SimpleNamespace

    extension = tmp_path / "chromewebstore/extensions/installed__archivewebpage"
    extension.mkdir(parents=True)
    (extension / "ui.js").write_bytes(b"const replayUI = true;")
    (extension / "sw.js").write_bytes(b"const replayWorker = true;")
    original = {
        "_static/ui.js": b"const replayUI = true;",
        "_static/sw-index.js": b"const replayWorker = true; // ArchiveBox adapter",
    }
    prepared = []

    def render(path, config, response_factory):
        prepared.append(path)
        base = {"ETag": '"identity"', "Content-Type": "application/javascript"}
        if path.endswith("sw-index.js"):
            base["Service-Worker-Allowed"] = "/"
        return SimpleNamespace(content=original[path], headers=base)

    monkeypatch.setattr(staticfiles, "serve_static_asset_response", render)
    config = SimpleNamespace(ABXPKG_LIB_DIR=tmp_path)
    args = ({"ABXPKG_LIB_DIR": tmp_path}, None)
    staticfiles.prepare_installed_static_assets(*args, max_asset_bytes=512 * 1024)
    for path, body in original.items():
        result = staticfiles.installed_static_asset(config, path)
        assert result is not None
        file, headers = result
        assert gzip.decompress(file.read_bytes()) == body
        assert file.stat().st_size <= 512 * 1024
        assert headers["ETag"] != '"identity"'
        assert headers["Content-Encoding"] == "gzip"
        assert headers.get("Service-Worker-Allowed") == (
            "/" if path.endswith("sw-index.js") else None
        )
    assert staticfiles.installed_static_asset(config, "_static/other.js") is None
    staticfiles.prepare_installed_static_assets(*args, max_asset_bytes=512 * 1024)
    assert prepared == list(original)

    # A dependency replacement must not continue serving the prepared bytes.
    (extension / "sw.js").write_bytes(b"const replacementReplayWorker = false;")
    assert staticfiles.installed_static_asset(config, "_static/sw-index.js") is None
