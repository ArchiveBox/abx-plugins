#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Plugin-owned semantic index, using the standard scoped search command."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from uuid import UUID

from abx_plugins.plugins.base.search_candidates import (
    Candidate,
    Evidence,
    SearchBudget,
    SearchTerm,
)
from abx_plugins.plugins.base.search_command import run_search_command
from abx_plugins.plugins.base.utils import (
    _provider_names,
    get_hydrated_required_binary,
    load_required_binary,
)

PLUGIN_DIR = Path(__file__).resolve().parent
MATCH_THRESHOLD = 0.35


class RuntimeUnavailable(Exception):
    """Local model or runtime unavailable, busy or over request budget."""


def enabled(environ=os.environ) -> bool:
    return environ.get("SEARCH_BACKEND_WORD2VEC_ENABLED", "").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def model_selection(environ=os.environ) -> tuple[str, str]:
    preset = environ.get("SEARCH_BACKEND_WORD2VEC_MODEL", "MiniLM")
    if preset == "MiniLM":
        return "minilm", ""
    if preset == "BrowserVec built-in":
        return "browservec", ""
    if preset == "Custom Hugging Face":
        model = environ.get("SEARCH_BACKEND_WORD2VEC_HUGGINGFACE_MODEL", "").strip()
        if re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}",
            model,
        ):
            return "huggingface", model
    raise RuntimeUnavailable(
        "Choose a model and provide a public owner/model ID for Custom Hugging Face.",
    )


def index_root(environ=os.environ) -> Path:
    return Path(environ.get("DATA_DIR") or ".").resolve() / "search_backend_word2vec"


def index_dir(environ=os.environ) -> Path:
    preset, model_id = model_selection(environ)
    key = hashlib.sha256(model_id.encode()).hexdigest() if model_id else preset
    return index_root(environ) / key


def binary_path(name: str, environ=os.environ) -> Path:
    # Search can run in the host process without a hook's projected PATH.
    # A lookup must never install dependencies while serving a query.
    started = time.monotonic()
    phase = "cache validation"
    try:
        from abxpkg.config import _load_cached_request_projection

        # BinaryService already verified these requests at install time.
        # Validate the exact manifest, environment and file fingerprints
        # before importing providers or running version probes in a new host.
        record = get_hydrated_required_binary(
            name,
            PLUGIN_DIR / "config.json",
            environ=environ,
        )
        lib = environ.get("ABXPKG_LIB_DIR")
        if lib and not environ.get("ABXPKG_NO_CACHE") and not record.get("no_cache"):
            cached = _load_cached_request_projection(
                lib,
                record,
                _provider_names(record.get("binproviders")),
                base_env=environ,
            )
            if cached:
                return Path(cached[2])
        phase = "provider lookup"
        binary = load_required_binary(record, environ=environ, install=False)
        return Path(binary.loaded_abspath)
    except Exception as exc:
        raise RuntimeUnavailable(f"Cannot load {name}: {exc}") from exc
    finally:
        elapsed = time.monotonic() - started
        if elapsed > 1:
            logging.getLogger(__name__).warning(
                "Word2Vec %s %s took %.3fs",
                name,
                phase,
                elapsed,
            )


def model_root(environ=os.environ, *, install=False) -> Path:
    preset, model = model_selection(environ)
    if preset == "browservec":
        return PLUGIN_DIR
    if preset == "minilm":
        weights = binary_path("word2vec-weights", environ)
    else:
        # Only an explicitly selected custom model needs another copy of
        # the weights. Keep it separate from the shared, pinned MiniLM model.
        root = index_dir(environ) / "runtime"
        weights = root / "model/onnx/model_quantized.onnx"
        if install and not weights.is_file():
            record = get_hydrated_required_binary(
                "word2vec-weights",
                PLUGIN_DIR / "config.json",
                environ=environ,
            )
            record["name"] = "word2vec-weights"
            bash = record["overrides"]["bash"]
            bash.pop("version")
            bash.update(
                install_root=str(root),
                bin_dir=str(weights.parent),
                abspath=str(weights),
                install_args=[model],
                install=bash["install"] + " " + shlex.quote(model),
            )
            try:
                load_required_binary(record, environ=environ, install=True)
            except Exception as exc:
                raise RuntimeUnavailable(f"Cannot install {model}: {exc}") from exc
    if not weights.is_file():
        raise RuntimeUnavailable("Missing Word2Vec weights")
    return weights.parents[2]


def dimension(runtime: Path, environ=os.environ) -> int:
    if model_selection(environ)[0] == "browservec":
        return 384
    value = json.loads((runtime / "model/config.json").read_text())["hidden_size"]
    if type(value) is not int or not 1 <= value <= 4096:
        raise RuntimeUnavailable("Unsupported embedding dimension")
    return value


def _runtime_paths(environ, *, install=False) -> tuple[Path, Path, Path]:
    return (
        model_root(environ, install=install),
        binary_path("archivebox-word2vec-runtime", environ),
        binary_path("node", environ),
    )


def invoke(payload, budget: float, *, environ=os.environ, paths=None):
    if budget <= 0:
        raise RuntimeUnavailable
    deadline = time.monotonic() + budget
    try:
        # Bound concurrency per collection rather than keeping a resident model.
        with (index_root(environ) / "runtime.lock").open("a+b") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if deadline <= time.monotonic():
                        raise RuntimeUnavailable from None
                    time.sleep(min(0.025, max(0.0, deadline - time.monotonic())))
            runtime, runner, node = paths or _runtime_paths(environ)
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise RuntimeUnavailable
            payload.update(
                preset=model_selection(environ)[0],
                dimension=dimension(runtime, environ),
            )
            result = subprocess.run(
                [
                    node,
                    runner,
                    str(runtime),
                ],
                input=json.dumps(payload),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=timeout,
            )
            return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        raise RuntimeUnavailable from None


def index_id(value: str) -> str:
    try:
        return UUID(value).hex
    except ValueError:
        return value


def index_text(snapshot_id: str, text: str) -> None:
    if not enabled():
        raise RuntimeUnavailable("Enable Word2Vec Search before indexing")
    # A host indexer can start without the hook's resolved binaries. Do cold
    # provider discovery alongside model setup, before taking the collection
    # lock or starting the embedding budget. Queries keep their full deadline.
    paths = _runtime_paths(os.environ, install=True)
    runtime, _, _ = paths
    directory = index_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    vector = base64.b64decode(
        invoke({"operation": "embed", "texts": [text[:4096]]}, 8.0, paths=paths),
    )
    if len(vector) != dimension(runtime) * 4:
        raise RuntimeUnavailable
    with closing(sqlite3.connect(directory / "index.sqlite3", timeout=2)) as conn, conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS embeddings (id TEXT PRIMARY KEY, vector BLOB NOT NULL)",
        )
        conn.execute(
            "INSERT OR REPLACE INTO embeddings VALUES (?,?)",
            (index_id(snapshot_id), vector),
        )


def search_candidates(
    candidates: list[Candidate],
    terms: list[SearchTerm],
    budget: SearchBudget,
):
    if not enabled() or not candidates or not terms:
        return
    path = index_dir() / "index.sqlite3"
    if not path.is_file():
        return
    aliases = {index_id(item.id): item.id for item in candidates}
    records = {}
    try:
        vector_bytes = dimension(model_root()) * 4
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0),
        ) as conn:
            slots = ",".join("?" for _ in aliases)
            for ident, vector in conn.execute(
                f"SELECT id, vector FROM embeddings WHERE id IN ({slots})",
                tuple(aliases),
            ):
                if (
                    len(vector) == vector_bytes
                    and budget.take("bytes", vector_bytes) == vector_bytes
                ):
                    records[aliases[ident]] = base64.b64encode(vector).decode("ascii")
        if not records:
            return
        evidence = {ident: Evidence(ident) for ident in records}
        response = invoke(
            {
                "operation": "rank",
                "texts": [term.value for term in terms],
                "records": list(records.items()),
            },
            budget.remaining(),
        )
        for term, hits in zip(terms, response, strict=True):
            for hit in hits:
                target = evidence.get(hit["id"])
                score = float(hit["score"])
                if target is not None and math.isfinite(score):
                    score = max(0.0, min(1.0, score))
                    target.matches[term.key] = score >= MATCH_THRESHOLD
                    target.scores[term.key] = score
        yield from evidence.values()
    except (sqlite3.Error, RuntimeUnavailable):
        return


def rank(query: str, ids: list[str] | None, limit: int = 256):
    """Rank vetted scope IDs in a single bounded model invocation."""
    if not enabled() or not query.strip() or ids == []:
        return []
    path = index_dir() / "index.sqlite3"
    if not path.is_file():
        return []
    return invoke(
        {
            "operation": "scan",
            "database": str(path),
            "ids": ids,
            "texts": [query[:4096]],
            "limit": max(1, min(1024, limit)),
        },
        8.0,
    )


def search(query: str, _mode: str):
    """Standalone backend selection uses the same bounded ranker."""
    try:
        for hit in rank(query, None):
            score = float(hit["score"])
            if math.isfinite(score) and score >= MATCH_THRESHOLD:
                yield hit["id"]
    except RuntimeUnavailable:
        return


def scoped_rank_command() -> int:
    # Exact IDs from the host's already authorized, filtered queryset, not a browser assertion.
    raw = sys.stdin.buffer.readline(5 * 1024 * 1024 + 1)
    if len(raw) > 5 * 1024 * 1024:
        raise ValueError("Scoped search request exceeds 5 MiB")
    request = json.loads(raw)
    ids, query = request["ids"], request["query"]
    if (
        not isinstance(ids, list)
        or len(ids) > 65_536
        or any(not isinstance(item, str) or not 0 < len(item) <= 128 for item in ids)
    ):
        raise ValueError("Expected at most 65,536 snapshot IDs")
    if not isinstance(query, str) or not 0 < len(query) <= 4096:
        raise ValueError("Expected a non-empty search operand")
    allowed = set(ids)
    for hit in rank(query, ids, int(request.get("limit", 256))):
        ident, score = hit["id"], float(hit["score"])
        if ident in allowed and math.isfinite(score) and score >= MATCH_THRESHOLD:
            print(json.dumps({"id": ident, "score": min(1.0, score)}), flush=True)
    return 0


def flush(snapshot_ids: Iterable[str]) -> None:
    ids = tuple(dict.fromkeys(map(index_id, snapshot_ids)))
    if not ids:
        return
    for path in index_root().glob("*/index.sqlite3"):
        with closing(sqlite3.connect(path, timeout=2)) as conn, conn:
            conn.executemany(
                "DELETE FROM embeddings WHERE id=?",
                ((item,) for item in ids),
            )


if __name__ == "__main__":
    if sys.argv[1:] == ["search_scope"]:
        raise SystemExit(scoped_rank_command())
    raise SystemExit(
        run_search_command(search, flush, search_candidates=search_candidates),
    )
