"""Exercise spreadsheet discovery with the existing public Reader CSV export."""

import json
import subprocess
import sys
from pathlib import Path

from abx_plugins.plugins.base.importers import read_records


def test_spreadsheet_reordering(httpserver):
    source = (
        Path(__file__).parents[2]
        / "importer_readwise/tests/fixtures/reader-library.csv"
    )
    header, *rows = source.read_bytes().splitlines()
    request = {
        "version": 1,
        "action": "import",
        "feed": "rows",
        "limit": 2,
        "settings": {
            "IMPORTER_SHEETS_URL": httpserver.url_for("/reader-library.csv"),
            "IMPORTER_SHEETS_COLUMN": "URL",
        },
        "checkpoint": {},
    }
    items = []
    # A row can change position between batches. The importer should
    # advance by row content and report the row number of the current CSV.
    for order, has_more in [(rows, True), (rows[::-1], False), (rows, False)]:
        httpserver.expect_ordered_request("/reader-library.csv").respond_with_data(
            b"\n".join([header, *order]),
            content_type="text/csv",
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "abx_plugins.plugins.importer_sheets.commands.import",
            ],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            check=True,
        )
        *batch, final = read_records(result.stdout.splitlines(), request)
        assert final["status"] == "succeeded", final
        assert final["has_more"] is has_more
        items.extend(batch)
        request["checkpoint"] = final["checkpoint"]

    assert len(items) == len({item["id"] for item in items}) == 4
    assert [item["metadata"]["row"] for item in items] == [2, 3, 2, 3]
    assert items[0]["title"] == "Getting Started with Reader"
    assert (
        items[2]["url"]
        == "https://www.theverge.com/2024/2/27/24083767/pokemon-legends-z-a-nintendo-switch-2025-launch-date"
    )
    httpserver.check_assertions()
