import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from abxbus import EventBus
from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent, BinaryService

from abx_plugins.plugins.base.testing import get_hydrated_required_binary
from abx_plugins.plugins.search_backend_word2vec import search
from abx_plugins.plugins.search_backend_word2vec.app import (
    get_update_jobs,
    search_scope_sqlite,
)


def test_sqlite_scope_ranks_only_matching_embeddings(tmp_path):
    # The host calls the indexer directly, outside the hook's abxpkg shebang.
    env = {
        **os.environ,
        "ABXPKG_LIB_DIR": os.environ.get("ABXPKG_LIB_DIR") or str(tmp_path / "lib"),
        "DATA_DIR": str(tmp_path),
        "SEARCH_BACKEND_WORD2VEC_ENABLED": "true",
        "SEARCH_BACKEND_WORD2VEC_MODEL": "BrowserVec built-in",
    }

    async def prepare():
        # A restored runner skips its install script, so Node must be an
        # explicit dependency. Prepare both using the host's normal cache.
        bus = EventBus()
        BinaryService(bus, lib_dir=Path(env["ABXPKG_LIB_DIR"]), base_env=env)
        try:
            for name in ("node", "archivebox-word2vec-runtime"):
                spec = get_hydrated_required_binary(search.PLUGIN_DIR, name, env)
                request = await bus.emit(BinaryRequestEvent(**spec)).now()
                assert await bus.find(
                    BinaryEvent,
                    child_of=request,
                    past=True,
                    future=False,
                )
        finally:
            await bus.wait_until_idle()
            await bus.destroy(clear=False)

    asyncio.run(prepare())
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
            "\nprint(json.dumps(rank(sys.argv[2], sys.argv[3:], 1)))"
            # A validated request should never start provider discovery.
            "\nassert 'abxpkg.binary' not in sys.modules",
            json.dumps(texts),
            query,
            good,
            other,
        ],
        env=env,
        check=True,
        stdout=subprocess.PIPE,
    )
    (job,) = get_update_jobs(None)
    missing = uuid4().hex
    assert job["scan"](env, [good, other, missing, outside]) == [missing]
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
