"""Provision the optional local model and pinned JavaScript runtime explicitly."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from urllib.request import urlopen

from abx_plugins.plugins.base.utils import apply_exec_env
from abx_plugins.plugins.search_backend_word2vec.search import (
    PLUGIN_DIR,
    RuntimeUnavailable,
    enabled,
    index_root,
    model_selection,
    runtime_dir,
)

MODEL_URL = (
    "https://huggingface.co/Xenova/all-MiniLM-L6-v2/resolve/"
    "751bff37182d3f1213fa05d7196b954e230abad9/"
)
MODEL_SHA256 = {
    "config.json": "7135149f7cffa1a573466c6e4d8423ed73b62fd2332c575bf738a0d033f70df7",
    "tokenizer.json": "da0e79933b9ed51798a3ae27893d3c5fa4a201126cef75586296df9b4d2c62a0",
    "tokenizer_config.json": "9261e7d79b44c8195c1cada2b453e55b00aeb81e907a6664974b4d7776172ab3",
    "special_tokens_map.json": "b6d346be366a7d1d48332dbc9fdf3bf8960b5d879522b7799ddba59e76237ee3",
    "onnx/model_quantized.onnx": "afdb6f1a0e45b715d0bb9b11772f032c399babd23bfc31fed1c170afc848bdb1",
}


def _model_files(preset: str, model: str) -> tuple[str, Mapping[str, str | None]]:
    if preset == "minilm":
        return MODEL_URL, MODEL_SHA256
    with urlopen(f"https://huggingface.co/api/models/{model}", timeout=30) as response:
        metadata = json.loads(response.read(2 * 1024 * 1024 + 1))
    revision = metadata.get("sha")
    if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise RuntimeUnavailable("Could not resolve the Hugging Face model revision")
    files = {record["rfilename"] for record in metadata["siblings"]}
    required = {
        "config.json",
        "tokenizer.json",
        "tokenizer_config.json",
        "onnx/model_quantized.onnx",
    }
    if not required <= files:
        raise RuntimeUnavailable(
            "Custom models need their tokenizer and onnx/model_quantized.onnx",
        )
    return f"https://huggingface.co/{model}/resolve/{revision}/", {
        name: None for name in sorted(files & MODEL_SHA256.keys())
    }


def _download_model(staging: Path, preset: str, model: str, deadline: float) -> str:
    base, files = _model_files(preset, model)
    for name, expected in files.items():
        path = staging / "model" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        checksum = hashlib.sha256()
        total = 0
        with (
            urlopen(
                base + name,
                timeout=min(30, max(1, deadline - time.monotonic())),
            ) as response,
            path.open("wb") as dest,
        ):
            for chunk in iter(lambda: response.read(1024 * 1024), b""):
                total += len(chunk)
                limit = (
                    (32 if preset == "minilm" else 256) * 1024 * 1024
                    if name.endswith(".onnx")
                    else 16 * 1024 * 1024
                )
                if total > limit or time.monotonic() > deadline:
                    raise RuntimeUnavailable(
                        f"Model file exceeded setup budget: {name}",
                    )
                checksum.update(chunk)
                dest.write(chunk)
        if expected and checksum.hexdigest() != expected:
            raise RuntimeUnavailable(f"Model checksum mismatch: {name}")
    return base.rstrip("/").rsplit("/", 1)[-1]


def _install_packages(preset: str, deadline: float) -> Path:
    # Custom models need their own weights, but use the very same Node runtime.
    if lib := os.environ.get("ABXPKG_LIB_DIR"):
        modules = (
            Path(lib) / "search_backend_word2vec/packages/transformers/node_modules"
        )
        if modules.is_dir():
            return modules
    profile = "browservec" if preset == "browservec" else "transformers"
    target = index_root() / "packages" / profile
    if target.is_dir():
        return target / "node_modules"
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix=".install-",
        dir=target.parent,
    ) as directory:
        staging = Path(directory)
        package = PLUGIN_DIR / "packages" / profile
        for name in ("package.json", "pnpm-lock.yaml"):
            shutil.copyfile(package / name, staging / name)
        env = os.environ.copy()
        # The provider's PNPM_HOME is for global binaries, not the locked project.
        env.pop("PNPM_HOME", None)
        # pnpm otherwise picks a store on the project's filesystem, outside
        # the BuildKit cache mount, and bakes every downloaded variant into it.
        cache = env.get("ABXPKG_TMP_CACHE_DIR")
        if node := shutil.which(env.get("NODE_BINARY", "node")):
            # pnpm's launcher resolves Node through PATH, not NODE_BINARY.
            apply_exec_env({"PATH": f"{Path(node).parent}:"}, env)
        subprocess.run(
            [
                env.get("PNPM_BINARY", "pnpm"),
                "install",
                "--frozen-lockfile",
                "--ignore-scripts",
                *([f"--store-dir={cache}/pnpm"] if cache else []),
                "--loglevel=error",
            ],
            cwd=staging,
            env=env,
            stdout=sys.stderr,
            check=True,
            timeout=max(1, deadline - time.monotonic()),
        )
        staging.rename(target)
    return target / "node_modules"


def ensure_runtime() -> Path:
    if not enabled():
        raise RuntimeUnavailable("Enable Word2Vec Search before indexing")
    target = runtime_dir()
    if (target / "ready").is_file():
        return target
    preset, model = model_selection()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    deadline = time.monotonic() + 300
    with (index_root() / "install.lock").open("a+b") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeUnavailable("Timed out waiting for Word2Vec runtime")
                time.sleep(0.1)
        if (target / "ready").is_file():
            return target
        with tempfile.TemporaryDirectory(
            prefix=".install-",
            dir=target.parent,
        ) as directory:
            staging = Path(directory)
            try:
                modules = _install_packages(preset, deadline)
                (staging / "node_modules").symlink_to(
                    os.path.relpath(modules, staging),
                    target_is_directory=True,
                )
                revision = (
                    ""
                    if preset == "browservec"
                    else _download_model(staging, preset, model, deadline)
                )
                (staging / "ready").write_text(
                    json.dumps(
                        {"preset": preset, "model": model, "revision": revision},
                    ),
                )
                staging.rename(target)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
                raise RuntimeUnavailable(
                    f"Cannot set up Word2Vec Search: {exc}",
                ) from exc
    return target


def install_image_runtime() -> None:
    from abx_plugins.plugins.base.utils import load_required_binary_from_config

    # Reuse the plugin's declared tools and frozen lockfile. Stage the runtime
    # outside /data so mounting a fresh collection cannot hide the installation.
    os.environ["DATA_DIR"] = os.environ["ABXPKG_LIB_DIR"]
    for name in ("node", "pnpm"):
        binary = load_required_binary_from_config(
            name,
            PLUGIN_DIR / "config.json",
            install=False,
        )
        os.environ[f"{name.upper()}_BINARY"] = str(binary.loaded_abspath)
    runtime = ensure_runtime()
    modules = runtime / "node_modules/.pnpm"
    arch = subprocess.check_output(
        [os.environ["NODE_BINARY"], "-p", "process.arch"],
        text=True,
    ).strip()
    # ONNX ships all OS/CPU binaries together. Our Node CPU runner loads the
    # native binding only. Its web WASM payloads and debug maps are unused.
    for abi in modules.glob(
        "onnxruntime-node@*/node_modules/onnxruntime-node/bin/napi-*"
    ):
        for platform in abi.glob("*/*"):
            if (
                platform.is_dir()
                and platform.relative_to(abi).as_posix() != f"linux/{arch}"
            ):
                shutil.rmtree(platform)
    for dist in modules.glob("onnxruntime-web@*/node_modules/onnxruntime-web/dist"):
        for path in dist.iterdir():
            if path.suffix in {".wasm", ".map"}:
                path.unlink()


def verify_installed() -> None:
    from abx_plugins.plugins.search_backend_word2vec.search import index_text, rank

    # Exercise a cold collection without letting ensure_runtime repair anything.
    with tempfile.TemporaryDirectory() as directory:
        os.environ["DATA_DIR"] = directory
        for model in ("MiniLM", "BrowserVec built-in"):
            os.environ["SEARCH_BACKEND_WORD2VEC_MODEL"] = model
            assert runtime_dir().is_relative_to(Path(os.environ["ABXPKG_LIB_DIR"]))
            index_text("archivebox", "ArchiveBox web archiving")
            hits = rank("ArchiveBox web archiving", None)
            assert (
                len(hits) == 1
                and hits[0]["id"] == "archivebox"
                and hits[0]["score"] > 0.99
            ), hits
        assert not (index_root() / "install.lock").exists()


if __name__ == "__main__":
    os.environ["SEARCH_BACKEND_WORD2VEC_ENABLED"] = "True"
    os.environ["SEARCH_BACKEND_WORD2VEC_MODEL"] = "MiniLM"
    if sys.argv[1:] == ["--install"]:
        install_image_runtime()
    elif sys.argv[1:] == ["--verify"]:
        verify_installed()
    else:
        raise SystemExit("Specify --install or --verify")
