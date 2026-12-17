import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from uuid import uuid4

from abx_plugins.plugins.base.testing import install_required_binary_from_config
from abx_plugins.plugins.search_backend_word2vec import search
from abx_plugins.plugins.search_backend_word2vec.scope import search_scope_sqlite


def test_sqlite_scope_ranks_only_matching_embeddings(tmp_path):
    # Calling the indexer directly skips the host's normal binary setup.
    # Use the plugin manifest even on runners without pnpm on PATH.
    node = install_required_binary_from_config(search.PLUGIN_DIR, "node")
    pnpm = install_required_binary_from_config(search.PLUGIN_DIR, "pnpm")
    env = {
        "NODE_BINARY": str(node.abspath),
        "PNPM_BINARY": str(pnpm.abspath),
        "DATA_DIR": str(tmp_path),
        "SEARCH_BACKEND_WORD2VEC_ENABLED": "true",
        "SEARCH_BACKEND_WORD2VEC_MODEL": "BrowserVec built-in",
    }
    # Exercise the installed browservec runtime and indexer through their
    # normal environment, without changing the test runner's configuration.
    good, other, outside = (uuid4().hex for _ in range(3))
    query = "Web archiving with ArchiveBox"
    texts = {
        good: query + " and WARC files",
        other: "Installing a Python package",
        outside: query,
    }
    baseline = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json,sys; from abx_plugins.plugins.search_backend_word2vec.search import index_text, rank"
            "\nfor key, text in json.loads(sys.argv[1]).items(): index_text(key, text)"
            "\nprint(json.dumps(rank(sys.argv[2], sys.argv[3:], 1)))",
            json.dumps(texts),
            query,
            good,
            other,
        ],
        env={**os.environ, **env},
        check=True,
        stdout=subprocess.PIPE,
    )
    with closing(sqlite3.connect(":memory:", uri=True)) as db:
        db.execute("CREATE TABLE articles (id TEXT PRIMARY KEY, folder TEXT)")
        db.executemany(
            "INSERT INTO articles VALUES (?,?)",
            [(good, "archive"), (other, "archive"), (outside, "outside")],
        )
        db.execute("PRAGMA query_only=ON")
        hits = list(
            search_scope_sqlite(
                query,
                environ=env,
                timeout=8,
                limit=1,
                connection=db,
                sql="SELECT id FROM articles WHERE folder = ?",
                params=("archive",),
            ),
        )
        assert [row["id"] for row in hits] == [good]
        assert search.MATCH_THRESHOLD <= hits[0]["score"] <= 1
        assert abs(hits[0]["score"] - json.loads(baseline.stdout)[0]["score"]) < 1e-5
