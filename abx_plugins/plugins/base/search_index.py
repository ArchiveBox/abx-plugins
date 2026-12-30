"""Shared update declarations for standalone search hooks."""

import sqlite3
from contextlib import closing

from .search_text import should_skip_plugin_dir


def index_job(hook, *, scan, **options):
    # Use the same membership check for explicit and scheduled updates,
    # including user-selected subsets.
    def index_missing(env, batches, execute):
        for ids in batches:
            for pk in scan(env, ids):
                execute(pk)

    return {
        "flag": "--index-only",
        "help": "Index selected snapshots missing from local search indexes",
        "scheduled": True,
        "hook": hook,
        "inputs": lambda name: (
            not should_skip_plugin_dir(name.partition("/")[0])
            and (
                name == "index.jsonl"
                or name.lower().endswith(
                    ("/downloads.json", ".html", ".htm", ".txt", ".md"),
                )
            )
        ),
        "run": index_missing,
        "scan": scan,
        **options,
    }


def missing_sqlite(path, table, column, ids, *, requires=(), condition="1"):
    if not path.is_file():
        return ids

    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for name in (table, *requires):
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name=?",
                (name,),
            ).fetchone():
                return ids
        # Search indexes imported from earlier versions can contain dashed UUIDs.
        from uuid import UUID

        keys = [key for pk in ids for key in (pk, str(UUID(pk)))]
        marks = ",".join("?" for _ in keys)
        found = {
            row[0].replace("-", "")
            for row in db.execute(
                f"SELECT {column} FROM {table} WHERE {column} IN ({marks}) AND ({condition})",
                keys,
            )
        }
    return [pk for pk in ids if pk not in found]
