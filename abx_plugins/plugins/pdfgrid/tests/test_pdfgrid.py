"""The PDF viewer requests per-document previews alongside its papers."""

from pathlib import Path

from abx_plugins.plugins.pdfgrid.viewers import VIEWERS


def test_pdfgrid_documents():
    plugin = Path(__file__).resolve().parents[1]
    template = (plugin / "templates/viewers/pdfgrid.html").read_text()
    assert VIEWERS["pdfgrid"]["query"] == "filetype:paper"
    assert 'snapshot_files page filetype="paper"' in template
    assert 'related="pdftoppm,"|add:sources' in template
    assert 'data-path="{{ paper.path }}"' in template
    assert "regroup papers by snapshot" in template
