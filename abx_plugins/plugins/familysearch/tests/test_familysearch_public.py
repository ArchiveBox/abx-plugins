# ci-environment: provider-public
"""Exercise FamilySearch's published records and relationships in Chrome."""

import json

from abx_plugins.plugins.base.testing import run_hook_and_parse
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session


def test_census_record(
    tmp_path,
    familysearch_hook,
    familysearch_url,
    ensure_chrome_test_prereqs,
):
    with chrome_session(tmp_path, test_url=familysearch_url, timeout=60) as (
        _,
        _,
        chrome,
        env,
    ):
        code, record, err = run_hook_and_parse(
            familysearch_hook,
            familysearch_url,
            None,
            cwd=chrome.parent,
            env=env,
        )
        assert code == 0, err
        assert record and record["status"] == "succeeded", record
        assert record["output_str"] == "familysearch/familysearch.ldjson"
        with (chrome.parent / record["output_str"]).open() as stream:
            census, *household = map(json.loads, stream)
        assert census["name"] == "Isaac Searfoss"
        assert census["isPartOf"]["name"] == "United States, Census, 1870"
        assert familysearch_url in census["citation"]
        assert (
            chrome.parent / "familysearch/citation.txt"
        ).read_text().strip() == census["citation"]
        facts = {p["name"]: p["value"] for p in census["additionalProperty"]}
        assert facts["FamilySearch Film Number"] == "000552781"
        assert facts["FamilySearch DGS"] == "004278480"
        assert facts["Image Number"] == "140"
        assert facts["Line Number"] == "5"
        assert any(p["name"] == "Caroline Searfoss" for p in household)
        text = (chrome.parent / "familysearch/record.txt").read_text()
        assert "Caroline Searfoss" in text
        assert "004278480" in text


def test_public_ancestor(tmp_path, familysearch_hook, ensure_chrome_test_prereqs):
    url = "https://ancestors.familysearch.org/en/LZJW-C31/"
    with chrome_session(tmp_path, test_url=url, timeout=60) as (_, _, chrome, env):
        code, record, err = run_hook_and_parse(
            familysearch_hook,
            url,
            None,
            cwd=chrome.parent,
            env=env,
        )
        assert code == 0, err
        assert record and record["status"] == "succeeded", record
        with (chrome.parent / record["output_str"]).open() as stream:
            person = json.loads(next(stream))
        assert person["identifier"] == "LZJW-C31"
        assert person["spouse"][0]["name"] == "Mary Ann Todd"
        assert "Hardin, Kentucky" in person["description"]
        assert person["citation"]
