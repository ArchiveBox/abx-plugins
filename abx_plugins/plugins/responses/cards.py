from pathlib import PurePosixPath
from typing import Any


def static_preview_files(*, files, **kwargs):
    """Only the response index and LiteParse documents affect tile ordering."""
    yield "responses/index.jsonl"
    for name in files:
        if name.startswith("liteparse/") and name.lower().endswith(
            (".json", ".txt", ".md"),
        ):
            yield name


def extra_snapshot_output_cards(outputs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build the Responses HTML card alongside the plugin's media gallery."""
    for output in outputs:
        if output["name"] != "responses":
            continue
        path = str(output.get("path") or "")
        if not path.startswith("responses/") or ".." in PurePosixPath(path).parts:
            continue
        files = output.get("output_files", {})
        info = files.get(path) or files.get(path.removeprefix("responses/")) or {}
        mime = str(info.get("mimetype") or "").split(";")[0].lower()
        if not info or info.get("size", 0) <= 0:
            continue
        if mime not in {"text/html", "application/xhtml+xml"} and PurePosixPath(
            path,
        ).suffix.lower() not in {".html", ".htm"}:
            continue
        return [
            {
                "name": "responses_html",
                "path": path,
                "folder_path": "responses",
                "ts": output.get("ts"),
                "size": 0,
                "result": None,
                "direct_preview_path": f"{path}?card=responses_html",
                "output_group": "html",
                "output_order": 1000,
            },
        ]
    return []
