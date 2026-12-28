import json
from pathlib import Path

# The folder and previewer should recognize exactly the same saved documents.
paths = json.loads(Path(__file__).with_name("config.json").read_bytes())["previewers"][
    "discussions"
]
VIEWERS = {
    "discussions": {
        "title": "Discussions",
        "query": " OR ".join(
            f"archiveresult__output_files__has_key:{path}" for path in paths
        ),
    },
}
