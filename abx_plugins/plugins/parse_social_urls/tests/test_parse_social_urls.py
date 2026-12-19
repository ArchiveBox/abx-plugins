#!/usr/bin/env python3
"""Unit tests for the parse_social_urls extractor."""

import json
import os
import subprocess
from pathlib import Path

from pytest_httpserver import HTTPServer

PLUGIN_DIR = Path(__file__).parent.parent
SCRIPT_PATH = next(PLUGIN_DIR.glob("on_Snapshot__*_parse_social_urls.*"), None)


def run_hook(tmp_path, url, extra_env=None):
    env = {**os.environ, "SNAP_DIR": str(tmp_path)}
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [str(SCRIPT_PATH), "--url", url],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )


def parse_records(result):
    return [
        json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")
    ]


class TestSocialMediaLinks:
    def test_saved_html_extracts_only_social_links(self, tmp_path):
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text(
            '<a href="https://twitter.com/user/status/123">post</a>'
            '<a href="https://notfacebook.com/post">notfacebook</a>'
            '<a href="https://x.com.evil.test/post">evil</a>'
            '<a href="https://example.com/not-social">plain</a>'
            '<a href="https://linktr.ee/someuser">linktree</a>'
            '<a href="https://old.reddit.com/r/test/comments/abc/">reddit</a>',
        )
        result = run_hook(tmp_path, "https://example.com/page")
        assert result.returncode == 0, result.stdout + result.stderr
        records = parse_records(result)
        urls = {row["url"] for row in records if row["type"] == "Snapshot"}
        assert urls == {
            "https://twitter.com/user/status/123",
            "https://linktr.ee/someuser",
            "https://old.reddit.com/r/test/comments/abc/",
        }
        assert (
            next(row for row in records if row["type"] == "ArchiveResult")["status"]
            == "succeeded"
        )
        saved = tmp_path / "parse_social_urls/urls.jsonl"
        assert {
            json.loads(line)["url"] for line in saved.read_text().splitlines()
        } == urls

    def test_relative_and_protocol_relative_links_resolve(self, tmp_path):
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text(
            '<a href="//x.com/user/status/1">protocol-relative</a>'
            '<a href="/@user">relative</a>'
            '<a href="https://example.com/page">self-link</a>',
        )
        result = run_hook(tmp_path, "https://example.com/page")
        assert result.returncode == 0, result.stdout + result.stderr
        urls = {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }
        assert "https://x.com/user/status/1" in urls
        assert "https://example.com/@user" not in urls

    def test_relative_link_uses_redirect_after_invalid_metadata(self, tmp_path):
        for name, value in (
            ("headers/headers.json", []),
            ("chrome/navigation.json", None),
        ):
            path = tmp_path / name
            path.parent.mkdir()
            path.write_text(json.dumps(value))
        redirects = tmp_path / "redirects/redirects.jsonl"
        redirects.parent.mkdir()
        redirects.write_text('null\n{"to_url":"https://x.com/home"}\n')
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text('<a href="/ArchiveBox">ArchiveBox</a>')
        result = run_hook(tmp_path, "https://archivebox.io/")
        assert result.returncode == 0, result.stderr
        assert "https://x.com/ArchiveBox" in {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }

    def test_malformed_links_do_not_discard_valid_ones(self, tmp_path):
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text(
            '<a href="https://…">bad</a>'
            '<a href="https://instagram.com/p/abc/">good</a>'
            '<a href="https://[broken">bad2</a>',
        )
        result = run_hook(tmp_path, "https://example.com/")
        assert result.returncode == 0, result.stdout + result.stderr
        urls = {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }
        assert urls == {"https://instagram.com/p/abc/"}

    def test_no_results_clears_stale_output(self, tmp_path):
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text('<a href="https://example.com/plain">plain</a>')
        saved = tmp_path / "parse_social_urls/urls.jsonl"
        saved.parent.mkdir()
        saved.write_text('{"type":"Snapshot","url":"https://twitter.com/stale"}\n')
        result = run_hook(tmp_path, "https://example.com/")
        assert result.returncode == 0, result.stdout + result.stderr
        records = parse_records(result)
        assert (
            next(row for row in records if row["type"] == "ArchiveResult")["status"]
            == "noresults"
        )
        assert not saved.exists()

    def test_disabled_emits_skipped_and_exits_zero(self, tmp_path):
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text('<a href="https://twitter.com/user">x</a>')
        result = run_hook(
            tmp_path,
            "https://example.com/",
            {"PARSE_SOCIAL_URLS_ENABLED": "false"},
        )
        assert result.returncode == 0, result.stdout + result.stderr
        records = parse_records(result)
        assert (
            next(row for row in records if row["type"] == "ArchiveResult")["status"]
            == "skipped"
        )

    def test_live_url_input_via_httpserver(self, tmp_path):
        with HTTPServer(threaded=True) as server:
            server.expect_request("/page").respond_with_data(
                '<a href="https://mastodon.social/@user/123">masto</a>'
                '<a href="https://example.com/plain">plain</a>',
                content_type="text/html",
            )
            result = run_hook(tmp_path, f"{server.url_for('/page')}")
        assert result.returncode == 0, result.stdout + result.stderr
        urls = {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }
        assert "https://mastodon.social/@user/123" in urls
        assert "https://example.com/plain" not in urls

    def test_failed_live_url_emits_noresults(self, tmp_path):
        # Bind an ephemeral port then close it: the hook must get a refused
        # connection, not a port that happens to be in use.
        import socket

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        result = run_hook(tmp_path, f"http://127.0.0.1:{port}/unreachable")
        assert result.returncode == 0, result.stdout + result.stderr
        records = parse_records(result)
        status = next(row for row in records if row["type"] == "ArchiveResult")
        assert status["status"] == "noresults"

    def test_file_url_input(self, tmp_path):
        source = tmp_path / "urls.txt"
        source.write_text(
            "https://bsky.app/profile/user/post/abc\n"
            "https://example.com/plain\n"
            "not-a-url\n",
        )
        result = run_hook(tmp_path, source.as_uri())
        assert result.returncode == 0, result.stdout + result.stderr
        urls = {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }
        assert urls == {"https://bsky.app/profile/user/post/abc"}

    def test_deduplicates_repeated_links(self, tmp_path):
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text(
            '<a href="https://x.com/user/status/1">a</a>'
            '<a href="https://x.com/user/status/1">b</a>'
            '<a href="https://x.com/user/status/1#frag">c</a>',
        )
        result = run_hook(tmp_path, "https://example.com/")
        assert result.returncode == 0, result.stdout + result.stderr
        urls = [
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        ]
        assert urls == ["https://x.com/user/status/1"]

    def test_url_straddling_read_boundary_is_not_truncated(self, tmp_path):
        # 262144-byte read boundary: the URL starts 20 bytes before the cut.
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text(
            " " * (262144 - 20)
            + "https://x.com/ArchiveBoxApp/status/123?ref=long_boundary_value"
            + "\n",
        )
        result = run_hook(tmp_path, "https://example.com/")
        assert result.returncode == 0, result.stdout + result.stderr
        urls = {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }
        assert urls == {
            "https://x.com/ArchiveBoxApp/status/123?ref=long_boundary_value",
        }

    def test_url_straddling_boundary_inside_script_tag_is_not_truncated(self, tmp_path):
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text(
            "<script>"
            + " " * (262144 - 20)
            + "https://x.com/ArchiveBoxApp/status/123?ref=long_boundary_value"
            + "</script>\n",
        )
        result = run_hook(tmp_path, "https://example.com/")
        assert result.returncode == 0, result.stdout + result.stderr
        urls = {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }
        assert urls == {
            "https://x.com/ArchiveBoxApp/status/123?ref=long_boundary_value",
        }

    def test_new_aliases_and_shortlinks_match(self, tmp_path):
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text(
            '<a href="https://lnkd.in/abc123">lnkd</a>'
            '<a href="https://pin.it/abc123">pin</a>'
            '<a href="https://redd.it/abc123">redd</a>'
            '<a href="https://threads.com/@user/post/abc">threads</a>'
            '<a href="https://wa.me/1234567890">wa</a>'
            '<a href="https://humaaans.com/some-illustration">humaaans</a>',
        )
        result = run_hook(tmp_path, "https://example.com/")
        assert result.returncode == 0, result.stdout + result.stderr
        urls = {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }
        assert urls == {
            "https://lnkd.in/abc123",
            "https://pin.it/abc123",
            "https://redd.it/abc123",
            "https://threads.com/@user/post/abc",
            "https://wa.me/1234567890",
        }

    def test_relative_link_resolving_to_social_host_is_extracted(self, tmp_path):
        # Root comes from headers.json; the relative href resolves to a social host.
        headers_dir = tmp_path / "headers"
        headers_dir.mkdir()
        (headers_dir / "headers.json").write_text(
            json.dumps({"final_url": "https://x.com/user/status/1"}),
        )
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text(
            '<a href="/user/status/2">relative-to-social</a>',
        )
        result = run_hook(tmp_path, "https://example.com/page")
        assert result.returncode == 0, result.stdout + result.stderr
        urls = {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }
        assert "https://x.com/user/status/2" in urls

    def test_html_base_href_resolves_relative_links(self, tmp_path):
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text(
            '<head><base href="https://x.com/"></head>'
            '<body><a href="/user/status/3">relative</a>'
            '<a href="https://example.com/plain">plain</a></body>',
        )
        result = run_hook(tmp_path, "https://example.com/page")
        assert result.returncode == 0, result.stdout + result.stderr
        urls = {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }
        assert "https://x.com/user/status/3" in urls
        assert "https://example.com/plain" not in urls

    def test_self_link_excluded_after_slash_normalization(self, tmp_path):
        # Root URL has no path; the candidate adds a trailing slash.
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text('<a href="https://example.com/">root-with-trailing-slash</a>')
        result = run_hook(tmp_path, "https://example.com")
        assert result.returncode == 0, result.stdout + result.stderr
        urls = {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }
        assert urls == set()

    def test_self_link_excluded_after_fragment_normalization(self, tmp_path):
        # Root URL carries a fragment; the candidate drops it.
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text(
            '<a href="https://example.com/page">root-without-fragment</a>',
        )
        result = run_hook(tmp_path, "https://example.com/page#frag")
        assert result.returncode == 0, result.stdout + result.stderr
        urls = {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }
        assert urls == set()

    def test_globbed_source_symlink_outside_snap_dir_is_ignored(self, tmp_path):
        outside = tmp_path.parent / f"{tmp_path.name}-outside"
        outside.mkdir(exist_ok=True)
        target = outside / "singlefile.html"
        target.write_text('<a href="https://twitter.com/user">outside</a>')
        link = tmp_path / "singlefile"
        link.symlink_to(outside)
        result = run_hook(tmp_path, "https://example.com/")
        assert result.returncode == 0, result.stdout + result.stderr
        urls = {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }
        assert urls == set()

    def test_non_object_headers_json_does_not_crash(self, tmp_path):
        headers_dir = tmp_path / "headers"
        headers_dir.mkdir()
        (headers_dir / "headers.json").write_text('["not-an-object"]')
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text('<a href="https://twitter.com/user">ok</a>')
        result = run_hook(tmp_path, "https://example.com/")
        assert result.returncode == 0, result.stdout + result.stderr
        urls = {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }
        assert urls == {"https://twitter.com/user"}

    def test_non_object_navigation_json_does_not_crash(self, tmp_path):
        chrome_dir = tmp_path / "chrome"
        chrome_dir.mkdir()
        (chrome_dir / "navigation.json").write_text('{"url": 42}')
        source = tmp_path / "singlefile/singlefile.html"
        source.parent.mkdir()
        source.write_text('<a href="https://twitter.com/user">ok</a>')
        result = run_hook(tmp_path, "https://example.com/")
        assert result.returncode == 0, result.stdout + result.stderr
        urls = {
            row["url"] for row in parse_records(result) if row["type"] == "Snapshot"
        }
        assert urls == {"https://twitter.com/user"}
