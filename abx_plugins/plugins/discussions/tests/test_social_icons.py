"""Check the actual icon templates used by snapshot previews and the Discussions list."""

from pathlib import Path
from xml.etree import ElementTree

from abx_plugins.plugins.jsonld.cards import sources
from abx_plugins.plugins.discussions.cards import template_context


def test_social_post_icons():
    plugins = Path(__file__).resolve().parents[2]
    context = template_context("icons", {})
    assert (
        "{% plugin_icon name %}"
        in (plugins / "discussions/templates/icons.html").read_text()
    )
    drawings = set()
    for name, config in sources.items():
        if config.get("default_output_path") not in (
            "social-media-posting.jsonld",
            "discussion-forum-posting.jsonld",
            "question.jsonld",
            "scholarly-article.jsonld",
        ):
            continue
        assert name in context["discussion_icons"]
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
