#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Classify the saved main document without contacting the site again.

Navigation, headers/headers.json and title/title.txt are optional. Run after
background recorders finish so a cleared challenge or redirect is not final.
"""

import argparse
import json
from pathlib import Path

from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    emit_tag_record,
    load_config,
    read_source_navigation,
    write_text_atomic,
)
from abx_plugins.plugins.blocked.detect import detect


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    args, _ = parser.parse_known_args()
    config = load_config()
    if not config.BLOCKED_ENABLED:
        emit_archive_result_record("skipped", "BLOCKED_ENABLED=False")
        return

    root = Path(config.SNAP_DIR or ".").resolve()
    output = root / "blocked" / "blocked.json"
    navigation = read_source_navigation(args.url, root)
    try:
        headers = json.loads((root / "headers/headers.json").read_text())
    except (OSError, ValueError):
        headers = {}
    if not isinstance(headers, dict) or headers.get("url", args.url) != args.url:
        headers = {}
    try:
        title = (root / "title/title.txt").read_text().strip()
    except (OSError, UnicodeError):
        title = ""

    result = detect(args.url, navigation, headers, title)
    if not result:
        # A recapture can replace a previously blocked page with real content.
        output.unlink(missing_ok=True)
        emit_archive_result_record("noresults", "No block detected")
        return

    output.parent.mkdir(exist_ok=True)
    write_text_atomic(output, json.dumps(result, indent=2, ensure_ascii=False))
    emit_tag_record("blocked")
    emit_archive_result_record("succeeded", output.name, output_json=result)


if __name__ == "__main__":
    main()
