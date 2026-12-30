#!/usr/bin/env python3
"""Unit tests for parse_txt_urls extractor."""

import json
import os
import subprocess
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).parent.parent
SCRIPT_PATH = next(PLUGIN_DIR.glob("on_Snapshot__*_parse_txt_urls.*"), None)


class TestParseTxtUrls:
    """Test the parse_txt_urls extractor CLI."""

    def test_saved_source_read_failure_preserves_existing_urls(self, tmp_path):
        source = tmp_path / "readability/content.txt"
        source.parent.mkdir(parents=True)
        source.write_text("https://archivebox.io/tests/new")
        saved = tmp_path / "parse_txt_urls/urls.jsonl"
        saved.parent.mkdir()
        original = b'{"type":"Snapshot","url":"https://archivebox.io/tests/saved"}\n'
        saved.write_bytes(original)
        source.chmod(0)
        try:
            with pytest.raises(PermissionError):
                source.read_bytes()
            result = subprocess.run(
                [str(SCRIPT_PATH), "--url", "https://archivebox.io/tests/"],
                cwd=tmp_path,
                env={**os.environ, "SNAP_DIR": str(tmp_path)},
                capture_output=True,
                text=True,
                timeout=10,
            )
        finally:
            source.chmod(0o600)
        assert result.returncode == 1, result.stdout + result.stderr
        records = [
            json.loads(line)
            for line in result.stdout.splitlines()
            if line.startswith("{")
        ]
        status = next(row for row in records if row["type"] == "ArchiveResult")
        assert status["status"] == "failed"
        assert "Permission denied" in result.stderr
        assert saved.read_bytes() == original

    @pytest.mark.parametrize(
        "padding",
        [0, 262144 - 8192 - 1, 262144 - 8192 - 20, 262144 - 20],
    )
    def test_distinguishes_apostrophes_from_surrounding_quotes(self, tmp_path, padding):
        url = "https://aaib.gov.in/What's%20New%20Assets/Preliminary%20Report%20VT-EXO.pdf"
        input_file = tmp_path / "apostrophes.txt"
        input_file.write_text(
            " " * padding
            + "'https://example.com/quoted'after\n"
            + f'{url}\n"{url}"\n[Report]({url})\n'
            + "https://example.com/?q='word'\n"
            + "https://example.com/What's_(new)).text\n"
            + "https://example.com/What&#39;s\n"
            + "https://example.com/trailing'\n"
            + " " * 9000,
        )
        result = subprocess.run(
            [str(SCRIPT_PATH), "--url", input_file.as_uri()],
            cwd=tmp_path,
            env={**os.environ, "SNAP_DIR": str(tmp_path)},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        records = [
            json.loads(line)
            for line in result.stdout.splitlines()
            if line.startswith("{")
        ]
        expected = {
            url,
            "https://example.com/quoted",
            "https://example.com/?q='word'",
            "https://example.com/What's_(new)",
            "https://example.com/What's",
            "https://example.com/trailing",
        }
        assert {
            record["url"] for record in records if record["type"] == "Snapshot"
        } == expected
        saved = tmp_path / "parse_txt_urls" / "urls.jsonl"
        assert {
            json.loads(line)["url"] for line in saved.read_text().splitlines()
        } == expected

    def test_extracts_urls_including_real_example_com(self, tmp_path):
        """Test extracting URLs from plain text including real example.com."""
        input_file = tmp_path / "urls.txt"
        input_file.write_text("""
https://example.com
https://example.com/page
https://www.iana.org/domains/reserved
        """)

        result = subprocess.run(
            [str(SCRIPT_PATH), "--url", f"file://{input_file}"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0, f"Failed: {result.stderr}"
        assert "URLs parsed" in result.stderr

        # Parse Snapshot records from stdout
        lines = [
            line
            for line in result.stdout.strip().split("\n")
            if line.strip() and '"type": "Snapshot"' in line
        ]
        assert len(lines) == 3

        urls = set()
        for line in lines:
            entry = json.loads(line)
            assert entry["type"] == "Snapshot"
            assert "url" in entry
            urls.add(entry["url"])

        # Verify real URLs are extracted correctly
        assert "https://example.com" in urls
        assert "https://example.com/page" in urls
        assert "https://www.iana.org/domains/reserved" in urls

        # Verify ArchiveResult record
        assert '"type": "ArchiveResult"' in result.stdout
        assert '"status": "succeeded"' in result.stdout

    def test_extracts_urls_from_mixed_content(self, tmp_path):
        """Test extracting URLs embedded in prose text."""
        input_file = tmp_path / "mixed.txt"
        input_file.write_text("""
<link rel="stylesheet" href="https://use.typekit.net/lnb4sjc.css">
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:dc="http://purl.org/dc/elements/1.1/">
Check out this great article at https://blog.example.com/post
You can also visit http://docs.test.org for more info.
Also see https://github.com/user/repo for the code.
        """)

        result = subprocess.run(
            [str(SCRIPT_PATH), "--url", f"file://{input_file}"],
            cwd=tmp_path,
            env={**os.environ, "SNAP_DIR": str(tmp_path)},
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        lines = [
            line
            for line in result.stdout.strip().split("\n")
            if '"type": "Snapshot"' in line
        ]
        urls = {json.loads(line)["url"] for line in lines}

        assert "https://use.typekit.net/lnb4sjc.css" not in urls
        saved = tmp_path / "parse_txt_urls/urls.jsonl"
        assert {
            json.loads(line)["url"] for line in saved.read_text().splitlines()
        } == urls | {
            "https://use.typekit.net/lnb4sjc.css",
        }
        assert "http://www.w3.org/1999/02/22-rdf-syntax-ns#" not in urls
        assert "http://purl.org/dc/elements/1.1/" not in urls
        assert "https://blog.example.com/post" in urls
        assert "http://docs.test.org" in urls
        assert "https://github.com/user/repo" in urls

    def test_handles_markdown_urls(self, tmp_path):
        """Test handling URLs in markdown format with parentheses."""
        input_file = tmp_path / "markdown.txt"
        input_file.write_text("""
[Example](https://example.com/page)
[Wiki](https://en.wikipedia.org/wiki/Classification_(machine_learning))
        """)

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
        urls = {json.loads(line)["url"] for line in lines}

        assert "https://example.com/page" in urls
        assert "https://en.wikipedia.org/wiki/Classification_(machine_learning)" in urls

    def test_trims_markdown_trailing_garbage_after_extra_closing_paren(self, tmp_path):
        """Trailing garbage after an unmatched markdown close paren should be dropped."""
        input_file = tmp_path / "markdown-garbage.txt"
        input_file.write_text(
            "https://example.com/article_(thing)?q=1).text and more text",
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
        urls = {json.loads(line)["url"] for line in lines}

        assert "https://example.com/article_(thing)?q=1" in urls

    def test_extracts_comma_separated_urls_without_merging_them(self, tmp_path):
        """Test that adjacent CSV-style URLs are emitted separately."""
        input_file = tmp_path / "csv.txt"
        input_file.write_text("https://sweeting.me,https://google.com")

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
        urls = {json.loads(line)["url"] for line in lines}

        assert urls == {"https://sweeting.me", "https://google.com"}

    def test_stops_at_html_quote_garbage(self, tmp_path):
        """Entity-decoded quote garbage should not become part of the URL."""
        input_file = tmp_path / "quoted.txt"
        input_file.write_text(
            "https://example.com&quot;&gt;<img src=x> and https://other.test/path",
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
        urls = {json.loads(line)["url"] for line in lines}
        assert "https://example.com" in urls
        assert "https://other.test/path" in urls
        assert all('"' not in url for url in urls)

    def test_noresults_when_no_urls_found(self, tmp_path):
        """Test that script succeeds without output when no URLs are found."""
        input_file = tmp_path / "empty.txt"
        input_file.write_text("no urls here, just plain text")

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
        assert not (tmp_path / "parse_txt_urls" / "urls.jsonl").exists()

    def test_exits_1_when_file_not_found(self, tmp_path):
        """Test that script exits with code 1 when file doesn't exist."""
        result = subprocess.run(
            [str(SCRIPT_PATH), "--url", "file:///nonexistent/path.txt"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 1
        assert "Failed to fetch" in result.stderr
        assert '"status": "failed"' in result.stdout

    def test_deduplicates_urls(self, tmp_path):
        """Test that duplicate URLs are deduplicated."""
        input_file = tmp_path / "dupes.txt"
        input_file.write_text("""
https://example.com
https://example.com
https://example.com
https://other.com
        """)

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
        assert len(lines) == 2

    def test_outputs_to_stdout(self, tmp_path):
        """Test that output goes to stdout in JSONL format."""
        input_file = tmp_path / "urls.txt"
        input_file.write_text("https://new.com\nhttps://other.com")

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
        assert len(lines) == 2

        urls = {json.loads(line)["url"] for line in lines}
        assert "https://new.com" in urls
        assert "https://other.com" in urls

    def test_output_is_valid_json(self, tmp_path):
        """Test that output contains required fields."""
        input_file = tmp_path / "urls.txt"
        input_file.write_text("https://example.com")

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
        assert entry["type"] == "Snapshot"
        assert entry["plugin"] == "parse_txt_urls"

    def test_overwrites_stale_urls_file_on_rerun(self, tmp_path):
        """Test that reruns overwrite stale parser output instead of skipping."""
        input_file = tmp_path / "urls.txt"
        input_file.write_text("https://fresh.example.com\n")

        urls_dir = tmp_path / "parse_txt_urls"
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
