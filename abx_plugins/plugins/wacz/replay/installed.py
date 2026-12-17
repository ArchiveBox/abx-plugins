from __future__ import annotations

import json
import gzip
import hashlib
import os
import stat
from functools import lru_cache
from importlib.metadata import version
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from pathlib import Path

from .assets import asset_path, serve_replay_asset_response

# ReplayWeb.page registers its installed script again from the embed. Keep its
# URL and scope stable while distinguishing worker requests from arbitrary queries.
INSTALLED_REPLAY_ASSET_ROUTES = (
    ("replay/ui.js", b""),
    ("replay/sw-index.js", b"serveIndex=1"),
)


def _prepared_replay_directory(lib_dir):
    return Path(lib_dir) / "cache" / "wacz" / "replay"


@lru_cache(maxsize=1)
def _prepared_replay_version():
    return version("abx-plugins")


def _installed_replay_generation(lib_dir):
    lib_dir = Path(lib_dir).resolve()
    try:
        config = SimpleNamespace(ABXPKG_LIB_DIR=lib_dir)
        files = [asset_path(config, name) for name in ("ui.js", "sw.js")]
        stamps = [entry.stat(follow_symlinks=False) for entry in files]
        if any(not stat.S_ISREG(info.st_mode) for info in stamps):
            return None
        return [
            _prepared_replay_version(),
            [[info.st_size, info.st_mtime_ns] for info in stamps],
        ]
    except OSError:
        return None


def prepare_installed_replay_assets(config, response_factory, *, max_asset_bytes):
    """Prepare reusable local files for the replay UI."""
    from abx_plugins.plugins.base.utils import write_text_atomic

    lib_dir = Path(config["ABXPKG_LIB_DIR"]).resolve()
    generation = _installed_replay_generation(lib_dir)
    if generation is None:
        return
    directory = _prepared_replay_directory(lib_dir)
    directory.mkdir(parents=True, exist_ok=True)
    if directory.resolve(strict=True) != directory:
        return
    metadata_path = directory / "assets.json"
    existing = _read_installed_replay_metadata(lib_dir)
    if existing and all(
        record["size"] <= max_asset_bytes and (directory / record["filename"]).is_file()
        for record in existing["assets"].values()
    ):
        return
    assets = {}
    for path, _ in INSTALLED_REPLAY_ASSET_ROUTES:
        response = serve_replay_asset_response(
            path,
            SimpleNamespace(ABXPKG_LIB_DIR=lib_dir),
            response_factory,
        )
        if response is None:
            return
        compressed = gzip.compress(response.content, compresslevel=6, mtime=0)
        if len(compressed) > max_asset_bytes:
            continue
        # Identity and gzip are different representations. A content-named file
        # also lets an in-flight response finish while a new install publishes.
        validator = hashlib.sha256(compressed).hexdigest()
        filename = f"{validator}.js.gz"
        final = directory / filename
        if not final.is_file():
            with NamedTemporaryFile(dir=directory, delete=False) as temporary:
                try:
                    temporary.write(compressed)
                    temporary.flush()
                    os.fchmod(temporary.fileno(), 0o644)
                    Path(temporary.name).replace(final)
                finally:
                    Path(temporary.name).unlink(missing_ok=True)
        headers = dict(response.headers)
        headers.update(
            {
                "ETag": f'"{validator}"',
                "Content-Encoding": "gzip",
                "Vary": "Accept-Encoding",
            },
        )
        assets[path] = {
            "filename": filename,
            "size": len(compressed),
            "headers": headers,
        }
    if generation == _installed_replay_generation(lib_dir):
        write_text_atomic(
            metadata_path,
            json.dumps({"generation": generation, "assets": assets}),
        )


def _read_installed_replay_metadata(lib_dir):
    try:
        with (_prepared_replay_directory(lib_dir) / "assets.json").open("rb") as source:
            raw = source.read(4097)
        if len(raw) > 4096:
            return None
        metadata = json.loads(raw)
        if metadata["generation"] == _installed_replay_generation(lib_dir):
            return metadata
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def installed_replay_asset(config, path):
    """Describe one already-prepared representation without loading its body."""
    lib_dir = config.ABXPKG_LIB_DIR
    metadata = _read_installed_replay_metadata(lib_dir)
    if metadata and (record := metadata["assets"].get(path)):
        return _prepared_replay_directory(lib_dir) / record["filename"], record[
            "headers"
        ]
