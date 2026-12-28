#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Extract a recipe from saved HTML without fetching the page again."""

import json
import os
import re
from importlib import import_module
from pathlib import Path

import rich_click as click

from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    find_article_html_source,
    is_non_html_document,
    load_config,
    read_article_html,
    write_text_atomic,
)


def recipe_output(recipe, source):
    """Reuse an identical saved Recipe, retaining site-specific scraper improvements."""
    # This is a replay card. The source URL, image and full provenance
    # already live in the snapshot, so retain only fields the card uses.
    result = {
        key: recipe[key]
        for key in (
            "title",
            "description",
            "author",
            "site_name",
            "prep_time",
            "cook_time",
            "total_time",
            "yields",
            "ingredients",
            "instructions_list",
        )
        if recipe.get(key)
    }
    # A site scraper may correct, split or reorder steps. Only reference the
    # archived graph when replay will produce exactly the same checklist.
    try:
        if source.is_symlink() or source.stat().st_size > 8 * 1024 * 1024:
            return result
        blocks = json.loads(source.read_bytes())
    except (OSError, ValueError, RecursionError):
        return result
    if not isinstance(blocks, list):
        return result
    for index, node in enumerate(blocks):
        if not isinstance(node, dict) or node.get("@type") != "Recipe":
            continue
        steps = node.get("recipeInstructions")
        if (
            node.get("name") != result["title"]
            or node.get("recipeIngredient") != result["ingredients"]
            or not isinstance(steps, list)
            or [step.get("text") if isinstance(step, dict) else step for step in steps]
            != result["instructions_list"]
        ):
            continue
        result["isBasedOn"] = f"../jsonld/graph.jsonld#/{index}"
        for key in ("title", "ingredients", "instructions_list"):
            del result[key]
        if node.get("description") == result.get("description"):
            result.pop("description", None)
        break
    return result


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True)
def main(url: str):
    config = load_config()
    if not config.RECIPES_ENABLED:
        return emit_archive_result_record("skipped", "RECIPES_ENABLED=False")
    output = Path(config.SNAP_DIR or ".").resolve() / "recipes"
    output.mkdir(parents=True, exist_ok=True)
    os.chdir(output)
    source = find_article_html_source(url)
    if not source or is_non_html_document():
        return emit_archive_result_record("noresults", "No saved recipe page")
    html, _ = read_article_html(source)
    # Most snapshots are unrelated. Avoid loading hundreds of site scrapers
    # unless the page contains recipe markup or an ingredient list.
    if not re.search(
        r"""["']@type["']\s*:\s*(?:\[[^\]]{0,256})?["'](?:https?://schema\.org/)?Recipe["']"""
        r"""|schema\.org/Recipe\b"""
        r"""|\b(?:id|class|itemprop|data-testid)\s*=\s*["'][^"']*ingredient""",
        html,
        re.I,
    ):
        return emit_archive_result_record("noresults", "No recipe markup")

    # abxpkg installs the parser in its own uv environment at hook launch.
    scraper = import_module("recipe_scrapers")
    errors = import_module("recipe_scrapers._exceptions")
    try:
        recipe = scraper.scrape_html(
            html,
            org_url=url,
            online=False,
            supported_only=False,
        ).to_json()
    # Unrecognized sites can mention recipes without publishing a Recipe.
    # The generic scraper reports this separately from site-specific parsers.
    except (
        errors.NoSchemaFoundInWildMode,
        errors.RecipeSchemaNotFound,
        errors.WebsiteNotImplementedError,
    ):
        recipe = {}
    # Related recipes and article teasers can supply a title without a method.
    if not (
        recipe.get("title")
        and recipe.get("ingredients")
        and recipe.get("instructions_list")
    ):
        return emit_archive_result_record("noresults", "No complete recipe")
    # The native viewer can reuse a pointer, but independent readers need
    # a complete recipe even if no embedded page graph was captured.
    document = {
        "@context": "https://schema.org",
        "@type": "Recipe",
        "url": url,
        "name": recipe["title"],
        "recipeIngredient": recipe["ingredients"],
        "recipeInstructions": [
            {"@type": "HowToStep", "text": text} for text in recipe["instructions_list"]
        ],
    }
    for key, field in (
        ("description", "description"),
        ("image", "image"),
        ("yields", "recipeYield"),
        ("prep_time", "prepTime"),
        ("cook_time", "cookTime"),
        ("total_time", "totalTime"),
    ):
        if value := recipe.get(key):
            if key.endswith("_time"):
                if not isinstance(value, int):
                    continue
                value = f"PT{value}M"
            document[field] = value
    if recipe.get("author"):
        document["author"] = {"@type": "Person", "name": recipe["author"]}
    write_text_atomic(Path("recipe.jsonld"), json.dumps(document, ensure_ascii=False))
    recipe = recipe_output(recipe, output.parent / "jsonld/graph.jsonld")
    write_text_atomic(
        Path("recipes.json"),
        json.dumps(recipe, ensure_ascii=False, indent=2),
    )
    emit_archive_result_record("succeeded", "recipes/recipes.json")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        emit_archive_result_record("failed", str(error))
        raise
