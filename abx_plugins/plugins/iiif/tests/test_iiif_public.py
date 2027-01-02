# ci-environment: provider-public
"""Archive an entire public-domain Wellcome Collection volume."""

import json
import os

from abx_plugins.plugins.base.testing import (
    parse_jsonl_records,
    run_hook,
    start_process_and_wait_for_ready,
)


def test_wellcome_manifest(iiif_hook, manifest_url, tmp_path):
    code, stdout, stderr = run_hook(
        iiif_hook,
        manifest_url,
        None,
        tmp_path,
        {**os.environ, "SNAP_DIR": str(tmp_path)},
        timeout=120,
    )
    assert code == 0, stderr
    ready, result = parse_jsonl_records(stdout)
    assert (ready["type"], ready["status"]) == ("Process", "ready")
    assert (result["type"], result["status"], result["output_str"]) == (
        "ArchiveResult",
        "succeeded",
        "iiif/manifest.json",
    )
    folder = tmp_path / "iiif"
    assert result["output_json"]["@graph"][0]["contentUrl"] == "preview.jpg"
    assert (folder / "preview.jpg").stat().st_size > 1000
    manifest = json.loads((folder / "manifest.json").read_bytes())
    assert manifest["id"] == manifest_url
    with (folder / "pages.ldjson").open() as stream:
        pages = [json.loads(line) for line in stream]
    assert len(pages) == 4
    assert [p["id"] for p in pages] == [c["id"] for c in manifest["items"]]
    for page in pages:
        with (folder / page["image"]).open("rb") as image:
            assert image.read(3) == b"\xff\xd8\xff"
        assert "/full/full/" in page["url"]
    first = pages[0]
    assert "VACCINATION" in (folder / first["text"]).read_text().upper()
    assert (folder / first["ocr"]).stat().st_size > 100
    assert (
        json.loads((folder / first["annotations"][0]).read_bytes())["type"]
        == "AnnotationPage"
    )
    with (folder / "output.pdf").open("rb") as stream:
        assert stream.read(5) == b"%PDF-"
        stream.seek(-10, 2)
        assert stream.read().rstrip().endswith(b"%%EOF")


def test_wellcome_presentation_2(iiif_hook, tmp_path):
    url = "https://iiif.wellcomecollection.org/presentation/v2/b32181577"
    proc = start_process_and_wait_for_ready(
        [str(iiif_hook), f"--url={url}"],
        cwd=tmp_path,
        env={**os.environ, "SNAP_DIR": str(tmp_path)},
    )
    # Cleanup may arrive immediately after readiness. This must leave an
    # entire volume and exactly one terminal result, even with API v2.
    proc.terminate()
    stdout, stderr = proc.communicate(timeout=120)
    assert proc.returncode == 0, stderr
    (result,) = parse_jsonl_records(stdout)
    assert result["status"] == "succeeded"
    folder = tmp_path / "iiif"
    manifest = json.loads((folder / "manifest.json").read_bytes())
    assert manifest["@id"] == url
    with (folder / "pages.ldjson").open() as stream:
        pages = [json.loads(line) for line in stream]
    assert len(pages) == 4
    assert [p["id"] for p in pages] == [
        c["@id"] for c in manifest["sequences"][0]["canvases"]
    ]
    assert "VACCINATION" in (folder / pages[0]["text"]).read_text().upper()
