# ci-environment: provider-public
"""Print settings and project files published by the designer."""

import json
import os

from abx_plugins.plugins.base.testing import run_hook_and_parse


def test_hueforge_model(
    tmp_path,
    printables_hook,
    printables_url,
    ensure_chrome_test_prereqs,
):
    code, record, err = run_hook_and_parse(
        printables_hook,
        printables_url,
        None,
        cwd=tmp_path,
        env=os.environ | {"SNAP_DIR": str(tmp_path)},
    )
    assert code == 0, err
    assert record and record["status"] == "succeeded", record
    assert record["output_str"] == "printables/printables.ldjson"
    with (tmp_path / record["output_str"]).open() as stream:
        model, *comments = map(json.loads, stream)
    assert model["name"] == "HueForge Moai"
    assert "Onyx Black until layer #5" in model["description"]
    text = (tmp_path / "printables/instructions.txt").read_text()
    assert "Onyx Black until layer #5" in text
    assert "Prusa MINI / MINI+" in text
    assert "Attribution" in model["license"]["name"]
    assert model["gcodes"][0]["layerHeight"] == "0.08"
    assert any(item["name"].endswith(".3mf") for item in model["stls"])
    assert model["otherFiles"][0]["name"] == "moai.zip"
    with (tmp_path / "printables" / model["images"][0]["contentUrl"]).open(
        "rb",
    ) as stream:
        assert stream.read(3) == b"\xff\xd8\xff"
    assert any(comment["images"] and comment["text"] for comment in comments)
    assert any(
        image.get("contentUrl")
        and (tmp_path / "printables" / image["contentUrl"]).stat().st_size
        for comment in comments
        for image in comment["images"]
    )
