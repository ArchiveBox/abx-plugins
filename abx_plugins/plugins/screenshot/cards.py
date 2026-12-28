"""Choose the cover for older results without JSON-LD or with multiple tiles."""

import re


def get_screenshot_filenames(plugin_name, output_name=None):
    # An extension's viewport can be scrolled partway down the page.
    # Prefer its first tile, but preserve explicit custom output filenames.
    if plugin_name == "screenshot":
        covers = ("screenshot.png", "screenshot.jpg", "screenshot-1.png")
    else:
        covers = ("screenshot-1.png", "screenshot.png", "screenshot.jpg")
    if (
        output_name
        and output_name not in covers
        and not re.fullmatch(r"screenshot-[0-9]+[.]png", output_name)
    ):
        return ()
    return covers
