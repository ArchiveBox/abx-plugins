"""Check the installed beta.1 extension through the real preparation hook."""

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import install_required_binary_from_config
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import setup_test_env

PLUGIN_DIR = Path(__file__).resolve().parents[1]
PREPARE_HOOK = PLUGIN_DIR / "on_CrawlSetup__80_tlsnotary_prepare.py"


@pytest.fixture
def installed_extension(tmp_path):
    env = setup_test_env(tmp_path)
    env.update(
        {
            "TLSNOTARY_ENABLED": "true",
            "TLSNOTARY_EXTENSION_DIR": "",
        },
    )
    install_required_binary_from_config(PLUGIN_DIR, "tlsnotary", env=env)
    downloaded = json.loads(
        (
            Path(env["CHROMEWEBSTORE_EXTENSIONS_DIR"]) / "tlsnotary.extension.json"
        ).read_text(),
    )
    source = Path(downloaded["unpacked_path"])
    assert source.resolve().is_relative_to(tmp_path.resolve())
    return env, source


def prepare(env):
    return subprocess.run(
        [str(PREPARE_HOOK)],
        cwd=env["CRAWL_DIR"],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_prepare_checks_beta1_without_changing_download(installed_extension):
    env, source = installed_extension
    before = {
        str(path.relative_to(source)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in source.rglob("*")
        if path.is_file()
    }
    legacy = Path(env["PERSONAS_DIR"]) / ".tlsnotary" / "0.1.0.1501-export2"
    legacy.mkdir(parents=True)
    (legacy / "retained.txt").write_text(
        "Existing captures retain their prepared cache.\n",
    )
    prepared = prepare(env)
    assert prepared.returncode == 0, prepared.stderr
    metadata_path = Path(env["CRAWL_DIR"]) / "tlsnotary" / "extension.json"
    metadata = json.loads(metadata_path.read_text())
    assert metadata["version"] == "0.1.1"
    assert metadata["build"]["sources"]["tlsn"] == (
        "40a069565a2eaecbb5e691dbc634be20e8498daf"
    )
    assert Path(metadata["unpacked_path"]) == source.resolve()
    for name, digest in metadata["build"]["bundles"].items():
        assert before[name] == digest
    # A second real preparation checks the cached output rather than mutating it.
    prepared_again = prepare(env)
    assert prepared_again.returncode == 0, prepared_again.stderr
    assert json.loads(metadata_path.read_text()) == metadata
    assert (
        legacy / "retained.txt"
    ).read_text() == "Existing captures retain their prepared cache.\n"
    for name, digest in before.items():
        assert hashlib.sha256((source / name).read_bytes()).hexdigest() == digest


@pytest.mark.parametrize(
    "filename",
    [
        "tlsn_wasm_bg.wasm",
        "687e50ef751da9924a5c.wasm",
        "538e76306708aed6eb39.wasm",
        "offscreen.bundle.js",
        "background.bundle.js",
    ],
)
def test_prepare_rejects_changed_upstream_assets(installed_extension, filename):
    env, source = installed_extension
    target = source / filename
    target.write_bytes(target.read_bytes() + b"corruption")
    result = prepare(env)
    assert result.returncode != 0
    assert f"extension checksum mismatch: {filename}" in result.stderr
    assert not (Path(env["CRAWL_DIR"]) / "tlsnotary" / "extension.json").exists()
    assert not list((Path(env["PERSONAS_DIR"]) / ".tlsnotary").glob("*mux*"))


def test_prepare_rejects_a_different_release(installed_extension):
    env, source = installed_extension
    manifest = json.loads((source / "manifest.json").read_text())
    manifest["version"] = "0.1.0.1501"
    (source / "manifest.json").write_text(json.dumps(manifest))
    result = prepare(env)
    assert result.returncode != 0
    assert "requires extension 0.1.1" in result.stderr
    assert not (Path(env["CRAWL_DIR"]) / "tlsnotary" / "extension.json").exists()


@pytest.mark.parametrize("filename", ["tlsn_wasm_bg.wasm", "offscreen.bundle.js"])
def test_prepare_rejects_changed_cached_assets(installed_extension, filename):
    env, _source = installed_extension
    result = prepare(env)
    assert result.returncode == 0, result.stderr
    metadata = json.loads(
        (Path(env["CRAWL_DIR"]) / "tlsnotary" / "extension.json").read_text(),
    )
    target = Path(metadata["unpacked_path"]) / filename
    target.write_bytes(target.read_bytes() + b"corruption")
    result = prepare(env)
    assert result.returncode != 0
    assert f"extension checksum mismatch: {filename}" in result.stderr
    assert target.read_bytes().endswith(b"corruption"), (
        "Never silently replace a changed cache"
    )


def test_prepare_rejects_rewritten_bundle_manifest(installed_extension):
    env, source = installed_extension
    # A swapped bundle plus its own checksum must still fail the release pin.
    bundle = source / "offscreen.bundle.js"
    bundle.write_bytes(bundle.read_bytes() + b"corruption")
    path = source / "archivebox-build.json"
    build = json.loads(path.read_text())
    build["bundles"][bundle.name] = hashlib.sha256(bundle.read_bytes()).hexdigest()
    path.write_text(json.dumps(build))
    result = prepare(env)
    assert result.returncode != 0
    assert "build manifest checksum mismatch" in result.stderr
    assert not (Path(env["CRAWL_DIR"]) / "tlsnotary" / "extension.json").exists()


def test_prepare_checks_explicit_source_build(installed_extension):
    env, source = installed_extension
    env["TLSNOTARY_EXTENSION_DIR"] = str(source)
    result = prepare(env)
    assert result.returncode == 0, result.stderr
    manifest = source / "archivebox-build.json"
    build = json.loads(manifest.read_text())
    del build["bundles"]["tlsn_wasm_bg.wasm"]
    manifest.write_text(json.dumps(build))
    result = prepare(env)
    assert result.returncode != 0
    assert "manifest omits tlsn_wasm_bg.wasm" in result.stderr
