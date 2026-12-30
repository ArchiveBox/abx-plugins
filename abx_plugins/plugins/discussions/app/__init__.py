import json
from pathlib import Path

MEDIA_FOLDER = {
    "name": "💬 Discussions",
    "position": 6,
    "rules": {"viewer": "discussions"},
}


# The folder and previewer should recognize exactly the same saved documents.
paths = json.loads((Path(__file__).parents[1] / "config.json").read_bytes())[
    "previewers"
]["discussions"]


def discussion_results(results, role_names):
    return results.filter(status="succeeded", output_files__has_any_keys=paths)


FILETYPES = {"discussions": {"filter": discussion_results}}
