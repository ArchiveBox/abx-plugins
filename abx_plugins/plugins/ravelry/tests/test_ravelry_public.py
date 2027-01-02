# ci-environment: provider-public
"""Check a Ravelry PDF and a pattern hosted on a designer's site."""

import json

from abx_plugins.plugins.base.testing import run_hook_and_parse
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session


def capture_pattern(tmp_path, ravelry_hook, url):
    with chrome_session(tmp_path, test_url=url, timeout=60) as (_, _, chrome, env):
        code, result, stderr = run_hook_and_parse(
            ravelry_hook,
            url,
            None,
            cwd=chrome.parent,
            env=env,
            timeout=90,
        )
        assert code == 0, stderr
        assert result and result["status"] == "succeeded", (result, stderr)
        output = chrome.parent / "ravelry"
        with (output / "ravelry.ldjson").open() as stream:
            pattern = json.loads(next(stream))
        assert pattern["image"]
        for image in pattern["image"]:
            assert (output / image).stat().st_size > 1024
        return output, pattern


def test_free_download(tmp_path, ensure_chrome_test_prereqs, ravelry_hook, ravelry_url):
    output, pattern = capture_pattern(tmp_path, ravelry_hook, ravelry_url)
    assert pattern["author"]["name"] == "tincanknits"
    assert "Mittens" in pattern["name"]
    with (output / pattern["encoding"][0]["contentUrl"]).open("rb") as pdf:
        assert pdf.read(5) == b"%PDF-"


def test_designer_site(tmp_path, ensure_chrome_test_prereqs, ravelry_hook):
    output, pattern = capture_pattern(
        tmp_path,
        ravelry_hook,
        "https://www.ravelry.com/patterns/library/knit-scarf-3",
    )
    assert pattern["author"]["name"] == "Sarah Stearns"
    assert "6.5 mm" in pattern["tool"]
    assert "450 yards" in pattern["supply"]
    assert "Cast on" in (output / "pattern.txt").read_text()
