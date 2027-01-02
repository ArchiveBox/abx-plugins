# ci-environment: provider-public
"""Check a multi-chapter work through the shared browser session."""

import json

from abx_plugins.plugins.base.testing import (
    parse_jsonl_records,
    run_hook,
    run_hook_and_parse,
)
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session


def test_work(tmp_path, ensure_chrome_test_prereqs, ao3_hook, ao3_url):
    url = ao3_url
    with chrome_session(tmp_path, test_url=url, timeout=60) as (_, _, chrome, env):
        code, result, stderr = run_hook_and_parse(
            ao3_hook,
            url,
            None,
            cwd=chrome.parent,
            env=env,
            timeout=90,
        )
        assert code == 0, stderr
        assert result and result["status"] == "succeeded", (result, stderr)
        saved = chrome.parent / "ao3"
        with (saved / "ao3.ldjson").open() as stream:
            work = json.loads(next(stream))
        assert work["name"] == "A Tale Retold - The Ever-Burning Flame"
        assert work["author"][0]["name"] == "Disaster_Writer"
        assert work["numberOfChapters"] == 8
        assert "General Audiences" == work["contentRating"]
        assert "The Ever-Burning Flame" in work["genre"]
        with (saved / "files/work.html").open() as html:
            assert sum('class="heading"' in line for line in html) >= 8


def test_series(tmp_path, ensure_chrome_test_prereqs, ao3_hook):
    url = "https://archiveofourown.org/series/6602681"
    with chrome_session(tmp_path, test_url=url, timeout=60) as (_, _, chrome, env):
        code, stdout, stderr = run_hook(
            ao3_hook,
            url,
            None,
            cwd=chrome.parent,
            env=env,
            extra_args=["--depth=1"],
        )
        assert code == 0, stderr
        records = parse_jsonl_records(stdout)
        assert records[-1]["status"] == "succeeded", (records, stderr)
        assert records[0]["type"] == "Snapshot"
        assert records[0]["url"] == "https://archiveofourown.org/works/92905581"
        assert records[0]["depth"] == 2
        with (chrome.parent / "ao3/ao3.ldjson").open() as stream:
            work = json.loads(next(stream))
        assert work["position"] == 1
        assert work["name"] == records[0]["title"]
        assert work["author"][0]["name"] == "BudgetWHOA"
