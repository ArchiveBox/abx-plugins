import json
import os
import subprocess
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "on_Snapshot__75_citationgraph.py"
NIST = "https://doi.org/10.6028/jres.126.014"


def capture(snapshot, url, **options):
    result = subprocess.run(
        [str(HOOK), "--url", url, "--depth=2"],
        cwd=snapshot,
        env={**os.environ, "SNAP_DIR": str(snapshot), **options},
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return [
        json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")
    ]


def test_disabled(tmp_path):
    records = capture(tmp_path, NIST, CITATIONGRAPH_ENABLED="false")
    assert [r["status"] for r in records] == ["skipped"]


def test_links_do_not_make_cited_authors_the_page_authors(tmp_path):
    dom = tmp_path / "dom"
    dom.mkdir()
    (dom / "output.html").write_text(f'<a href="{NIST}">NIST</a>')
    output = tmp_path / "citationgraph"
    output.mkdir()
    for name in ("works.json", "urls.jsonl", "citationgraph.json"):
        (output / name).write_text("stale")
    records = capture(tmp_path, "https://www.nist.gov/jres")
    assert [r["status"] for r in records] == ["noresults"]
    assert not list(output.iterdir())


def test_default_capture_without_paper_inputs(tmp_path, httpserver):
    records = capture(tmp_path, httpserver.url_for("/"))
    assert not httpserver.log
    assert [r["status"] for r in records] == ["noresults"]
    assert not (tmp_path / "citationgraph").exists()
    config = json.loads((HOOK.parent / "config.json").read_text())
    assert config.get("x-auto-run", True)
