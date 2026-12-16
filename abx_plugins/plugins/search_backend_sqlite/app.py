"""SQLite FTS5 content results for the ArchiveBox search worker."""

from contextlib import closing
import sqlite3
import time

from .search import CONTENT_SEARCH_SQL, get_db_path


def search_content_ids(query, *, environ, timeout, stop_event=None):
    path = get_db_path(environ)
    if not path.is_file():
        return
    deadline = time.monotonic() + timeout

    def stopped():
        return time.monotonic() >= deadline or (
            stop_event is not None and stop_event.is_set()
        )

    if stopped():
        return
    try:
        with closing(
            sqlite3.connect(
                path.as_uri() + "?mode=ro",
                uri=True,
                timeout=min(5, timeout),
            ),
        ) as connection:
            connection.set_progress_handler(stopped, 1000)
            for row in connection.execute(CONTENT_SEARCH_SQL, (query,)):
                if stopped():
                    return
                yield row[0]
    except sqlite3.OperationalError:
        return
