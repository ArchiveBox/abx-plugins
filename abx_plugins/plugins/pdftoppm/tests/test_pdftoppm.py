"""Render only the documents published in a provider export."""

import os
import subprocess
from pathlib import Path

from abx_plugins.plugins.base.testing import (
    install_required_binary_from_config,
    parse_jsonl_output,
)
from abx_plugins.plugins.base.unpack_downloads import unpack_downloads


def test_published_pdf(tmp_path):
    plugin = Path(__file__).resolve().parents[1]
    source = plugin.parent / "papersdl/tests/fixtures/correction.pdf"
    renderer = install_required_binary_from_config(plugin, "pdftoppm")
    assert renderer and renderer.loaded_abspath
    provider = tmp_path / "iwork"
    transport = tmp_path / source.name
    transport.write_bytes(source.read_bytes())
    unpack_downloads(
        provider,
        {
            "title": source.stem,
            "downloads": [
                {"filePath": str(transport), "suggestedFilename": source.name},
            ],
        },
    )
    (provider / "files/duplicate.pdf").write_bytes(source.read_bytes())
    result = subprocess.run(
        [str(next(plugin.glob("on_Snapshot__*.py"))), "--url", source.as_uri()],
        env=os.environ | {"SNAP_DIR": str(tmp_path)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "succeeded"
    target = tmp_path / "pdftoppm/iwork/files/correction.pdf.png"
    assert tmp_path / record["output_str"] == target
    assert target.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert list(target.parent.iterdir()) == [target]
