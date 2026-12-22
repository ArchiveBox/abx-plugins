import base64
import fcntl
import hashlib
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import install_required_binary_from_config
from abx_plugins.plugins.search_backend_word2vec import search as backend
from abx_plugins.plugins.search_backend_word2vec.setup_runtime import MODEL_SHA256


@pytest.fixture(scope="module")
def installed(tmp_path_factory):
    lib = os.environ.get("ABXPKG_LIB_DIR") or str(tmp_path_factory.mktemp("lib"))
    env = {**os.environ, "ABXPKG_LIB_DIR": lib}
    # Both artifacts must resolve independently through the plugin manifest.
    for name in ("word2vec-weights", "archivebox-word2vec-runtime"):
        binary = install_required_binary_from_config(backend.PLUGIN_DIR, name, env)
        assert binary.loaded_binprovider.name == "bash"
        assert Path(binary.loaded_abspath).is_relative_to(Path(lib) / "bash")
    return lib


@pytest.fixture()
def native(installed, tmp_path):
    env = {
        "ABXPKG_LIB_DIR": installed,
        "DATA_DIR": str(tmp_path),
        "SEARCH_BACKEND_WORD2VEC_ENABLED": "true",
        "SEARCH_BACKEND_WORD2VEC_MODEL": "MiniLM",
    }
    previous = {key: os.environ.get(key) for key in env}
    os.environ.update(env)
    try:
        yield tmp_path
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_installed_weights_and_packages(native):
    weights = backend.binary_path("word2vec-weights")
    runner = backend.binary_path("archivebox-word2vec-runtime")
    assert weights.name == "model_quantized.onnx"
    assert runner.name == "runner.mjs"
    assert (runner.parent / "node_modules/browservec").is_dir()
    assert (runner.parent / "node_modules/@huggingface/transformers").is_dir()
    for path, expected in MODEL_SHA256.items():
        with (weights.parents[1] / path).open("rb") as file:
            assert hashlib.file_digest(file, "sha256").hexdigest() == expected
    assert not list(native.iterdir())


def test_scoped_model_persists_ranks_and_flushes(native):
    related = "000000ee-0202-4242-8000-000000000001"
    unrelated = "unrelated"
    outside = "outside"
    backend.index_text(related, "A physician treats an illness with medication.")
    backend.index_text(unrelated, "A mountain bike rolled downhill.")
    backend.index_text(outside, "The doctor prescribed medicine for a disease.")
    query = "The doctor prescribed medicine for a disease."
    scope = [unrelated, related.replace("-", ""), "not-indexed"]

    cmd = [sys.executable, "-m", backend.__name__, "search_scope"]
    payload = json.dumps({"query": query, "ids": scope, "limit": 1}) + "\n"
    result = subprocess.run(
        cmd,
        input=payload,
        text=True,
        capture_output=True,
        check=True,
    )
    hits = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(hits) == 1
    assert hits[0]["id"] == related.replace("-", "")
    assert math.isfinite(hits[0]["score"]) and hits[0]["score"] >= 0.7
    assert backend.rank(query, [outside], 1)[0]["score"] > hits[0]["score"]
    assert {p.name for p in backend.index_root().iterdir()} == {
        "runtime.lock",
        "minilm",
    }
    assert {p.name for p in backend.index_dir().iterdir()} == {"index.sqlite3"}
    backend.flush([related])
    assert backend.rank(query, [related.replace("-", "")], 1) == []


def test_no_model_invocation_when_disabled(native):
    os.environ.pop("SEARCH_BACKEND_WORD2VEC_ENABLED")
    assert backend.rank("sample", ["archive-id"]) == []
    assert list(native.iterdir()) == []


def test_busy_model_waits_only_within_budget(native):
    backend.index_root().mkdir()
    with (backend.index_root() / "runtime.lock").open("wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        start = time.monotonic()
        with pytest.raises(backend.RuntimeUnavailable):
            backend.invoke({"operation": "embed", "texts": ["a"]}, 0.015)
        assert 0.014 <= time.monotonic() - start < 0.25


def test_model_failure_releases_lock(native):
    backend.index_root().mkdir()
    # Drive the real Node process through failure, then reuse the same lock.
    with pytest.raises(backend.RuntimeUnavailable):
        backend.invoke({"operation": "invalid", "texts": ["a"]}, 8)
    vector = backend.invoke({"operation": "embed", "texts": ["b"]}, 8)
    assert len(base64.b64decode(vector)) == 384 * 4


def test_model_switch_keeps_indexes_separate(tmp_path):
    env = {"DATA_DIR": str(tmp_path), "SEARCH_BACKEND_WORD2VEC_MODEL": "MiniLM"}
    minilm = backend.index_dir(env)
    env["SEARCH_BACKEND_WORD2VEC_MODEL"] = "BrowserVec built-in"
    assert backend.index_dir(env) != minilm
    env["SEARCH_BACKEND_WORD2VEC_MODEL"] = "Custom Hugging Face"
    key = "SEARCH_BACKEND_WORD2VEC_HUGGINGFACE_MODEL"
    env[key] = "Xenova/bge-small-en-v1.5"
    custom = backend.index_dir(env)
    env[key] = "Xenova/all-MiniLM-L6-v2"
    assert backend.index_dir(env) not in {minilm, custom}
    env[key] = "../escape"
    with pytest.raises(backend.RuntimeUnavailable):
        backend.index_dir(env)
