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
    if not re.search("recipe|ingredient", html, re.I):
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
    except (errors.RecipeSchemaNotFound, errors.WebsiteNotImplementedError):
        recipe = {}
    # Related recipes and article teasers can supply a title without a method.
    if not (
        recipe.get("title")
        and recipe.get("ingredients")
        and recipe.get("instructions_list")
    ):
        return emit_archive_result_record("noresults", "No complete recipe")
    # The viewer renders each step and ingredient from the lists.
    recipe.pop("instructions", None)
    recipe.pop("ingredient_groups", None)
    write_text_atomic(
        Path("recipes.json"),
        json.dumps(recipe, ensure_ascii=False, indent=2),
    )
    emit_archive_result_record("succeeded", "recipes.json")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        emit_archive_result_record("failed", str(error))
        raise
