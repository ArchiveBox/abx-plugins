"""SQLite FTS5 results for the ArchiveBox search backend."""

from .search import search_content_ids as search_content_ids


def get_update_jobs(host):
    from pathlib import Path
    from abx_plugins.plugins.base.search_index import index_job, missing_sqlite

    def scan(env, ids):
        path = Path(env["DATA_DIR"]) / env["SEARCH_BACKEND_SQLITE_DB"]
        # A lost FTS row can leave its lookup entry behind. Check the
        # document by rowid without scanning or loading archived bodies.
        return missing_sqlite(
            path,
            "search_index_lookup",
            "snapshot_id",
            ids,
            requires=("search_index",),
            condition="EXISTS (SELECT 1 FROM search_index_content WHERE id=document_rowid AND c0=snapshot_id)",
        )

    return (
        index_job(
            "on_Snapshot__99_index_sqlite.py",
            label="Updating SQLite FTS5 index",
            scan=scan,
        ),
    )
