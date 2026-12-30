"""Reader navigation belongs to extracted article HTML."""

from pathlib import Path

from abx_plugins.plugins.articlegrid.previewers import DOCUMENT_PREVIEWERS
from abx_plugins.plugins.base.testing import load_plugin_config


def test_article_reader():
    plugins = Path(__file__).resolve().parents[2]
    article = load_plugin_config(plugins / "readability")
    capture = load_plugin_config(plugins / "dom")
    use_reader = DOCUMENT_PREVIEWERS["article"]
    assert use_reader(article, "text/html")
    assert not use_reader(article, "text/markdown")
    assert not use_reader(capture, "text/html")
