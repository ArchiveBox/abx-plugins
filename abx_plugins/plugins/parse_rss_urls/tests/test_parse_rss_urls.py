#!/usr/bin/env python3
"""Unit tests for parse_rss_urls extractor."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from abx_plugins.plugins.parse_rss_urls.parse_rss_test_helpers import (
    parse_rss_urls_env,
    run_parse_rss_urls,
)

PLUGIN_DIR = Path(__file__).parent.parent
SCRIPT_PATH = next(PLUGIN_DIR.glob("on_Snapshot__*_parse_rss_urls.*"), None)


class TestParseRssUrls:
    """Test the parse_rss_urls extractor CLI."""

    def test_managed_feedparser_dependency_imports(self):
        config = json.loads((PLUGIN_DIR / "config.json").read_text())
        assert config["required_binaries"][0]["binproviders"] == "env,uv"
        uv_override = config["required_binaries"][0]["overrides"]["uv"]
        assert uv_override["install_args"] == ["feedparser==6.0.14"]
        assert uv_override["install_root"].endswith(
            "/uv/packages/parse_rss_urls-6.0.14",
        )

        import feedparser

        # The dev group supplies a compatible import. Without it the same
        # declaration must still install and expose its pinned uv fallback.
        env = parse_rss_urls_env()
        assert Path(feedparser.__file__).is_file()
        result = subprocess.run(
            [sys.executable, "-c", "import feedparser; print(feedparser.__file__)"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert Path(result.stdout.strip()).samefile(feedparser.__file__)
        env.pop("PYTHONPATH", None)
        result = subprocess.run(
            [
                "uv",
                "run",
                "--isolated",
                "--locked",
                "--no-default-groups",
                "--project",
                str(PLUGIN_DIR.parents[2]),
                "python",
                "-c",
                "import subprocess, sys; "
                "from abx_plugins.plugins.parse_rss_urls.parse_rss_test_helpers import parse_rss_urls_env; "
                "subprocess.run([sys.executable, '-c', 'import feedparser; print(feedparser.__version__, feedparser.__file__)'], env=parse_rss_urls_env(), check=True)",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        assert result.returncode == 0, result.stderr
        version, module_path = result.stdout.strip().split(maxsplit=1)
        assert version == "6.0.14"
        assert Path(module_path).is_relative_to(
            Path(env["ABXPKG_LIB_DIR"]) / "uv" / "packages" / "parse_rss_urls-6.0.14",
        )

    def test_parses_http_rss_feed(self, tmp_path, httpserver):
        """Test fetching and parsing an RSS feed over HTTP."""
        httpserver.expect_request("/rss").respond_with_data(
            """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Served Feed</title>
    <link>https://example.com</link>
    <item>
      <title>Served Post</title>
      <link>https://example.com/served-post</link>
      <pubDate>Mon, 01 Jan 2024 12:00:00 GMT</pubDate>
    </item>
  </channel>
</rss>
            """,
            content_type="application/rss+xml",
        )
        result = run_parse_rss_urls(
            [
                str(SCRIPT_PATH),
                "--url",
                httpserver.url_for("/rss"),
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
        )

        assert result.returncode == 0, result.stderr
        lines = [
            line
            for line in result.stdout.strip().split("\n")
            if line.strip() and '"type": "Snapshot"' in line
        ]
        assert len(lines) == 1, result.stdout
        entries = [json.loads(line) for line in lines]
        assert entries[0]["type"] == "Snapshot"
        assert entries[0]["url"] == "https://example.com/served-post"
        assert entries[0]["title"] == "Served Post"
        assert "URLs parsed" in result.stderr or "URLs parsed" in result.stdout

    def test_extracts_urls_from_rss_feed(self, tmp_path):
        """Test extracting URLs from an RSS 2.0 feed."""
        input_file = tmp_path / "feed.rss"
        input_file.write_text("""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Test Feed</title>
    <link>https://example.com</link>
    <item>
      <title>First Post</title>
      <link>https://example.com/post/1</link>
      <pubDate>Mon, 01 Jan 2024 12:00:00 GMT</pubDate>
    </item>
    <item>
      <title>Second Post</title>
      <link>https://example.com/post/2</link>
      <pubDate>Tue, 02 Jan 2024 12:00:00 GMT</pubDate>
    </item>
  </channel>
</rss>
        """)

        result = run_parse_rss_urls(
            [str(SCRIPT_PATH), "--url", f"file://{input_file}"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        assert "URLs parsed" in result.stderr or "URLs parsed" in result.stdout

        # Output goes to stdout (JSONL)
        lines = [
            line
            for line in result.stdout.strip().split("\n")
            if line.strip() and '"type": "Snapshot"' in line
        ]
        assert len(lines) == 2

        entries = [json.loads(line) for line in lines]
        urls = {e["url"] for e in entries}
        titles = {e.get("title") for e in entries}

        assert "https://example.com/post/1" in urls
        assert "https://example.com/post/2" in urls
        assert "First Post" in titles
        assert "Second Post" in titles

    def test_extracts_urls_from_atom_feed(self, tmp_path):
        """Test extracting URLs from an Atom feed."""
        input_file = tmp_path / "feed.atom"
        input_file.write_text("""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Test Atom Feed</title>
  <entry>
    <title>Atom Post 1</title>
    <link href="https://atom.example.com/entry/1"/>
    <updated>2024-01-01T12:00:00Z</updated>
  </entry>
  <entry>
    <title>Atom Post 2</title>
    <link href="https://atom.example.com/entry/2"/>
    <updated>2024-01-02T12:00:00Z</updated>
  </entry>
</feed>
        """)

        result = run_parse_rss_urls(
            [str(SCRIPT_PATH), "--url", f"file://{input_file}"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        # Output goes to stdout (JSONL)
        lines = [
            line
            for line in result.stdout.strip().split("\n")
            if line.strip() and '"type": "Snapshot"' in line
        ]
        urls = {json.loads(line)["url"] for line in lines}

        assert "https://atom.example.com/entry/1" in urls
        assert "https://atom.example.com/entry/2" in urls

    def test_wallabag_atom(self, tmp_path):
        # Wallabag 2.6.19 emits both the original article and its reader page.
        source = tmp_path / "feed.atom"
        source.write_text("""<feed xmlns="http://www.w3.org/2005/Atom">
<generator uri="https://wallabag.org" version="2.6.19">wallabag</generator>
<entry>
<title><![CDATA[End-to-End Encryption is not the End of the Story]]></title>
<link href="https://media.ccc.de/v/40c3-2718-end-to-end-encryption-is-not-the-end-of-the-story-security-and-privacy-issues-in-signal-whatsapp-co"/>
<link rel="alternate" type="text/html"
      href="http://127.0.0.1:18756/view/2"/>
<link rel="via"
      href="https://media.ccc.de/v/40c3-2718-end-to-end-encryption-is-not-the-end-of-the-story-security-and-privacy-issues-in-signal-whatsapp-co"/>
<id>wallabag:127.0.0.1:18756:wallabag:entry:2</id>
<updated>2026-12-31T23:20:32+00:00</updated>
<published>2026-12-31T23:20:19+00:00</published>
            <category term="t:security-privacy" label="security &amp; privacy" />
</entry>
</feed>""")
        result = run_parse_rss_urls(
            [str(SCRIPT_PATH), "--url", source.as_uri()],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        records = [
            json.loads(line)
            for line in result.stdout.splitlines()
            if line.startswith("{")
        ]
        [item] = [record for record in records if record["type"] == "Snapshot"]
        assert (
            item["url"]
            == "https://media.ccc.de/v/40c3-2718-end-to-end-encryption-is-not-the-end-of-the-story-security-and-privacy-issues-in-signal-whatsapp-co"
        )
        assert item["title"] == "End-to-End Encryption is not the End of the Story"
        assert item["bookmarked_at"] == "2026-12-31T23:20:19+00:00"
        assert item["tags"] == "security & privacy"
        assert [row["name"] for row in records if row["type"] == "Tag"] == [
            "security & privacy",
        ]

    def test_noresults_when_no_entries(self, tmp_path):
        """Test that script succeeds without output when feed has no entries."""
        input_file = tmp_path / "empty.rss"
        input_file.write_text("""<?xml version="1.0"?>
<rss version="2.0">
  <channel>
    <title>Empty Feed</title>
  </channel>
</rss>
        """)

        result = run_parse_rss_urls(
            [str(SCRIPT_PATH), "--url", f"file://{input_file}"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        assert '"status": "noresults"' in result.stdout
        assert '"output_str": "0 URLs parsed"' in result.stdout
        assert "0 URLs parsed" in result.stderr
        assert not (tmp_path / "parse_rss_urls" / "urls.jsonl").exists()

    def test_http_fetch_failure_reports_noresults(self, tmp_path, httpserver):
        """HTTP fallback fetch failures mean the URL was not parseable as RSS."""
        httpserver.expect_request("/not-a-feed").respond_with_data(
            "<html><title>Not a feed</title></html>",
            status=500,
            content_type="text/html",
        )

        result = run_parse_rss_urls(
            [str(SCRIPT_PATH), "--url", httpserver.url_for("/not-a-feed")],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        assert '"status": "noresults"' in result.stdout
        assert '"output_str": "0 URLs parsed"' in result.stdout
        assert '"status": "failed"' not in result.stdout
        assert not (tmp_path / "parse_rss_urls" / "urls.jsonl").exists()

    def test_http_html_page_reports_noresults(self, tmp_path, httpserver):
        """Ordinary HTTP HTML pages are not RSS feeds and should not fail crawls."""
        httpserver.expect_request("/article").respond_with_data(
            "<!doctype html><html><head><title>Article</title></head><body>"
            '<a href="https://example.com/linked">Linked page</a>'
            "</body></html>",
            status=200,
            content_type="text/html; charset=utf-8",
        )

        result = run_parse_rss_urls(
            [str(SCRIPT_PATH), "--url", httpserver.url_for("/article")],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0, result.stderr
        assert '"status": "noresults"' in result.stdout
        assert '"output_str": "0 URLs parsed"' in result.stdout
        assert '"type": "Snapshot"' not in result.stdout
        assert not (tmp_path / "parse_rss_urls" / "urls.jsonl").exists()

    def test_http_rss_feed_with_unsafe_xml_fails(self, tmp_path, httpserver):
        """Feed-shaped XML errors remain hard failures instead of silent noresults."""
        httpserver.expect_request("/feed.rss").respond_with_data(
            """<?xml version="1.0"?>
<!DOCTYPE rss SYSTEM "feed[>].dtd" [
  <!ENTITY local SYSTEM "file:///missing-feed-resource">
]>
<rss version="2.0">
  <channel>
    <item><link>https://example.com/post</link></item>
  </channel>
</rss>
""",
            status=200,
            content_type="application/rss+xml",
        )

        result = run_parse_rss_urls(
            [str(SCRIPT_PATH), "--url", httpserver.url_for("/feed.rss")],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 1
        assert '"status": "failed"' in result.stdout
        assert "XML declarations that can reference external files" in result.stderr
        assert not (tmp_path / "parse_rss_urls" / "urls.jsonl").exists()

    def test_exits_1_when_file_not_found(self, tmp_path):
        """Test that script exits with code 1 when file doesn't exist."""
        result = run_parse_rss_urls(
            [str(SCRIPT_PATH), "--url", "file:///nonexistent/feed.rss"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 1
        assert "Failed to fetch" in result.stderr
        assert '"status": "failed"' in result.stdout

    def test_handles_html_entities_in_urls(self, tmp_path):
        """Test that HTML entities in URLs are decoded."""
        input_file = tmp_path / "feed.rss"
        input_file.write_text("""<?xml version="1.0"?>
<rss version="2.0">
  <channel>
    <item>
      <title>Entity Test</title>
      <link>https://example.com/page?a=1&amp;b=2</link>
    </item>
  </channel>
</rss>
        """)

        result = run_parse_rss_urls(
            [str(SCRIPT_PATH), "--url", f"file://{input_file}"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        # Output goes to stdout (JSONL)
        lines = [
            line
            for line in result.stdout.strip().split("\n")
            if '"type": "Snapshot"' in line
        ]
        entry = json.loads(lines[0])
        assert entry["url"] == "https://example.com/page?a=1&b=2"

    def test_trims_quote_garbage_from_feed_links(self, tmp_path):
        """Malformed feed links should stop at entity-decoded quotes."""
        input_file = tmp_path / "feed.rss"
        input_file.write_text("""<?xml version="1.0"?>
<rss version="2.0">
  <channel>
    <item>
      <title>Broken Link</title>
      <link>https://example.com&quot;&gt;&lt;img</link>
    </item>
  </channel>
</rss>
        """)

        result = run_parse_rss_urls(
            [str(SCRIPT_PATH), "--url", f"file://{input_file}"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        lines = [
            line
            for line in result.stdout.strip().split("\n")
            if '"type": "Snapshot"' in line
        ]
        entry = json.loads(lines[0])
        assert entry["url"] == "https://example.com"

    def test_includes_optional_metadata(self, tmp_path):
        """Test that title and timestamp are included when present."""
        input_file = tmp_path / "feed.rss"
        input_file.write_text("""<?xml version="1.0"?>
<rss version="2.0">
  <channel>
    <item>
      <title>Test Title</title>
      <link>https://example.com/test</link>
      <pubDate>Wed, 15 Jan 2020 10:30:00 GMT</pubDate>
    </item>
  </channel>
</rss>
        """)

        result = run_parse_rss_urls(
            [str(SCRIPT_PATH), "--url", f"file://{input_file}"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        # Output goes to stdout (JSONL)
        lines = [
            line
            for line in result.stdout.strip().split("\n")
            if '"type": "Snapshot"' in line
        ]
        entry = json.loads(lines[0])
        assert entry["url"] == "https://example.com/test"
        assert entry["title"] == "Test Title"
        # Parser converts timestamp to bookmarked_at
        assert "bookmarked_at" in entry

    def test_overwrites_stale_urls_file_on_rerun(self, tmp_path):
        """Test that reruns overwrite stale parser output instead of skipping."""
        input_file = tmp_path / "feed.rss"
        input_file.write_text("""<?xml version="1.0"?>
<rss version="2.0">
  <channel>
    <item>
      <title>Fresh Item</title>
      <link>https://fresh.example.com/post</link>
    </item>
  </channel>
</rss>
        """)

        urls_dir = tmp_path / "parse_rss_urls"
        urls_dir.mkdir(parents=True, exist_ok=True)
        urls_file = urls_dir / "urls.jsonl"
        urls_file.write_text(
            '{"type":"Snapshot","url":"https://stale.example.com/post"}\n',
        )
        env = os.environ.copy()
        env["SNAP_DIR"] = str(tmp_path)

        result = run_parse_rss_urls(
            [str(SCRIPT_PATH), "--url", f"file://{input_file}"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            env=env,
        )

        assert result.returncode == 0
        file_lines = [
            line for line in urls_file.read_text().splitlines() if line.strip()
        ]
        assert len(file_lines) == 1
        entry = json.loads(file_lines[0])
        assert entry["url"] == "https://fresh.example.com/post"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
