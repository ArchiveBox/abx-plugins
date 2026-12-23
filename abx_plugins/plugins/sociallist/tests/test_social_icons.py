"""Check the actual icon templates used by snapshot previews and the Social Media list."""

from pathlib import Path
from xml.etree import ElementTree

from abx_plugins.plugins.sociallist.presentation import snapshot_preview_metadata


def test_social_post_icons():
    plugins = Path(__file__).resolve().parents[2]
    view = (
        plugins / "sociallist/templates/snapshot_list/sociallist/index.html"
    ).read_text()
    drawings = set()
    for path in snapshot_preview_metadata:
        name = path.split("/")[0]
        if path != f"{name}/{name}.json":
            continue
        assert f'{{% plugin_icon "{name}" %}}' in view
        wrapper = ElementTree.fromstring(
            (plugins / name / "templates/icon.html").read_text(),
        )
        assert f"abx-output-icon--{name}" in wrapper.get("class", "").split()
        svg = wrapper.find("{*}svg")
        assert svg is not None and svg.find(".//{*}text") is None, name
        # Compare drawings without their label or color. A repeated speech
        # bubble with a different initial isn't a provider-specific icon.
        artwork = tuple(
            shape.get("d") or shape.get("href")
            for shape in svg.iter()
            if shape.get("d") or shape.get("href")
        )
        assert artwork and artwork not in drawings, name
        drawings.add(artwork)
    assert drawings
