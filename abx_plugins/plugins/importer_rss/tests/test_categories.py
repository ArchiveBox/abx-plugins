"""Real RSS/Atom CLI parsing against static XML served over HTTP."""

import json
import os
import subprocess
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from threading import Thread

import pytest

from abx_plugins.plugins.base.importers import read_records


@pytest.mark.parametrize("kind", ["rss", "atom"])
@pytest.mark.parametrize("enabled", [None, False, True])
def test_categories_are_always_imported_as_tags(tmp_path, kind, enabled):
    if kind == "rss":
        xml = '<rss version="2.0"><channel><title>Reading list</title><item><guid>one</guid><title>First</title><link>https://example.com/first</link><category> Technology </category><category>Science &amp; Society</category><category>Technology</category><category> </category><category>&amp;#160;</category></item><item><guid>two</guid><link>https://example.com/second</link></item></channel></rss>'
    else:
        xml = '<feed xmlns="http://www.w3.org/2005/Atom"><title>Reading list</title><entry><id>one</id><title>First</title><link href="https://example.com/first"/><category term=" Technology "/><category term="Science &amp; Society"/><category term="Technology"/><category term=" "/><category term="&amp;#160;"/></entry><entry><id>two</id><link href="https://example.com/second"/></entry></feed>'
    (tmp_path / "feed.xml").write_text(xml)
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        partial(SimpleHTTPRequestHandler, directory=str(tmp_path)),
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    request = {
        "version": 1,
        "action": "import",
        "feed": "feed",
        "limit": 10,
        "checkpoint": {},
        "settings": {
            "IMPORTER_RSS_URL": f"http://127.0.0.1:{server.server_port}/feed.xml",
        },
    }
    if enabled is not None:
        request["settings"]["IMPORTER_RSS_IMPORT_TAGS"] = enabled
    try:
        result = subprocess.run(
            [sys.executable, "-m", "abx_plugins.plugins.importer_rss.commands.import"],
            input=json.dumps(request),
            text=True,
            capture_output=True,
            check=True,
            timeout=30,
            env={**os.environ, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"},
        )
        records = list(read_records(result.stdout.splitlines(), request))
        assert records[-1]["status"] == "succeeded"
        assert len(records) == 3
        assert records[0]["url"] == "https://example.com/first"
        assert records[0]["metadata"].get("tags", []) == (
            ["Technology", "Science & Society"]
        )
        assert records[1]["metadata"].get("tags", []) == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_wallabag_atom(capsys):
    import_feed = import_module(
        "abx_plugins.plugins.importer_rss.commands.import",
    ).import_feed
    # Wallabag's reader and the original article are both alternate links.
    article = "https://www.brendangregg.com/blog//2026-12-29/performance-prompts.html"
    feed = f"""<feed xmlns="http://www.w3.org/2005/Atom">
    <generator uri="https://wallabag.org" version="2.6.19">wallabag</generator>
    <entry>
        <title><![CDATA[Performance Prompts]]></title>
        <link href="{article}"/>
        <link rel="alternate" type="text/html" href="http://127.0.0.1:18756/view/1"/>
        <link rel="via" href="{article}"/>
        <id>wallabag:127.0.0.1:18756:wallabag:entry:1</id>
        <updated>2026-12-31T23:20:32+00:00</updated>
        <published>2026-12-31T23:20:17+00:00</published>
        <category term="t:performance-engineering" label="performance engineering"/>
        <category term="t:ai-tools" label="ai &amp; tools"/>
    </entry></feed>"""
    source = "http://127.0.0.1:18756/"
    request = {
        "version": 1,
        "action": "import",
        "feed": "feed",
        "limit": 10,
        "checkpoint": {},
        "settings": {"IMPORTER_RSS_URL": source},
    }
    import_feed(request, feed.encode(), source)
    item, result = read_records(capsys.readouterr().out.splitlines(), request)
    assert result["status"] == "succeeded"
    assert item["url"] == article
    assert item["title"] == "Performance Prompts"
    assert item["metadata"]["tags"] == ["performance engineering", "ai & tools"]
    assert item["metadata"]["bookmarked_at"] == "2026-12-31T23:20:17+00:00"
