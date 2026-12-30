"""Rank authorized embeddings on the host's isolated SQLite reader."""

import base64
import math
import sys
from array import array

from .search import MATCH_THRESHOLD, enabled, index_dir, invoke


def search_scope_sqlite(query, *, connection, sql, params, environ, timeout, limit):
    path = index_dir(environ) / "index.sqlite3"
    if not enabled(environ) or not path.is_file():
        return

    # Use the same model and cosine metric as the standalone ranker. Only
    # the query vector crosses the process boundary, once per search.
    def floats(data):
        if sys.byteorder == "little":
            return memoryview(data).cast("f")
        values = array("f", data)
        values.byteswap()
        return values

    vector = floats(
        base64.b64decode(
            invoke(
                {"operation": "embed", "texts": [query[:4096]]},
                timeout,
                environ=environ,
            ),
        ),
    )
    norm = math.hypot(*vector)
    if not norm:
        return

    def cosine(blob):
        if not isinstance(blob, bytes) or len(blob) != 4 * len(vector):
            return None
        values = floats(blob)
        length = math.sqrt(math.sumprod(values, values))
        if length:
            score = math.sumprod(vector, values) / (length * norm)
            if math.isfinite(score):
                return min(1.0, score)
        return None

    # The host compiles the complete scope, including permissions, and
    # binds its parameters independently. Applying LIMIT before this join
    # could let unrelated matches displace every result in a small folder.
    connection.execute("ATTACH DATABASE ? AS word2vec", (path.as_uri() + "?mode=ro",))
    connection.create_function("word2vec_cosine", 1, cosine, deterministic=True)
    rows = connection.execute(
        f"SELECT id, word2vec_cosine(vector) AS score FROM word2vec.embeddings WHERE id IN ({sql}) ORDER BY score DESC, id LIMIT ?",
        (*params, limit),
    )
    for pk, score in rows:
        if score is None or score < MATCH_THRESHOLD:
            break
        yield {"id": pk, "score": score}


def get_update_jobs(host):
    from abx_plugins.plugins.base.search_index import index_job, missing_sqlite

    def scan(env, ids):
        path = index_dir(env) / "index.sqlite3"
        return missing_sqlite(path, "embeddings", "id", ids)

    return (
        index_job(
            "on_Snapshot__99_index_word2vec.py",
            label="Updating Word2Vec index",
            scan=scan,
        ),
    )
