"""Source parsers use real capture metadata without refetching binary bodies."""

import json
import shutil
import os
import subprocess
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from abx_plugins.plugins.staticfile.utils import read_snapshot_source_text
from abx_plugins.plugins.parse_rss_urls.parse_rss_test_helpers import parse_rss_urls_env


@pytest.mark.parametrize("filename", ["source.png", "source.json"])
def test_parser_uses_portable_staticfile_result(
    tmp_path,
    real_staticfile_output,
    filename,
    capsys,
):
    origin = tmp_path / "origin"
    origin.mkdir()
    text = '{"url":"https://archivebox.io/tests/"}\n'
    if filename.endswith(".png"):
        shutil.copyfile(
            Path(__file__).parents[1] / "docs/assets/icon.png",
            origin / filename,
        )
    else:
        (origin / filename).write_text(text)
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        partial(SimpleHTTPRequestHandler, directory=str(origin)),
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/{filename}"
    try:
        snapshot = real_staticfile_output(
            tmp_path / "capture",
            url,
            "portable-source",
            start_responses=False,
        )
        if filename.endswith(".png"):
            capsys.readouterr()
            for plugin in (
                "parse_html_urls",
                "parse_jsonl_urls",
                "parse_rss_urls",
                "parse_netscape_urls",
            ):
                hook = next(
                    (Path(__file__).parents[1] / "abx_plugins/plugins" / plugin).glob(
                        "on_Snapshot__*",
                    ),
                )
                env = {**os.environ, "SNAP_DIR": str(snapshot)}
                if plugin == "parse_rss_urls":
                    env = parse_rss_urls_env(env)
                output = subprocess.run(
                    [str(hook), f"--url={url}"],
                    cwd=snapshot,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                assert output.returncode == 0, output.stderr
                records = [
                    json.loads(line)
                    for line in output.stdout.splitlines()
                    if line.startswith("{")
                ]
                assert not [row for row in records if row.get("type") == "Snapshot"]
                assert (
                    next(row for row in records if row.get("type") == "ArchiveResult")[
                        "status"
                    ]
                    == "noresults"
                )
            assert '"GET /source.png ' not in capsys.readouterr().err
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    result = json.loads((snapshot / "staticfile/result.json").read_text())
    saved = snapshot / result["output_str"]
    assert saved.read_bytes() == (origin / filename).read_bytes()
    # Current executors keep attempt logs locally; result.json is the portable API.
    (snapshot / "staticfile/stdout.log").unlink()
    assert read_snapshot_source_text(
        url,
        snap_dir=snapshot,
        timeout=2,
        user_agent="ArchiveBox test",
    ) == ("" if filename.endswith(".png") else text)
    assert saved.read_bytes() == (origin / filename).read_bytes()


def test_pdf_navigation_preserves_favicon_without_refetching_document(
    tmp_path,
    httpserver_ipv4,
    ensure_chrome_test_prereqs,
):
    import sys

    from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output
    from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session
    from abx_plugins.plugins.favicon.tests.test_favicon import TEST_ICON_BYTES
    from tests.test_archivewebpage_concurrent_collections import MINIMAL_PDF

    # A bookmark can redirect to a binary without any file extension in the URL.
    httpserver_ipv4.expect_request("/article").respond_with_data(
        "",
        status=302,
        headers={"Location": "/paper"},
    )
    httpserver_ipv4.expect_request("/paper").respond_with_data(
        MINIMAL_PDF,
        content_type="application/pdf",
    )
    httpserver_ipv4.expect_request("/favicon.ico").respond_with_data(
        TEST_ICON_BYTES,
        content_type="image/png",
    )
    url = httpserver_ipv4.url_for("/article")
    with chrome_session(tmp_path, test_url=url) as (_, _, chrome, env):
        state = json.loads((chrome / "navigation.json").read_text())
        assert state["content_type"] == "application/pdf"
        assert state["finalUrl"] == httpserver_ipv4.url_for("/paper")
    start = len(httpserver_ipv4.log)
    for plugin in ("podcast_archiver", "favicon"):
        hook = get_hook_script(
            Path(__file__).parents[1] / "abx_plugins/plugins" / plugin,
            "on_Snapshot__*",
        )
        assert hook is not None
        result = subprocess.run(
            [sys.executable, str(hook), f"--url={url}"],
            env=env,
            cwd=chrome.parent,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == (
            "noresults" if plugin == "podcast_archiver" else "succeeded"
        )
    assert (chrome.parent / "favicon/favicon.ico").read_bytes() == TEST_ICON_BYTES
    assert not [
        request.path
        for request, _ in httpserver_ipv4.log[start:]
        if request.path in ("/article", "/paper")
    ]


@pytest.mark.parametrize("status", [403, 504])
def test_http_error_does_not_repeat_document_or_block_origin_icon(
    status,
    tmp_path,
    httpserver_ipv4,
    ensure_chrome_test_prereqs,
):
    import sys

    from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output
    from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
        CHROME_NAVIGATE_HOOK,
        chrome_session,
    )
    from abx_plugins.plugins.favicon.tests.test_favicon import TEST_ICON_BYTES

    httpserver_ipv4.expect_request("/article").respond_with_data(
        "Document unavailable",
        status=status,
    )
    url = httpserver_ipv4.url_for("/article")
    with chrome_session(tmp_path, test_url=url, navigate=False) as (_, _, chrome, env):
        navigation = subprocess.run(
            [str(CHROME_NAVIGATE_HOOK), f"--url={url}"],
            cwd=chrome,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert navigation.returncode != 0, navigation.stdout
        state = json.loads((chrome / "navigation.json").read_text())
        assert state["status"] == status and state["url"] == url
    # The origin may still serve static files even when its application
    # returned an error. Only the exact failed document is redundant.
    httpserver_ipv4.expect_request("/favicon.ico").respond_with_data(
        TEST_ICON_BYTES,
        content_type="image/png",
    )
    start = len(httpserver_ipv4.log)
    for plugin in ("podcast_archiver", "favicon"):
        hook = get_hook_script(
            Path(__file__).parents[1] / "abx_plugins/plugins" / plugin,
            "on_Snapshot__*",
        )
        assert hook is not None
        result = subprocess.run(
            [sys.executable, str(hook), f"--url={url}"],
            env=env,
            cwd=chrome.parent,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == (1 if plugin == "podcast_archiver" else 0)
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == (
            "failed" if plugin == "podcast_archiver" else "succeeded"
        )
    assert (chrome.parent / "favicon/favicon.ico").read_bytes() == TEST_ICON_BYTES
    assert [req.path for req, _ in httpserver_ipv4.log[start:]] == ["/favicon.ico"]
