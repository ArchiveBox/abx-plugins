"""Exercise actual registry releases and the executable hook contract."""

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / "on_Snapshot__34_packageregistry.py"


def run_hook(tmp_path, url, **settings):
    env = dict(os.environ, SNAP_DIR=str(tmp_path), **settings)
    return subprocess.run(
        [
            str(HOOK),
            "--url",
            url,
            "--snapshot-id=019a0000-0000-7000-8000-000000000000",
            "--depth=0",
        ],
        env=env,
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=180,
    )


@pytest.mark.parametrize(
    ("url", "registry", "name", "version"),
    [
        ("https://pypi.org/project/requests/2.32.3/", "pypi", "requests", "2.32.3"),
        (
            "https://www.npmjs.com/package/escape-string-regexp/v/5.0.0",
            "npm",
            "escape-string-regexp",
            "5.0.0",
        ),
        ("https://crates.io/crates/itoa/1.0.11", "crates", "itoa", "1.0.11"),
        ("https://rubygems.org/gems/rack/versions/3.1.8", "rubygems", "rack", "3.1.8"),
        (
            "https://pkg.go.dev/github.com/google/uuid@v1.6.0",
            "go",
            "github.com/google/uuid",
            "v1.6.0",
        ),
        (
            "https://www.nuget.org/packages/Newtonsoft.Json/13.0.3",
            "nuget",
            "Newtonsoft.Json",
            "13.0.3",
        ),
        (
            "https://central.sonatype.com/artifact/junit/junit/4.13.2",
            "maven",
            "junit/junit",
            "4.13.2",
        ),
        (
            "https://packagist.org/packages/psr/log#3.0.2",
            "packagist",
            "psr/log",
            "3.0.2",
        ),
        (
            "https://cocoapods.org/pods/Reachability",
            "cocoapods",
            "Reachability",
            "3.7.7",
        ),
        ("https://pub.dev/packages/path/versions/1.9.1", "pub", "path", "1.9.1"),
        (
            "https://metacpan.org/release/ETHER/Try-Tiny-0.31",
            "metacpan",
            "Try-Tiny",
            "0.31",
        ),
        (
            "https://cran.r-project.org/src/contrib/Archive/digest/digest_0.6.33.tar.gz",
            "cran",
            "digest",
            "0.6.33",
        ),
        ("https://hex.pm/packages/jason/1.4.4", "hex", "jason", "1.4.4"),
        ("https://clojars.org/hiccup/versions/1.0.5", "clojars", "hiccup", "1.0.5"),
        (
            "https://hub.docker.com/_/hello-world",
            "dockerhub",
            "library/hello-world",
            "latest",
        ),
    ],
)
def test_real_registry_release(tmp_path, url, registry, name, version):
    result = run_hook(tmp_path, url)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "type": "ArchiveResult",
        "status": "succeeded",
        "output_str": "packageregistry/metadata.json",
    }
    root = tmp_path / "packageregistry"
    metadata = json.loads((root / "metadata.json").read_text())
    assert (metadata["registry"], metadata["name"], metadata["version"]) == (
        registry,
        name,
        version,
    )
    assert json.loads((root / "registry.json").read_text())
    assert metadata["files"]
    if registry == "dockerhub":
        raw = json.loads((root / "registry.json").read_text())
        manifest = raw["manifest"]
        assert manifest["layers"]
        assert {f["checksum"] for f in metadata["files"]} == {
            blob["digest"].removeprefix("sha256:")
            for blob in [manifest["config"], *manifest["layers"]]
        }
        assert all("?" not in f["url"] for f in metadata["files"])
    for item in metadata["files"]:
        file = root / item["filename"]
        assert file.is_file() and file.stat().st_size == item["size"] > 0
        if item["checksum"]:
            algorithm = {32: "md5", 40: "sha1", 64: "sha256"}[len(item["checksum"])]
            assert (
                hashlib.file_digest(file.open("rb"), algorithm).hexdigest()
                == item["checksum"]
            )


def test_unrelated_and_disabled(tmp_path):
    result = run_hook(tmp_path, "https://example.com/")
    assert result.returncode == 0
    assert json.loads(result.stdout)["status"] == "noresults"
    result = run_hook(
        tmp_path,
        "https://pypi.org/project/requests/",
        PACKAGEREGISTRY_ENABLED="false",
    )
    assert result.returncode == 0
    assert json.loads(result.stdout)["status"] == "skipped"


def test_failed_download_preserves_previous_capture(tmp_path):
    url = "https://pypi.org/project/requests/2.32.3/"
    result = run_hook(tmp_path, url)
    assert result.returncode == 0, result.stderr
    output = tmp_path / "packageregistry"
    previous = {path.name: path.read_bytes() for path in output.iterdir()}
    result = run_hook(tmp_path, url, PACKAGEREGISTRY_MAX_BYTES="1")
    assert result.returncode != 0
    assert json.loads(result.stdout)["status"] == "failed"
    assert {path.name: path.read_bytes() for path in output.iterdir()} == previous


def test_replace_release_removes_obsolete_distributions(tmp_path):
    output = tmp_path / "packageregistry"
    releases = []
    for version in ("2.32.3", "2.32.4"):
        result = run_hook(tmp_path, f"https://pypi.org/project/requests/{version}/")
        assert result.returncode == 0, result.stderr
        metadata = json.loads((output / "metadata.json").read_bytes())
        assert metadata["version"] == version
        releases.append({entry["filename"] for entry in metadata["files"]})
    previous, current = releases
    assert previous and current and previous.isdisjoint(current)
    assert all((output / name).is_file() for name in current)
    assert not any((output / name).exists() for name in previous)
