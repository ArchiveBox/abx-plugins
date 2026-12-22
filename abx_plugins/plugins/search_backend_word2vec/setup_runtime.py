"""BashProvider installers for the locked Node project and ONNX weights."""

from __future__ import annotations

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

from abx_plugins.plugins.base.utils import (
    apply_exec_env,
    load_required_binary_from_config,
)
from abx_plugins.plugins.search_backend_word2vec.search import (
    PLUGIN_DIR,
    RuntimeUnavailable,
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


def _download_model(staging: Path, preset: str, model: str, deadline: float) -> None:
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


def _install_packages(staging: Path, deadline: float) -> None:
    # The package and weights can be installed independently by abxpkg.
    # Resolve the project tools even when this is the first binary requested.
    env = os.environ.copy()
    for name in ("node", "pnpm"):
        binary = load_required_binary_from_config(
            name,
            PLUGIN_DIR / "config.json",
            install=True,
        )
        env[f"{name.upper()}_BINARY"] = str(binary.loaded_abspath)
    runtime = staging / "runtime"
    runtime.mkdir()
    package = PLUGIN_DIR / "packages/transformers"
    for name in ("package.json", "pnpm-lock.yaml"):
        shutil.copyfile(package / name, runtime / name)
    shutil.copyfile(PLUGIN_DIR / "runner.mjs", runtime / "runner.mjs")
    # PNPM_HOME belongs to the global provider. The locked project needs
    # only its own modules, with the download store in the temporary cache.
    env.pop("PNPM_HOME", None)
    cache = env.get("ABXPKG_TMP_CACHE_DIR")
    apply_exec_env({"PATH": f"{Path(env['NODE_BINARY']).parent}:"}, env)
    subprocess.run(
        [
            env["PNPM_BINARY"],
            "install",
            "--frozen-lockfile",
            "--ignore-scripts",
            *([f"--store-dir={cache}/pnpm"] if cache else []),
            "--loglevel=error",
        ],
        cwd=runtime,
        env=env,
        stdout=sys.stderr,
        check=True,
        timeout=max(1, deadline - time.monotonic()),
    )
    modules = runtime / "node_modules/.pnpm"
    target = subprocess.check_output(
        [env["NODE_BINARY"], "-p", "process.platform + '/' + process.arch"],
        text=True,
    ).strip()
    # ONNX ships all OS/CPU binaries together. Our Node CPU runner loads the
    # native binding only. Its web WASM payloads and debug maps are unused.
    for abi in modules.glob(
        "onnxruntime-node@*/node_modules/onnxruntime-node/bin/napi-*",
    ):
        for platform in abi.glob("*/*"):
            if platform.is_dir() and platform.relative_to(abi).as_posix() != target:
                shutil.rmtree(platform)
    for dist in modules.glob("onnxruntime-web@*/node_modules/onnxruntime-web/dist"):
        for path in dist.iterdir():
            if path.suffix in {".wasm", ".map"}:
                path.unlink()


def main() -> None:
    root = Path(os.environ["INSTALL_ROOT"])
    action, *args = sys.argv[1:]
    deadline = time.monotonic() + 300
    # Publish the declared artifact only after the entire package or model
    # has passed integrity checks. abxpkg holds the per-binary install lock.
    with tempfile.TemporaryDirectory(dir=root) as directory:
        staging = Path(directory)
        if action == "packages":
            _install_packages(staging, deadline)
            name = "runtime"
        elif action == "weights":
            _download_model(
                staging,
                "huggingface" if args else "minilm",
                args[0] if args else "",
                deadline,
            )
            name = "model"
        else:
            raise SystemExit("Specify packages or weights")
        if (root / name).exists():
            (root / name).rename(staging / "previous")
        (staging / name).rename(root / name)


if __name__ == "__main__":
    main()
