"""Cache dfdu's native NDJSON records for bounded, read-only storage browsing."""

from contextlib import closing
from hashlib import sha256
from pathlib import Path
import fcntl
import json
import os
import platform
import select
import signal
import shutil
import sys
import sqlite3
import subprocess
import tempfile
import threading
import time
from uuid import UUID

ROOT = Path(__file__).parent


def snapshot_root(path):
    # Use the existing ArchiveBox snapshots/date/domain/UUID layout.
    # Absolute paths also recognize a real subtree used for verification.
    for index, part in enumerate(path.parts[:-3]):
        if part != "snapshots":
            continue
        date, _, identifier = path.parts[index + 1 : index + 4]
        if len(date) != 8 or not date.isdigit():
            continue
        try:
            UUID(identifier)
        except ValueError:
            continue
        return Path(*path.parts[: index + 4])
    return None


# These are the existing collection path components, not a separate index or
# inferred file format. Unknown layouts retain measured sizes while scanning.
LEVELS = ("archive", "users", "user", "snapshots", "day", "domain", "snapshot")


def directory_level(path):
    snapshot = snapshot_root(path)
    if snapshot is not None:
        # Captured URL paths may themselves contain archive/users components.
        # Everything below a snapshot is output, never another collection level.
        return "snapshot" if snapshot == path else None
    parts = path.parts
    for index, part in enumerate(parts):
        if part != "archive":
            continue
        tail = parts[index + 1 :]
        if not tail:
            return "archive"
        if tail[0] != "users":
            continue
        if len(tail) <= 2:
            return "users" if len(tail) == 1 else "user"
        if tail[2] != "snapshots":
            continue
        if len(tail) == 3:
            return "snapshots"
        if len(tail[3]) != 8 or not tail[3].isdigit():
            continue
        if len(tail) == 4:
            return "day"
        if len(tail) == 5:
            return "domain"
        if len(tail) == 6 and snapshot_root(path) == path:
            return "snapshot"
    return None


def cache_dir(config):
    root = os.path.abspath(config["DATA_DIR"])
    directory = (
        Path(config.get("TMP_DIR") or tempfile.gettempdir())
        / "storage"
        / sha256(root.encode()).hexdigest()
    )
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory


def connect(path):
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def scan(
    root,
    binary,
    destination,
    *,
    timeout: float = 300,
    threads=2,
    batch_size=1024,
    memory_mb=256,
    lock_fd=None,
    connected=False,
):
    """Supervise filesystem work outside the HTTP process, including blocked listings."""
    import psutil

    destination = Path(destination)
    work = destination.parent
    directory = work.parent
    if not Path(binary).is_file():
        raise FileNotFoundError(binary)
    if timeout <= 0:
        raise TimeoutError("Storage scan timed out")
    # A page can disconnect during binary discovery; do not start filesystem
    # work for a connection that has already closed.
    if connected and select.select([sys.stdin], [], [], 0)[0]:
        raise InterruptedError("Scan cancelled")
    # The worker owns all remote filesystem calls. A blocked readdir/stat must
    # never tie up an HTTP worker or prevent the user from cancelling a scan.
    work.mkdir(exist_ok=True, mode=0o700)
    command = [
        sys.executable,
        str(ROOT / "worker.py"),
        str(root),
        str(binary),
        str(work),
        str(directory),
        str(timeout),
        str(threads),
        str(batch_size),
        str(memory_mb),
        str(lock_fd if lock_fd is not None else -1),
    ]
    with (work / "errors").open("w+b") as errors:
        process = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=errors,
            start_new_session=True,
            pass_fds=() if lock_fd is None else (lock_fd,),
        )
        advanced = time.monotonic()
        batches = 0
        try:
            while process.poll() is None:
                if connected and select.select([sys.stdin], [], [], 0)[0]:
                    raise InterruptedError("Scan cancelled")
                if (directory / "cancel").exists():
                    raise InterruptedError("Scan cancelled")
                # Only completed folders reset the deadline: a heartbeat
                # from a stuck listing must not keep a stalled scan alive.
                try:
                    progress = json.loads((directory / "progress.json").read_text())
                except FileNotFoundError:
                    progress = {}
                completed = progress.get("batches", 0)
                if completed != batches:
                    batches, advanced = completed, time.monotonic()
                if time.monotonic() - advanced >= timeout:
                    raise TimeoutError("Storage scan timed out")
                try:
                    worker = psutil.Process(process.pid)
                    resident = sum(
                        child.memory_info().rss
                        for child in [worker, *worker.children(recursive=True)]
                    )
                    if resident > memory_mb * 1024 * 1024:
                        raise MemoryError("Storage scan reached its memory limit")
                except psutil.NoSuchProcess:
                    pass
                time.sleep(0.1)
            if connected and select.select([sys.stdin], [], [], 0)[0]:
                raise InterruptedError("Scan cancelled")
            if (directory / "cancel").exists():
                raise InterruptedError("Scan cancelled")
            if process.returncode:
                failure = work / "error.txt"
                error = TimeoutError if process.returncode == 124 else RuntimeError
                raise error(
                    failure.read_text()
                    if failure.exists()
                    else f"Storage worker exited with status {process.returncode}",
                )
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()


def cancel(config):
    """Request cancellation without signalling a PID read from a stale file."""
    directory = cache_dir(config)
    if status(config)["scanning"]:
        (directory / "cancel").touch()


def native_scan(
    root,
    binary,
    destination,
    *,
    timeout: float = 300,
    threads=2,
    max_entries=1024,
    lock_fd=None,
):
    """Publish only a finished dfdu scan; a failed refresh preserves the last scan."""
    root = Path(root).resolve()
    destination = Path(destination)
    started = time.monotonic()
    # Stream native records into a disposable index instead of loading a large
    # collection's file tree in each web worker or sending it all to the browser.
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        staging = Path(temporary) / "scan.sqlite3"
        with (
            closing(sqlite3.connect(staging)) as db,
            tempfile.TemporaryFile() as errors,
        ):
            db.execute(
                "CREATE TABLE entries (path TEXT PRIMARY KEY, parent INTEGER, data TEXT)",
            )
            db.execute("PRAGMA user_version = 1")
            db.execute("CREATE TABLE metadata (name TEXT PRIMARY KEY, data TEXT)")
            command = [
                str(binary),
                "scan",
                "--format",
                "ndjson",
                "--no-history",
                "--threads",
                str(threads),
                # Collections commonly mount their archive directory separately
                # (including rclone/B2). Traverse those mounts, but not symlinks.
                "--cross-mounts",
                "--network",
                # This UI needs sizes, not cleanup rules or extent probing that
                # can open files and trigger remote downloads on FUSE mounts.
                "--no-rules",
                "--measure-workers",
                "0",
                str(root),
            ]
            with subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=errors,
                pass_fds=() if lock_fd is None else (lock_fd,),
            ) as process:
                # A blocked scanner must also time out while readline waits for
                # its first record. Killing the child closes the pipe and reaps it.
                timer = threading.Timer(timeout, process.kill)
                timer.start()
                summary = None
                header = None
                entries = 0
                try:
                    stream = process.stdout
                    assert stream is not None
                    for line in iter(lambda: stream.readline(1024 * 1024), b""):
                        if time.monotonic() - started > timeout:
                            raise TimeoutError("Storage scan timed out")
                        if not line.endswith(b"\n"):
                            raise ValueError("dfdu record exceeds 1 MiB")
                        record = json.loads(line)
                        kind = record.get("record")
                        if kind == "header":
                            if record.get("schema_version") != 1 or record.get(
                                "root",
                            ) != str(root):
                                raise ValueError("Unsupported dfdu scan header")
                            header = record
                        elif kind == "entry":
                            entries += 1
                            if entries > max_entries:
                                raise ValueError(
                                    "Storage batch grew beyond its entry limit",
                                )
                            path = Path(record["path"]).relative_to(root)
                            if ".." in path.parts:
                                raise ValueError("dfdu entry outside collection")
                            relative = "" if path == Path(".") else path.as_posix()
                            parent = None if not relative else path.parent.as_posix()
                            if parent == ".":
                                parent = ""
                            if parent is not None:
                                # dfdu emits parents before their children. Using
                                # their rowids avoids repeating long parent paths
                                # in every child and both directory sort indexes.
                                parent_row = db.execute(
                                    "SELECT rowid FROM entries WHERE path = ?",
                                    (parent,),
                                ).fetchone()
                                if parent_row is None:
                                    raise ValueError("dfdu entry precedes its parent")
                                parent = parent_row[0]
                            # Preserve dfdu's sizes, hard-link accounting, error
                            # counts and classification; only paths become relative.
                            # Long capture paths dominate large inventories. Store
                            # each path in its column, not again inside the JSON.
                            record.pop("path")
                            db.execute(
                                "INSERT INTO entries VALUES (?, ?, ?)",
                                (
                                    relative,
                                    parent,
                                    json.dumps(record, separators=(",", ":")),
                                ),
                            )
                        elif kind == "summary":
                            summary = record
                    code = process.wait()
                    if time.monotonic() - started > timeout:
                        raise TimeoutError("Storage scan timed out")
                    if code not in (0, 3):
                        errors.seek(0)
                        raise RuntimeError(
                            errors.read(4096).decode(errors="replace").strip()
                            or f"dfdu exited with status {code}",
                        )
                    if (
                        not header
                        or not summary
                        or not summary.get("complete")
                        or summary.get("totals", {}).get("errors")
                        or not db.execute(
                            "SELECT 1 FROM entries WHERE path = ''",
                        ).fetchone()
                    ):
                        raise ValueError("Incomplete dfdu output")
                finally:
                    timer.cancel()
                    if process.poll() is None:
                        process.kill()
                    process.wait()
            db.executemany(
                "INSERT INTO metadata VALUES (?, ?)",
                [("header", json.dumps(header)), ("summary", json.dumps(summary))],
            )
            # These indexes keep paging and Largest bounded even for millions of
            # native records. SQLite's implicit rowid breaks size ties without
            # copying every long path into all four sort indexes.
            for metric in ("disk", "apparent"):
                db.execute(
                    f"CREATE INDEX parent_{metric} ON entries(parent, json_extract(data, '$.{metric}') DESC)",
                )
                db.execute(
                    f"CREATE INDEX files_{metric} ON entries(json_extract(data, '$.type'), json_extract(data, '$.{metric}') DESC)",
                )
            db.commit()
        os.chmod(staging, 0o600)
        os.replace(staging, destination)


def start(config, *, refresh=False):
    """Start a supervisor whose lifetime is bounded by the caller's open pipe."""
    directory = cache_dir(config)
    with (directory / "scan.lock").open("a") as lock:
        # The caller cancels an earlier page's scan before opening a new one.
        # Wait for that process to release its lock; never run two inventories.
        fcntl.flock(lock, fcntl.LOCK_EX)
        lifetime = config.get("STORAGE_CACHE_TTL", 43200)
        # Keep one gradually updated inventory. Reopening resumes its queue;
        # finishing only marks it complete, without copying or swapping files.
        progress = directory / "progress.json"
        saved = json.loads(progress.read_text()) if progress.exists() else {}
        fresh = bool(saved) and time.time() - saved["started_at"] < lifetime
        if not refresh and fresh and saved.get("complete"):
            return None
        if refresh or not fresh:
            if (directory / "pending").exists():
                shutil.rmtree(directory / "pending")
            progress.unlink(missing_ok=True)
        (directory / "cancel").unlink(missing_ok=True)
        keys = {
            "DATA_DIR",
            "TMP_DIR",
            "ABXPKG_LIB_DIR",
            *json.loads((ROOT / "config.json").read_text())["properties"],
        }
        settings = {key: value for key, value in config.items() if key in keys}
        with (directory / "error.txt").open("wb") as errors:
            process = subprocess.Popen(
                [
                    sys.executable,
                    str(ROOT / "scan.py"),
                    str(directory),
                    str(lock.fileno()),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=errors,
                pass_fds=(lock.fileno(),),
                start_new_session=True,
            )
        assert process.stdin is not None
        process.stdin.write((json.dumps(settings, default=str) + "\n").encode())
        process.stdin.flush()
        return process


def supervise(config, directory, lock_fd):
    # The supervisor outlives HTTP worker teardown long enough to kill and reap
    # its scanner. A closed page connection or a killed web worker closes stdin,
    # which ends the scan even when a FUSE listing or native scanner is blocked.
    from abxpkg import Binary, EnvProvider, SemVer
    from abx_plugins.plugins.base.utils import load_config

    resolved = load_config(
        ROOT / "config.json",
        global_config=config,
        hydrate_binaries=False,
    )
    # The executable ships with the plugin. EnvProvider's existing PATH
    # handles discovery and version checks without an installer or shim.
    machine = {"aarch64": "arm64", "amd64": "x86_64"}.get(
        platform.machine().lower(),
        platform.machine().lower(),
    )
    vendor_path = ROOT / "vendor" / platform.system().lower() / machine
    configured = Path(resolved.DFDU_BINARY).expanduser()
    # Binary normalizes its name to a basename. Keep an explicitly configured
    # path's directory so discovery checks that executable, not the bundled one.
    search_path = (
        str(configured.absolute().parent)
        if os.sep in resolved.DFDU_BINARY
        else os.pathsep.join((str(vendor_path), os.environ.get("PATH", "")))
    )
    binary = Binary(
        name=resolved.DFDU_BINARY,
        binproviders=[
            EnvProvider(
                PATH=search_path,
                # Loading an already bundled executable must not publish links,
                # derived.env, or change ownership in the shared package tree.
                install_root=None,
                bin_dir=None,
            ),
        ],
        min_version=SemVer("0.6.0"),
        max_version=SemVer("0.6.0"),
    ).load()
    if not binary or not binary.abspath:
        raise RuntimeError("dfdu could not be loaded")
    scan(
        config["DATA_DIR"],
        binary.abspath,
        directory / "pending" / "scan.sqlite3",
        timeout=resolved.STORAGE_TIMEOUT,
        threads=resolved.STORAGE_THREADS,
        batch_size=resolved.STORAGE_BATCH_SIZE,
        memory_mb=resolved.STORAGE_MEMORY_MB,
        lock_fd=lock_fd,
        connected=True,
    )


def status(config):
    directory = cache_dir(config)
    with (directory / "scan.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            running = False
        except BlockingIOError:
            running = True
    error = directory / "error.txt"
    progress_file = directory / "progress.json"
    # A POST can clear these between checking existence and reading a file.
    try:
        progress = json.loads(progress_file.read_text())
    except FileNotFoundError:
        progress = {}
    try:
        failure = error.read_text()
    except FileNotFoundError:
        failure = ""
    if running and progress.get("started_at"):
        progress["elapsed_ms"] = int((time.time() - progress["started_at"]) * 1000)
    return {
        "scanning": running,
        "error": failure,
        "progress": progress,
    }


def browse(
    config,
    *,
    path="",
    view="files",
    metric="disk",
    query="",
    offset=0,
    hidden=True,
    group=(),
    group_path=(),
    collection_bytes=0,
):
    if metric not in {"disk", "apparent"} or view not in {"files", "map", "largest"}:
        raise ValueError("Invalid storage query")
    if group and (len(group) != 3 or set(group) != {"date", "domain", "plugin"}):
        raise ValueError("Invalid storage grouping")
    if len(group_path) > (5 if group else 0) or any(
        not isinstance(value, str) for value in group_path
    ):
        raise ValueError("Invalid storage grouping")
    directory = cache_dir(config)
    result = status(config)
    cached = directory / "pending" / "scan.sqlite3"
    if not cached.exists():
        return result
    # The UI accepts gradually changing totals. Keep reads short instead of
    # holding a transaction across metadata, grouping and page queries.
    with closing(connect(cached)) as db:
        db.execute("PRAGMA cache_size = -2048")
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'metadata'",
        ).fetchone():
            return result
        sample_row = db.execute(
            "SELECT data FROM metadata WHERE name = 'samples'",
        ).fetchone()
        samples = json.loads(sample_row[0]) if sample_row else {}

        averages = {}
        if samples.get("count"):
            for size_metric in ("disk", "apparent"):
                average = samples[size_metric] / samples["count"]
                averages[size_metric] = {"snapshot": average}
                for level in reversed(LEVELS[:-1]):
                    observations = samples.get("directories", {}).get(level, {})
                    if not observations.get("count"):
                        average = 0
                    else:
                        average *= observations["children"] / observations["count"]
                    averages[size_metric][level] = average

        scale = {"disk": 1.0, "apparent": 1.0}
        remaining: dict[str, float | None] = {"disk": None, "apparent": None}
        root_entry = {}

        def estimate(entry):
            if not entry.get("pending"):
                return entry
            entry["estimated"] = True
            count = samples.get("count", 0)
            if count:
                absolute = Path(config["DATA_DIR"]) / entry["path"]
                snapshot = snapshot_root(absolute)
                plugin = (
                    samples.get("plugins", {}).get(absolute.name)
                    if snapshot == absolute.parent
                    else None
                )
                for metric in ("disk", "apparent"):
                    expected = entry[metric]
                    if plugin:
                        expected = plugin[metric] / plugin["count"]
                    elif entry.get("snapshots") or entry.get("remaining"):
                        # Keep exact completed snapshots and non-snapshot files;
                        # extrapolate unfinished snapshots and unexplored levels
                        # using the observed branching averages at each level.
                        expected = (
                            entry[metric]
                            - entry.get("snapshot_" + metric, 0)
                            + entry.get("sampled_" + metric, 0)
                            + samples[metric]
                            / count
                            * (entry.get("snapshots", 0) - entry.get("sampled", 0))
                            + sum(
                                number * averages[metric].get(level, 0)
                                for level, number in entry.get("remaining", {}).items()
                            )
                        )
                    entry[metric] += round(
                        max(0, expected - entry[metric]) * scale[metric],
                    )
            return entry

        if collection_bytes:
            root_entry = json.loads(
                db.execute("SELECT data FROM entries WHERE path = ''").fetchone()[0],
            )
            projected = estimate({**root_entry, "path": ""})
            for size_metric in ("disk", "apparent"):
                # The host total describes snapshot output bytes. Keep local
                # databases and measured output intact; distribute only the
                # remaining budget. Disk uses the sampled allocation ratio.
                total = collection_bytes
                if size_metric == "disk" and samples.get("apparent"):
                    total *= samples["disk"] / samples["apparent"]
                remaining[size_metric] = max(
                    0,
                    total - root_entry.get("snapshot_" + size_metric, 0),
                )
                predicted = projected[size_metric] - root_entry[size_metric]
                if predicted > 0:
                    scale[size_metric] = remaining[size_metric] / predicted

        selected = db.execute(
            "SELECT rowid, path, data FROM entries WHERE path = ?",
            (path,),
        ).fetchone()
        if selected is None:
            raise ValueError("Folder not found")
        parent = selected["rowid"]
        selected = {**json.loads(selected["data"]), "path": selected["path"]}
        if selected["type"] != "dir":
            raise ValueError("Select a folder")
        if group:
            from . import grouping

            grouped = grouping.browse(
                db,
                config["DATA_DIR"],
                path=path,
                order=group,
                values=group_path,
                metric=metric,
                query=query,
                offset=offset,
                hidden=hidden,
                estimate=estimate,
                samples=samples,
                remaining=remaining,
            )
            selected, entries = grouped["entry"], grouped["entries"]
            next_offset = grouped["next"]
            result["poll_after"] = grouped["poll_after"]
        else:
            where = "parent = ?"
            args = [parent]
            if view == "largest":
                where = "json_extract(data, '$.type') = 'file'"
                args = []
                if path:
                    where += " AND substr(path, 1, ?) = ?"
                    args.extend([len(path) + 1, path + "/"])
            if not hidden:
                where += " AND path NOT LIKE '.%' AND path NOT LIKE '%/.%'"
            if query:
                where += " AND instr(lower(path), lower(?)) > 0"
                args.append(query)
            rows = db.execute(
                f"SELECT path, data FROM entries WHERE {where} ORDER BY json_extract(data, '$.{metric}') DESC, rowid LIMIT 257 OFFSET ?",
                [*args, offset],
            ).fetchall()
            entries = [
                {**json.loads(row["data"]), "path": row["path"]} for row in rows[:256]
            ]
            next_offset = offset + 256 if len(rows) > 256 else None
        selected = estimate(selected)
        if (
            collection_bytes
            and not path
            and not group_path
            and selected.get("estimated")
        ):
            for size_metric in ("disk", "apparent"):
                measured = (
                    root_entry.get("snapshot_" + size_metric, 0)
                    if group
                    else root_entry[size_metric]
                )
                budget = remaining[size_metric]
                assert budget is not None
                selected[size_metric] = round(measured + budget)
        result.update(
            entry=selected,
            entries=[estimate(entry) for entry in entries],
            next=next_offset,
            summary=json.loads(
                db.execute(
                    "SELECT data FROM metadata WHERE name = 'summary'",
                ).fetchone()[0],
            ),
            scanned_at=result["progress"].get("started_at", 0),
            capacity=json.loads(row[0])
            if (
                row := db.execute(
                    "SELECT data FROM metadata WHERE name = 'capacity'",
                ).fetchone()
            )
            else None,
        )
    return result


if __name__ == "__main__":
    directory = Path(sys.argv[1])
    try:
        supervise(json.loads(sys.stdin.readline()), directory, int(sys.argv[2]))
    except InterruptedError:
        # Leaving the page is normal completion of its connection, not a failure.
        pass
    except Exception as error:
        (directory / "error.txt").write_text(str(error))
        sys.exit(1)
