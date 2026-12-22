"""Shared update declarations for standalone search hooks."""

import sqlite3
from contextlib import closing


# File inventories can outlive Chrome's temporary session markers.
# Exclude runtime files and search outputs before requesting remote bytes.
SKIP_DIRS = {
    "chrome",
    "search_backend_sqlite",
    "search_backend_sonic",
    "search_backend_ripgrep",
}


def index_job(hook, run, **options):
    return {
        "flag": "--index-only",
        "help": "Index selected snapshots missing from local search indexes",
        "scheduled": True,
        "hook": hook,
        "inputs": lambda name: (
            name.partition("/")[0] not in SKIP_DIRS
            and (
                name == "index.jsonl"
                or name.lower().endswith(
                    ("/downloads.json", ".html", ".htm", ".txt", ".md"),
                )
            )
        ),
        "run": run,
        **options,
    }


def missing_sqlite(path, table, column, ids):
    if not path.is_file():
        return ids

    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name=?",
            (table,),
        ).fetchone():
            return ids
        # Search indexes imported from earlier versions can contain dashed UUIDs.
        from uuid import UUID

        keys = [key for pk in ids for key in (pk, str(UUID(pk)))]
        marks = ",".join("?" for _ in keys)
        found = {
            row[0].replace("-", "")
            for row in db.execute(
                f"SELECT {column} FROM {table} WHERE {column} IN ({marks})",
                keys,
            )
        }
    return [pk for pk in ids if pk not in found]
