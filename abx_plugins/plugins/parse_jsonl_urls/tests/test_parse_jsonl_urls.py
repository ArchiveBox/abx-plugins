#!/usr/bin/env python3
"""Unit tests for parse_jsonl_urls extractor."""

import json
import os
import subprocess
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).parent.parent
SCRIPT_PATH = next(PLUGIN_DIR.glob("on_Snapshot__*_parse_jsonl_urls.*"), None)


class TestParseJsonlUrls:
    """Test the parse_jsonl_urls extractor CLI."""

    @pytest.mark.parametrize("parser", ["parse_jsonl_urls", "parse_txt_urls"])
    @pytest.mark.parametrize(
        ("source", "expected_tags"),
        [
            (
                json.dumps(
                    {
                        "url": "https://example.com/reading",
                        "title": "Saved article",
                        "savedId": "123",
                        "_createdAt": 1609459200,
                        "isFavorite": True,
                        "tags": [
                            {"id": "1", "name": "reading list"},
                            {"id": "2", "name": "⭐️"},
                        ],
                    },
                ),
                "reading list,⭐️",
            ),
            (
                json.dumps(
                    {
                        "url": "https://example.com/reading",
                        "title": "Saved article",
                        "savedId": "456",
                        "_createdAt": 1609459200,
                        "isFavorite": True,
                        "tags": [],
                    },
                ),
                "⭐️",
            ),
            (
                "title,url,time_added,tags,status\n"
                "Saved article,https://example.com/reading,1609459200,reading list|⭐️,unread\n",
                "reading list,⭐️",
            ),
        ],
    )
    def test_pocket_export_metadata(self, tmp_path, parser, source, expected_tags):
        input_file = tmp_path / "stdin.txt"
        input_file.write_text(source)
        script = next((PLUGIN_DIR.parent / parser).glob("on_Snapshot__*"))
        result = subprocess.run(
            [str(script), "--url", input_file.as_uri()],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        emitted = [
            json.loads(line)
            for line in result.stdout.splitlines()
            if line.startswith("{")
        ]
        snapshots = [record for record in emitted if record.get("type") == "Snapshot"]
        assert len(snapshots) == 1, result.stdout
        assert snapshots[0]["url"] == "https://example.com/reading"
        assert snapshots[0]["title"] == "Saved article"
        assert snapshots[0]["tags"] == expected_tags
        assert snapshots[0]["bookmarked_at"] == "2021-01-01T00:00:00+00:00"
        if parser == "parse_jsonl_urls":
            assert {r["name"] for r in emitted if r.get("type") == "Tag"} == set(
                expected_tags.split(","),
            )

    def test_wallabag_json(self, tmp_path):
        # From Wallabag's tests/fixtures/Import/wallabag-v2.json.
        source = tmp_path / "wallabag-v2.json"
        source.write_text(r"""[{
            "title": "Site d'information français d'actualités indépendant et participatif en ligne | Mediapart",
            "url": "https:\/\/www.mediapart.fr\/",
            "is_archived": false,
            "is_starred": true,
            "tags": ["mediapart", "blog"],
            "created_at": "2016-09-08T11:55:58+0200"
        }]""")
        result = subprocess.run(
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
        assert item["url"] == "https://www.mediapart.fr/"
        assert item["title"] == json.loads(source.read_text())[0]["title"]
        assert item["bookmarked_at"] == "2016-09-08T11:55:58+02:00"
        assert item["tags"] == "mediapart,blog,⭐️"

    @pytest.mark.parametrize("parser", ["parse_jsonl_urls", "parse_txt_urls"])
    def test_wallabag_csv(self, tmp_path, parser):
        source = tmp_path / "stdin.txt"
        source.write_text("""Title;URL;Content;Tags;"MIME Type";Language;"Creation date"
"End-to-End Encryption is not the End of the Story";https://media.ccc.de/v/40c3-2718-end-to-end-encryption-is-not-the-end-of-the-story-security-and-privacy-issues-in-signal-whatsapp-co;;"security & privacy";"text/html; charset=utf-8";en;"31/12/2026 11:20:19"
""")
        script = next((PLUGIN_DIR.parent / parser).glob("on_Snapshot__*"))
        result = subprocess.run(
            [str(script), "--url", source.as_uri()],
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
        assert item["tags"] == "security & privacy"
        assert item["bookmarked_at"] == "2026-12-31T11:20:19+00:00"

    @pytest.mark.parametrize("format", ["csv", "jsonl", "json"])
    @pytest.mark.parametrize("parser", ["parse_jsonl_urls", "parse_txt_urls"])
    @pytest.mark.parametrize("tags", ["research,reading list", "reading list"])
    def test_archivebox_export_metadata_roundtrip(self, tmp_path, format, parser, tags):
        import csv

        record = {
            "type": "Snapshot",
            "schema_version": "0.9.78",
            "url": "https://example.com/a,b?q=one,two&literal=amp;",
            "title": 'Research, "quoted"\nsecond line',
            "bookmarked_at": "2020-01-02T12:34:56.123456+00:00",
            "tags": tags,
        }
        source = tmp_path / "stdin.txt"
        with source.open("w", newline="") as output:
            if format == "csv":
                writer = csv.DictWriter(output, fieldnames=record)
                writer.writeheader()
                writer.writerow(record)
            elif format == "json":
                output.write(json.dumps([record], indent=2))
            else:
                output.write(json.dumps(record) + "\n")
        script = next((PLUGIN_DIR.parent / parser).glob("on_Snapshot__*"))
        result = subprocess.run(
            [str(script), "--url", source.as_uri()],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        emitted = [
            json.loads(line)
            for line in result.stdout.splitlines()
            if line.startswith("{")
        ]
        entries = [entry for entry in emitted if entry.get("type") == "Snapshot"]
        assert len(entries) == 1, result.stdout
        for field in ("url", "title", "bookmarked_at", "tags"):
            assert entries[0][field] == record[field]
        if parser == "parse_jsonl_urls":
            tag_names = {
                entry["name"] for entry in emitted if entry.get("type") == "Tag"
            }
            assert tag_names == set(tags.split(","))
            assert all("," not in name for name in tag_names)

    @pytest.mark.parametrize("as_array", [False, True])
    def test_json_document_preserves_explicit_url_boundary(self, tmp_path, as_array):
        record = {
            "url": "https://archive.today/2026.09.18-104122/https://example.com/story?url=https://other.example/",
            "title": "Imported article",
            "bookmarked_at": "2020-01-02T12:34:56+00:00",
            "tags": ["reader", "saved"],
        }
        input_file = tmp_path / "bookmarks.json"
        input_file.write_text(json.dumps([record] if as_array else record, indent=2))
        result = subprocess.run(
            [str(SCRIPT_PATH), "--url", input_file.as_uri()],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        emitted = [
            json.loads(line)
            for line in result.stdout.splitlines()
            if line.startswith("{")
        ]
        records = [record for record in emitted if record.get("type") == "Snapshot"]
        assert len(records) == 1, result.stdout
        assert records[0]["url"] == record["url"]
        assert records[0]["title"] == record["title"]
        assert records[0]["bookmarked_at"] == record["bookmarked_at"]
        assert records[0]["tags"] == "reader,saved"

    def test_extracts_urls_from_jsonl(self, tmp_path):
        """Test extracting URLs from JSONL bookmark file."""
        input_file = tmp_path / "bookmarks.jsonl"
        input_file.write_text(
            '{"url": "https://example.com", "title": "Example"}\n'
            '{"url": "https://foo.bar/page", "title": "Foo Bar"}\n'
            '{"url": "https://test.org", "title": "Test Org"}\n',
        )

        result = subprocess.run(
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
        assert len(lines) == 3

        entries = [json.loads(line) for line in lines]
        urls = {e["url"] for e in entries}
        titles = {e.get("title") for e in entries}

        assert "https://example.com" in urls
        assert "https://foo.bar/page" in urls
        assert "https://test.org" in urls
        assert "Example" in titles
        assert "Foo Bar" in titles
        assert "Test Org" in titles

    def test_supports_href_field(self, tmp_path):
        """Test that 'href' field is recognized as URL."""
        input_file = tmp_path / "bookmarks.jsonl"
        input_file.write_text('{"href": "https://example.com", "title": "Test"}\n')

        result = subprocess.run(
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
        assert entry["url"] == "https://example.com"

    def test_trims_trailing_quote_garbage_in_url_fields(self, tmp_path):
        """Malformed exported URL fields should stop at quote garbage."""
        input_file = tmp_path / "bookmarks.jsonl"
        input_file.write_text(
            '{"url": "https://example.com\\"><img", "title": "Broken"}\n',
        )

        result = subprocess.run(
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

    def test_supports_description_as_title(self, tmp_path):
        """Test that 'description' field is used as title fallback."""
        input_file = tmp_path / "bookmarks.jsonl"
        input_file.write_text(
            '{"url": "https://example.com", "description": "A description"}\n',
        )

        result = subprocess.run(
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
        assert entry["title"] == "A description"

    def test_parses_various_timestamp_formats(self, tmp_path):
        """Test parsing of different timestamp field names."""
        input_file = tmp_path / "bookmarks.jsonl"
        input_file.write_text(
            '{"url": "https://example.com", "timestamp": 1609459200000000}\n',
        )

        result = subprocess.run(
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
        # Parser converts timestamp to bookmarked_at
        assert "bookmarked_at" in entry

    def test_parses_tags_as_string(self, tmp_path):
        """Test parsing tags as comma-separated string."""
        input_file = tmp_path / "bookmarks.jsonl"
        input_file.write_text(
            '{"url": "https://example.com", "tags": "tech,news,reading"}\n',
        )

        result = subprocess.run(
            [str(SCRIPT_PATH), "--url", f"file://{input_file}"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        # Output goes to stdout (JSONL)
        # Parser converts tags to separate Tag objects in the output
        content = result.stdout
        assert "tech" in content or "news" in content or "Tag" in content

    def test_parses_tags_as_list(self, tmp_path):
        """Test parsing tags as JSON array."""
        input_file = tmp_path / "bookmarks.jsonl"
        input_file.write_text(
            '{"url": "https://example.com", "tags": ["tech", "news"]}\n',
        )

        result = subprocess.run(
            [str(SCRIPT_PATH), "--url", f"file://{input_file}"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        # Output goes to stdout (JSONL)
        # Parser converts tags to separate Tag objects in the output
        content = result.stdout
        assert "tech" in content or "news" in content or "Tag" in content

    @pytest.mark.parametrize("parser", ["parse_jsonl_urls", "parse_txt_urls"])
    def test_wallabag_invalid_tags_preserve_urls(self, tmp_path, parser):
        source = tmp_path / "bookmarks.jsonl"
        urls = ["https://www.mediapart.fr/", "https://news.ycombinator.com/"]
        source.write_text(
            json.dumps(
                {
                    "URL": urls[0],
                    "Creation date": "31/12/2026 11:20:19",
                    "Tags": ["mediapart"],
                },
            )
            + "\n"
            + json.dumps({"url": urls[1], "tags": ["news"]}),
        )
        script = next((PLUGIN_DIR.parent / parser).glob("on_Snapshot__*"))
        result = subprocess.run(
            [str(script), "--url", source.as_uri()],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        records = [json.loads(line) for line in result.stdout.splitlines()]
        items = [record for record in records if record["type"] == "Snapshot"]
        # The text parser sorts its URLs, while the JSONL parser keeps file order.
        assert sorted((item["url"], item["tags"]) for item in items) == [
            (urls[1], "news"),
            (urls[0], "mediapart"),
        ]

    def test_skips_malformed_lines(self, tmp_path):
        """Test that malformed JSON lines are skipped."""
        input_file = tmp_path / "bookmarks.jsonl"
        input_file.write_text(
            '{"url": "https://valid.com"}\n'
            "not valid json\n"
            '{"url": "https://also-valid.com"}\n',
        )

        result = subprocess.run(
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
        assert len(lines) == 2

    def test_skips_entries_without_url(self, tmp_path):
        """Test that entries without URL field are skipped."""
        input_file = tmp_path / "bookmarks.jsonl"
        input_file.write_text(
            '{"url": "https://valid.com"}\n'
            '{"title": "No URL here"}\n'
            '{"url": "https://also-valid.com"}\n',
        )

        result = subprocess.run(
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
        assert len(lines) == 2

    def test_noresults_when_no_urls_found(self, tmp_path):
        """Test that script succeeds without output when no URLs are found."""
        input_file = tmp_path / "empty.jsonl"
        input_file.write_text('{"title": "No URL"}\n')

        result = subprocess.run(
            [str(SCRIPT_PATH), "--url", f"file://{input_file}"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        assert '"status": "noresults"' in result.stdout
        assert '"output_str": "0 URLs parsed"' in result.stdout
        assert "0 URLs parsed" in result.stderr
        assert not (tmp_path / "parse_jsonl_urls" / "urls.jsonl").exists()

    def test_exits_1_when_file_not_found(self, tmp_path):
        """Test that script exits with code 1 when file doesn't exist."""
        result = subprocess.run(
            [
                str(SCRIPT_PATH),
                "--url",
                "file:///nonexistent/bookmarks.jsonl",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 1
        assert "Failed to fetch" in result.stderr
        assert '"status": "failed"' in result.stdout

    def test_handles_html_entities(self, tmp_path):
        """Test that HTML entities in URLs and titles are decoded."""
        input_file = tmp_path / "bookmarks.jsonl"
        input_file.write_text(
            '{"url": "https://example.com/page?a=1&amp;b=2", "title": "Test &amp; Title"}\n',
        )

        result = subprocess.run(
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
        assert entry["title"] == "Test & Title"

    def test_skips_empty_lines(self, tmp_path):
        """Test that empty lines are skipped."""
        input_file = tmp_path / "bookmarks.jsonl"
        input_file.write_text(
            '{"url": "https://example.com"}\n\n   \n{"url": "https://other.com"}\n',
        )

        result = subprocess.run(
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
        assert len(lines) == 2

    def test_output_includes_required_fields(self, tmp_path):
        """Test that output includes required fields."""
        input_file = tmp_path / "bookmarks.jsonl"
        input_file.write_text('{"url": "https://example.com"}\n')

        result = subprocess.run(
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
        assert entry["url"] == "https://example.com"
        assert "type" in entry
        assert "plugin" in entry

    def test_overwrites_stale_urls_file_on_rerun(self, tmp_path):
        """Test that reruns overwrite stale parser output instead of skipping."""
        input_file = tmp_path / "bookmarks.jsonl"
        input_file.write_text(
            '{"url": "https://fresh.example.com", "title": "Fresh"}\n',
        )

        urls_dir = tmp_path / "parse_jsonl_urls"
        urls_dir.mkdir(parents=True, exist_ok=True)
        urls_file = urls_dir / "urls.jsonl"
        urls_file.write_text('{"type":"Snapshot","url":"https://stale.example.com"}\n')
        env = os.environ.copy()
        env["SNAP_DIR"] = str(tmp_path)

        result = subprocess.run(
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
        assert entry["url"] == "https://fresh.example.com"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
