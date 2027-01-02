# ci-environment: provider-public
"""Discover and validate full books from independent publishers in Chrome."""

import json
import zipfile
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import run_hook_and_parse
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session


@pytest.mark.parametrize(
    "url,title,author,formats",
    [
        ("https://www.gutenberg.org/ebooks/11", "Alice", "Carroll", {".epub", ".mobi"}),
        ("https://git-scm.com/book/en/v2", "Pro Git", "Chacon", {".epub", ".pdf"}),
        (
            "https://www.fadedpage.com/showbook.php?pid=20180218",
            "In Bohemia",
            "Hunt",
            {".epub", ".mobi", ".pdf"},
        ),
    ],
)
def test_ebook_links(tmp_path, ensure_chrome_test_prereqs, url, title, author, formats):
    hook = Path(__file__).resolve().parents[1] / "on_Snapshot__56_ebooks.js"
    with chrome_session(tmp_path, test_url=url, timeout=60) as (_, _, chrome, env):
        code, result, stderr = run_hook_and_parse(
            hook,
            url,
            None,
            cwd=chrome.parent,
            env=env,
            timeout=100,
        )
        assert code == 0, stderr
        assert result and result["status"] == "succeeded", (result, stderr)
        output = chrome.parent / "ebooks"
        with (output / "books.ldjson").open() as stream:
            records = [json.loads(line) for line in stream]
        assert records == result["output_json"]["@graph"]
        assert formats <= {Path(entry["contentUrl"]).suffix for entry in records}
        text = (output / "books.txt").read_text()
        assert title in text and author in text
        for entry in records:
            assert entry["url"] == url
            if entry["contentUrl"].endswith(".pdf"):
                with (output / entry["contentUrl"]).open("rb") as stream:
                    assert stream.read(5) == b"%PDF-"
                assert title in entry["name"]
            if entry["contentUrl"].endswith(".mobi"):
                with (output / entry["contentUrl"]).open("rb") as stream:
                    stream.seek(60)
                    assert stream.read(8) == b"BOOKMOBI"
        record = next(
            entry for entry in records if entry["contentUrl"].endswith(".epub")
        )
        with zipfile.ZipFile(output / record["contentUrl"]) as archive:
            assert archive.read("mimetype") == b"application/epub+zip"
        assert title in record["name"]
        assert author in str(record["author"])
        assert (output / record["image"]).stat().st_size > 1024
