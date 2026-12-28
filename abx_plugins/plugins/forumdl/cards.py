import json


def forum_records(data, url):
    # Interrupted JSONL captures may end halfway through the final record.
    rows = []
    for line in data.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("type") in ("thread", "post"):
            rows.append(record)
    return rows


def template_context(slot, context):
    if slot == "static_forum":
        from abx_plugins.plugins.base.filesystem import resolve_contained_file
        from pathlib import Path

        key = context["output_path_raw"]
        try:
            with resolve_contained_file(Path(context["output_dir"]), key) as (
                file,
                stat,
            ):
                if stat.st_size <= 8 * 1024 * 1024:
                    return {
                        "thread_records": {
                            key: forum_records(file.read_bytes(), context["url"]),
                        },
                    }
        except (ValueError, OSError):
            pass
    return {}
