"""SQLite FTS5 results for the ArchiveBox search backend."""

from .search import search_content_ids as search_content_ids


def get_update_jobs(host):
    from pathlib import Path
    from abx_plugins.plugins.base.search_index import index_job, missing_sqlite

    def run(env, batches, execute):
        path = Path(env["DATA_DIR"]) / env["SEARCH_BACKEND_SQLITE_DB"]
        for ids in batches:
            for pk in missing_sqlite(path, "search_index_lookup", "snapshot_id", ids):
                execute(pk)

    return (index_job("on_Snapshot__99_index_sqlite.py", run),)
