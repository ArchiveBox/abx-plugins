"""Exercise bundled dfdu, actual filesystem scans, paging and incremental progress."""

from collections import defaultdict
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import json
import os
import platform
import sqlite3
import subprocess
import sys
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
        binproviders=[EnvProvider(PATH=str(vendor), install_root=None, bin_dir=None)],
        min_version=SemVer("0.6.0"),
        max_version=SemVer("0.6.0"),
    ).load()
    assert loaded is not None and loaded.abspath is not None
    assert str(loaded.version) == "0.6.0"
    return loaded.abspath


@pytest.mark.parametrize(
    "configured",
    ["bundled", "absolute", "symlink", "relative", "name"],
)
def test_supervisor_discovers_binary_without_publishing(binary, tmp_path, configured):
    library = tmp_path / "lib"
    (library / "env" / "bin").mkdir(parents=True)
    alias = tmp_path / "storage-dfdu"
    alias.symlink_to(binary)
    cache = tmp_path / "cache"
    cache.mkdir()
    selected = {
        "bundled": "dfdu",
        "absolute": str(binary),
        "symlink": str(alias),
        "relative": "./" + alias.name,
        "name": alias.name,
    }[configured]

    def metadata():
        # Ownership and ctime catch chmod/chown even when bytes stay identical.
        return {
            str(path): (
                path.lstat().st_uid,
                path.lstat().st_gid,
                path.lstat().st_mode,
                path.lstat().st_ctime_ns,
            )
            for path in [library, *library.rglob("*"), binary, alias]
        }

    before = metadata()
    config = {
        "DATA_DIR": str(ROOT),
        "ABXPKG_LIB_DIR": str(library),
        "DFDU_BINARY": selected,
    }
    # Trace real subprocesses, without replacing any provider or scanner. EOF
    # represents a disconnected page: discovery runs, but no inventory starts.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import json, runpy, sys
def audit(event, args):
    if event == "subprocess.Popen":
        print(json.dumps(args[1]), flush=True)
sys.addaudithook(audit)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
""",
            str(ROOT / "scan.py"),
            str(cache),
            "-1",
        ],
        cwd=tmp_path,
        input=json.dumps(config) + "\n",
        text=True,
        capture_output=True,
        timeout=15,
        env={
            **os.environ,
            **config,
            "PYTHONPATH": str(ROOT.parents[2]),
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        },
    )
    assert result.returncode == 0, (result.stdout, result.stderr, list(cache.iterdir()))
    commands = [json.loads(line) for line in result.stdout.splitlines()]
    expected = binary if configured in {"bundled", "absolute"} else alias
    assert commands and all(
        command == [str(expected), "--version"] for command in commands
    ), commands
    assert metadata() == before
    assert list(cache.iterdir()) == []


def test_bundled_releases_match_checksums():
    for line in (ROOT / "vendor/SHA256SUMS").read_text().splitlines():
        digest, name = line.split()
        executable = ROOT / "vendor" / name
        assert executable.is_file()
        assert sha256(executable.read_bytes()).hexdigest() == digest
        assert executable.stat().st_mode & 0o111


def observe_disk_allocations(collection, identities, observed):
    # Physical allocation can change between two scans even when the file bytes
    # and directory entries are unchanged. Compare each scan to its own samples.
    found = {}
    for path in (collection, *collection.rglob("*")):
        info = path.lstat()
        identity = (info.st_dev, info.st_ino)
        found[path.relative_to(collection)] = identity
        observed[identity].add(info.st_blocks * 512)
    if identities:
        assert found == identities
    else:
        identities.update(found)


def assert_disk_accounting(totals, identities, observed):
    assert totals.keys() == identities.keys()
    own = totals.copy()
    for path, disk in totals.items():
        if path != Path("."):
            own[path.parent] -= disk
    charges = defaultdict(list)
    for path, disk in own.items():
        charges[identities[path]].append(disk)
    for identity, sizes in charges.items():
        assert sum(size != 0 for size in sizes) <= 1
        assert sum(sizes) in observed[identity], (identity, sizes, observed[identity])


def cached_disk_sizes(destination):
    with closing(scan.connect(destination)) as db:
        return {
            Path(path): disk
            for path, disk in db.execute(
                "SELECT path, json_extract(data, '$.disk') FROM entries",
            )
        }


def native_disk_sizes(collection, records):
    return {
        Path(row["path"]).relative_to(collection): row["disk"]
        for row in records
        if row["record"] == "entry"
    }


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
    destination = scan.cache_dir(config) / "pending" / "scan.sqlite3"
    identities = {}
    index_observed = defaultdict(set)
    native_observed = defaultdict(set)
    observe_disk_allocations(collection, identities, index_observed)
    scan.scan(collection, binary, destination)
    observe_disk_allocations(collection, identities, index_observed)
    observe_disk_allocations(collection, identities, native_observed)
    upstream = subprocess.run(
        [str(binary), "scan", "--format", "ndjson", "--no-history", str(collection)],
        capture_output=True,
        text=True,
        check=True,
    )
    observe_disk_allocations(collection, identities, native_observed)
    records = [json.loads(line) for line in upstream.stdout.splitlines()]
    root = next(row for row in records if row["record"] == "entry")
    result = scan.browse(config)
    indexed_sizes = cached_disk_sizes(destination)
    direct_sizes = native_disk_sizes(collection, records)
    assert_disk_accounting(indexed_sizes, identities, index_observed)
    assert_disk_accounting(direct_sizes, identities, native_observed)
    assert result["entry"]["disk"] == indexed_sizes[Path(".")]
    assert root["disk"] == direct_sizes[Path(".")]
    if all(
        len(index_observed[inode] | native_observed[inode]) == 1
        for inode in index_observed
    ):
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


def test_scan_with_stricter_service_limit(binary, tmp_path):
    config = {"DATA_DIR": str(ROOT / "templates"), "TMP_DIR": str(tmp_path)}
    destination = scan.cache_dir(config) / "pending" / "scan.sqlite3"
    # Lower the hard limit in a child so the rest of the suite can still
    # create larger files. Workers cannot raise a service's hard limit.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from pathlib import Path
import resource, sys
from abx_plugins.plugins.storage.scan import scan
resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024**2,) * 2)
scan(*map(Path, sys.argv[1:]))
""",
            config["DATA_DIR"],
            str(binary),
            str(destination),
        ],
        check=True,
    )
    entries = {row["path"]: row for row in scan.browse(config)["entries"]}
    assert (
        entries["index.html"]["apparent"]
        == (ROOT / "templates/index.html").stat().st_size
    )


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
    destination = scan.cache_dir(config) / "pending" / "scan.sqlite3"
    html = (ROOT / "templates/index.html").read_bytes()
    index = collection / "index.html"
    index.write_bytes(html)
    scan.scan(collection, binary, destination)
    previous = scan.browse(config)["entry"]["entries"]
    for i in range(80):
        folder = collection / str(i)
        folder.mkdir()
        for j in range(8):
            (folder / f"{j}.html").write_bytes(html)
    # A hard link crossing native batches must still contribute only once.
    os.link(collection / "0/0.html", collection / "79/shared.html")
    identities = {}
    observed = defaultdict(set)

    observe_disk_allocations(collection, identities, observed)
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
    assert scan.browse(config)["entry"]["entries"] > previous
    assert scan.start(config) is None
    assert process.poll() is None
    scan.cancel(config)
    while scan.status(config)["scanning"] and time.monotonic() < deadline:
        time.sleep(0.02)
    stopped = scan.status(config)
    assert not stopped["scanning"] and not stopped["error"], stopped
    retained = scan.browse(config)["entry"]["entries"]
    assert retained > previous
    observe_disk_allocations(collection, identities, observed)
    indexed = [item.get("entries", 0) for item in observations]
    assert indexed == sorted(indexed) and indexed[-1] > indexed[0]
    process = scan.start(config)
    assert process is not None
    while scan.status(config)["scanning"] and time.monotonic() < deadline:
        time.sleep(0.02)
    complete = scan.browse(config)
    assert not complete["scanning"] and not complete["error"], complete
    assert complete["progress"]["batches"] == 81
    assert complete["entry"]["entries"] == 723
    observe_disk_allocations(collection, identities, observed)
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
    records = [json.loads(line) for line in native.stdout.splitlines()]
    expected = next(row["totals"] for row in records if row["record"] == "summary")
    assert {key: complete["entry"][key] for key in ("apparent", "entries")} == {
        key: expected[key] for key in ("apparent", "entries")
    }
    observe_disk_allocations(collection, identities, observed)
    cached = cached_disk_sizes(destination)
    native_sizes = native_disk_sizes(collection, records)
    for totals in (cached, native_sizes):
        assert_disk_accounting(totals, identities, observed)
    assert cached[Path(".")] == complete["entry"]["disk"]
    assert native_sizes[Path(".")] == expected["disk"]
    if all(len(sizes) == 1 for sizes in observed.values()):
        assert complete["entry"]["disk"] == expected["disk"]
    # A completed inventory can be reopened faster than a watchdog interval.
    # Hold a real exclusive SQLite lock so the filesystem worker cannot finish
    # before either limit is checked. Rollback journaling makes this lock cover
    # readers too; the worker normally switches its cache back to WAL on open.
    with sqlite3.connect(destination) as locked:
        locked.execute("PRAGMA journal_mode=DELETE")
        previous = destination.read_bytes()
        locked.execute("BEGIN EXCLUSIVE")
        with pytest.raises(MemoryError, match="memory limit"):
            scan.scan(collection, binary, destination, memory_mb=1, batch_size=16)
        with pytest.raises(TimeoutError, match="timed out"):
            scan.scan(collection, binary, destination, timeout=0.1, batch_size=16)
    assert destination.read_bytes() == previous


def test_cache_inside_collection_does_not_scan_its_own_output(binary, tmp_path):
    collection = tmp_path / "collection"
    collection.mkdir()
    (collection / "index.html").write_bytes(
        (ROOT / "templates/index.html").read_bytes(),
    )
    config = {"DATA_DIR": str(collection), "TMP_DIR": str(collection / "tmp")}
    directory = scan.cache_dir(config)
    scan.scan(collection, binary, directory / "pending" / "scan.sqlite3", batch_size=16)
    first = scan.browse(config)
    assert first["entry"]["entries"] < 20
    scan.scan(collection, binary, directory / "pending" / "scan.sqlite3", batch_size=16)
    second = scan.browse(config, view="largest")
    assert not any(row["path"].endswith("/scan.sqlite3") for row in second["entries"])
    assert not any("batch.sqlite3" in row["path"] for row in second["entries"])
    assert second["entry"]["entries"] < 20
