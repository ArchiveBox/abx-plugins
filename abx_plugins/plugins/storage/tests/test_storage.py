"""Exercise bundled dfdu, actual filesystem scans, paging and atomic refreshes."""

from hashlib import sha256
from pathlib import Path
import json
import os
import platform
import subprocess
import time

import pytest

from abx_plugins.plugins.storage import scan

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def binary():
    from abxpkg import Binary, EnvProvider, SemVer

    machine = {"aarch64": "arm64", "amd64": "x86_64"}.get(
        platform.machine().lower(),
        platform.machine().lower(),
    )
    vendor = ROOT / "vendor" / platform.system().lower() / machine
    loaded = Binary(
        name="dfdu",
        binproviders=[EnvProvider(PATH=str(vendor))],
        min_version=SemVer("0.6.0"),
        max_version=SemVer("0.6.0"),
    ).load()
    assert loaded is not None and loaded.abspath is not None
    assert str(loaded.version) == "0.6.0"
    return loaded.abspath


def test_bundled_releases_match_checksums():
    for line in (ROOT / "vendor/SHA256SUMS").read_text().splitlines():
        digest, name = line.split()
        executable = ROOT / "vendor" / name
        assert executable.is_file()
        assert sha256(executable.read_bytes()).hexdigest() == digest
        assert executable.stat().st_mode & 0o111


def test_real_scan_preserves_dfdu_sizes_and_isolates_paths(binary, tmp_path):
    collection = tmp_path / "collection"
    collection.mkdir()
    nested = collection / "captured%_'漢字"
    nested.mkdir()
    (nested / "index.html").write_bytes((ROOT / "templates/index.html").read_bytes())
    (nested / "empty").touch()
    (nested / ".hidden").write_bytes((ROOT / "static/storage.css").read_bytes())
    os.link(nested / "index.html", nested / "hardlink.html")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_text("outside collection")
    (collection / "external").symlink_to(outside, target_is_directory=True)
    config = {"DATA_DIR": str(collection), "TMP_DIR": str(tmp_path / "cache")}
    destination = scan.cache_dir(config) / "scan.sqlite3"
    scan.scan(collection, binary, destination)
    upstream = subprocess.run(
        [str(binary), "scan", "--format", "ndjson", "--no-history", str(collection)],
        capture_output=True,
        text=True,
        check=True,
    )
    records = [json.loads(line) for line in upstream.stdout.splitlines()]
    root = next(row for row in records if row["record"] == "entry")
    result = scan.browse(config)
    assert result["entry"]["disk"] == root["disk"]
    assert result["entry"]["apparent"] == root["apparent"]
    assert {row["path"] for row in result["entries"]} == {nested.name, "external"}
    largest = scan.browse(
        config,
        path=nested.name,
        view="largest",
        metric="apparent",
        hidden=False,
    )
    assert {row["path"].split("/")[-1] for row in largest["entries"]} == {
        "index.html",
        "hardlink.html",
        "empty",
    }
    assert not any(
        "private.txt" in row["path"]
        for row in scan.browse(config, view="largest")["entries"]
    )
    for path in ("../outside", str(outside), "external", nested.name + "/index.html"):
        with pytest.raises(ValueError):
            scan.browse(config, path=path)
    old = destination.read_bytes()
    with pytest.raises(FileNotFoundError):
        scan.scan(collection, tmp_path / "missing-dfdu", destination)
    assert destination.read_bytes() == old
    with pytest.raises(TimeoutError):
        scan.scan(collection, binary, destination, timeout=0)
    assert destination.read_bytes() == old


def test_directory_paging_filter_and_background_refresh(tmp_path):
    collection = tmp_path / "collection"
    collection.mkdir()
    for i in range(260):
        (collection / f"{i:03}.html").write_bytes(
            (ROOT / "templates/index.html").read_bytes(),
        )
    config = {
        "DATA_DIR": str(collection),
        "TMP_DIR": str(tmp_path / "cache"),
        "ABXPKG_LIB_DIR": str(tmp_path / "lib"),
    }
    process = scan.start(config)
    assert process is not None
    deadline = time.monotonic() + 30
    while scan.status(config)["scanning"] and time.monotonic() < deadline:
        time.sleep(0.05)
    result = scan.browse(config)
    assert not result["scanning"] and not result["error"], result
    assert len(result["entries"]) == 256
    second = scan.browse(config, offset=result["next"])
    assert len(second["entries"]) == 4 and second["next"] is None
    assert len({row["path"] for row in result["entries"] + second["entries"]}) == 260
    filtered = scan.browse(config, query="259.html")
    assert [row["path"] for row in filtered["entries"]] == ["259.html"]
    assert scan.browse(config, query="%'")["entries"] == []
    (collection / "260.html").write_bytes((ROOT / "static/storage.mjs").read_bytes())
    process = scan.start(config, refresh=True)
    assert process is not None
    while scan.status(config)["scanning"] and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (
        scan.browse(config, query="260.html")["entries"][0]["apparent"]
        == (collection / "260.html").stat().st_size
    )


def test_batches_progress_cancellation_and_limits(binary, tmp_path):
    collection = tmp_path / "collection"
    collection.mkdir()
    config = {
        "DATA_DIR": str(collection),
        "TMP_DIR": str(tmp_path / "cache"),
        "ABXPKG_LIB_DIR": str(tmp_path / "lib"),
        "STORAGE_BATCH_SIZE": 16,
    }
    destination = scan.cache_dir(config) / "scan.sqlite3"
    (collection / "index.html").write_bytes(
        (ROOT / "templates/index.html").read_bytes(),
    )
    scan.scan(collection, binary, destination)
    previous = destination.read_bytes()
    for i in range(80):
        folder = collection / str(i)
        folder.mkdir()
        for j in range(8):
            (folder / f"{j}.html").write_bytes(
                (ROOT / "templates/index.html").read_bytes(),
            )
    # A hard link crossing native batches must still contribute only once.
    os.link(collection / "0/0.html", collection / "79/shared.html")
    process = scan.start(config, refresh=True)
    assert process is not None
    observations = []
    current = scan.status(config)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        current = scan.status(config)
        observations.append(current["progress"])
        if current["progress"].get("batches", 0) >= 2:
            assert current["scanning"]
            break
        time.sleep(0.02)
    else:
        pytest.fail(f"No batch progress: {current}")
    assert destination.read_bytes() == previous
    scan.cancel(config)
    while scan.status(config)["scanning"] and time.monotonic() < deadline:
        time.sleep(0.02)
    stopped = scan.status(config)
    assert not stopped["scanning"] and not stopped["error"], stopped
    assert destination.read_bytes() == previous
    indexed = [item.get("entries", 0) for item in observations]
    assert indexed == sorted(indexed) and indexed[-1] > indexed[0]
    process = scan.start(config, refresh=True)
    assert process is not None
    while scan.status(config)["scanning"] and time.monotonic() < deadline:
        time.sleep(0.02)
    complete = scan.browse(config)
    assert not complete["scanning"] and not complete["error"], complete
    assert complete["progress"]["batches"] == 81
    assert complete["entry"]["entries"] == 723
    native = subprocess.run(
        [
            str(binary),
            "scan",
            "--format",
            "ndjson",
            "--no-history",
            "--no-rules",
            "--measure-workers",
            "0",
            str(collection),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    expected = next(
        json.loads(line)
        for line in native.stdout.splitlines()
        if json.loads(line)["record"] == "summary"
    )["totals"]
    assert {key: complete["entry"][key] for key in ("disk", "apparent", "entries")} == {
        key: expected[key] for key in ("disk", "apparent", "entries")
    }
    previous = destination.read_bytes()
    with pytest.raises(MemoryError, match="memory limit"):
        scan.scan(collection, binary, destination, memory_mb=1, batch_size=16)
    assert destination.read_bytes() == previous
    with pytest.raises(TimeoutError, match="timed out"):
        scan.scan(collection, binary, destination, timeout=0.01, batch_size=16)
    assert destination.read_bytes() == previous


def test_cache_inside_collection_does_not_scan_its_own_output(binary, tmp_path):
    collection = tmp_path / "collection"
    collection.mkdir()
    (collection / "index.html").write_bytes(
        (ROOT / "templates/index.html").read_bytes(),
    )
    config = {"DATA_DIR": str(collection), "TMP_DIR": str(collection / "tmp")}
    directory = scan.cache_dir(config)
    scan.scan(collection, binary, directory / "scan.sqlite3", batch_size=16)
    first = scan.browse(config)
    assert first["entry"]["entries"] < 20
    scan.scan(collection, binary, directory / "scan.sqlite3", batch_size=16)
    second = scan.browse(config, view="largest")
    assert any(row["path"].endswith("/scan.sqlite3") for row in second["entries"])
    assert not any("batch.sqlite3" in row["path"] for row in second["entries"])
    assert second["entry"]["entries"] < 20
