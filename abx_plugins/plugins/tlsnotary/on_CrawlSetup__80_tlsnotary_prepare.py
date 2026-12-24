#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Validate the matched extension before Chrome loads it into the persona."""

import hashlib
import json
import os
from pathlib import Path

from abx_plugins.plugins.base.utils import load_config

config = load_config()
if config.TLSNOTARY_ENABLED:
    if config.TLSNOTARY_EXTENSION_DIR:
        # Explicit local builds must run against their own matching verifier.
        source = Path(config.TLSNOTARY_EXTENSION_DIR).resolve(strict=True)
    else:
        metadata = json.loads(
            (
                Path(os.environ["CHROMEWEBSTORE_EXTENSIONS_DIR"])
                / "tlsnotary.extension.json"
            ).read_text(),
        )
        source = Path(metadata["unpacked_path"]).resolve(strict=True)

    version = json.loads((source / "manifest.json").read_text())["version"]
    if not config.TLSNOTARY_EXTENSION_DIR and version != "0.1.1":
        raise RuntimeError("TLSNotary beta.1 requires extension 0.1.1")

    # The installer verifies the ZIP on download. Pin its build manifest here
    # too so an older or modified unpacked cache cannot supply its own hashes.
    manifest = (source / "archivebox-build.json").read_bytes()
    if not config.TLSNOTARY_EXTENSION_DIR and hashlib.sha256(manifest).hexdigest() != (
        "996194e8c4d2ce9a8cfbe543c233114979adfcee05f47e1590b00a4444077898"
    ):
        raise ValueError("TLSNotary beta.1 build manifest checksum mismatch")
    build = json.loads(manifest)
    for required in (
        "offscreen.bundle.js",
        "background.bundle.js",
        "tlsn_wasm_bg.wasm",
    ):
        if required not in build["bundles"]:
            raise ValueError(
                f"TLSNotary source-built extension manifest omits {required}",
            )
    for name, digest in build["bundles"].items():
        target = (source / name).resolve(strict=True)
        if not target.is_relative_to(source):
            raise ValueError("TLSNotary build manifest path escapes extension")
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise ValueError(
                f"TLSNotary source-built extension checksum mismatch: {name}",
            )

    # beta.1 already exports the authenticated transcript locally. Applying
    # the alpha.15 WASM delta would mix incompatible protocol revisions.
    metadata_path = Path(config.CRAWL_DIR) / "tlsnotary" / "extension.json"
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text(
        json.dumps(
            {
                "name": "tlsnotary",
                "unpacked_path": str(source),
                "version": version,
                "build": build,
            },
        ),
    )
