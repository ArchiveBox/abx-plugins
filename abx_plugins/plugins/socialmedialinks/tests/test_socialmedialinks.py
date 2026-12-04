#!/usr/bin/env python3
"""Unit tests for the socialmedialinks extractor."""

import json
import os
import subprocess
from pathlib import Path

from pytest_httpserver import HTTPServer

PLUGIN_DIR = Path(__file__).parent.parent
SCRIPT_PATH = next(PLUGIN_DIR.glob("on_Snapshot__*_socialmedialinks.*"), None)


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
        saved = tmp_path / "socialmedialinks/urls.jsonl"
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
        saved = tmp_path / "socialmedialinks/urls.jsonl"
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
            {"SOCIALMEDIALINKS_ENABLED": "false"},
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
        # Unroutable port on localhost: connection refused, hook must exit 0.
        result = run_hook(tmp_path, "http://127.0.0.1:1/unreachable")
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
