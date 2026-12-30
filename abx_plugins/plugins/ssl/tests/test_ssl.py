import json
from pathlib import Path
from xml.etree import ElementTree


def test_ssl_icon_title():
    plugin = Path(__file__).resolve().parents[1]
    config = json.loads((plugin / "config.json").read_text())
    icon = ElementTree.parse(plugin / "templates/icon.html").getroot()
    assert icon.attrib["title"] == config["title"] == "SSL"
