"""Cache dfdu's native NDJSON records for bounded, read-only storage browsing."""

from contextlib import closing
from hashlib import sha256
from pathlib import Path
import fcntl
import json
import os
import platform
import signal
import sys
import sqlite3
import subprocess
import tempfile
import threading
import time

ROOT = Path(__file__).parent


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
):
    """Supervise filesystem work outside the HTTP process, including blocked listings."""
    import psutil

    destination = Path(destination)
    directory = destination.parent
    if not Path(binary).is_file():
        raise FileNotFoundError(binary)
    if timeout <= 0:
        raise TimeoutError("Storage scan timed out")
    # The worker owns all remote filesystem calls. A blocked readdir/stat must
    # never tie up an HTTP worker or prevent the user from cancelling a scan.
    with tempfile.TemporaryDirectory(dir=directory) as temporary:
        work = Path(temporary)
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
            started = time.monotonic()
            try:
                while process.poll() is None:
                    if (directory / "cancel").exists():
                        raise InterruptedError("Scan cancelled")
                    if time.monotonic() - started >= timeout:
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
                if (directory / "cancel").exists():
                    raise InterruptedError("Scan cancelled")
                if time.monotonic() - started >= timeout:
                    raise TimeoutError("Storage scan timed out")
                if process.returncode:
                    failure = work / "error.txt"
                    raise RuntimeError(
                        failure.read_text()
                        if failure.exists()
                        else f"Storage worker exited with status {process.returncode}",
                    )
                # Only the supervisor publishes: cancellation and resource-limit
                # failures cannot race a worker replacing the last good inventory.
                os.replace(work / "scan.sqlite3", destination)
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
    directory = cache_dir(config)
    lock = (directory / "scan.lock").open("a")
    try:
        # The file lock is held for the entire scan, across web workers. An
        # interrupted worker releases it automatically, allowing recovery.
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return
    if not refresh and (
        (directory / "scan.sqlite3").exists() or (directory / "error.txt").exists()
    ):
        lock.close()
        return
    (directory / "error.txt").unlink(missing_ok=True)
    (directory / "cancel").unlink(missing_ok=True)
    (directory / "progress.json").unlink(missing_ok=True)

    def run():
        try:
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
            binary = Binary(
                name=resolved.DFDU_BINARY,
                binproviders=[
                    EnvProvider(
                        PATH=str(vendor_path),
                        install_root=Path(resolved.ABXPKG_LIB_DIR) / "env"
                        if resolved.ABXPKG_LIB_DIR
                        else None,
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
                directory / "scan.sqlite3",
                timeout=resolved.STORAGE_TIMEOUT,
                threads=resolved.STORAGE_THREADS,
                batch_size=resolved.STORAGE_BATCH_SIZE,
                memory_mb=resolved.STORAGE_MEMORY_MB,
                lock_fd=lock.fileno(),
            )
        except Exception as error:
            (directory / "error.txt").write_text(str(error))
        finally:
            lock.close()

    threading.Thread(target=run, name="storage", daemon=True).start()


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
):
    if metric not in {"disk", "apparent"} or view not in {"files", "map", "largest"}:
        raise ValueError("Invalid storage query")
    directory = cache_dir(config)
    result = status(config)
    cached = directory / "scan.sqlite3"
    if not cached.exists():
        return result
    # Paths only select cached records; requests never choose filesystem roots,
    # open captured contents, follow symlinks, or supply scanner arguments.
    with closing(connect(cached)) as db:
        selected = db.execute(
            "SELECT rowid, path, data FROM entries WHERE path = ?",
            (path,),
        ).fetchone()
        if selected is None:
            raise ValueError("Folder not found")
        # Older disposable inventories used parent paths. Keep them readable
        # until the next successful rescan publishes the compact format.
        parent = (
            selected["rowid"]
            if db.execute("PRAGMA user_version").fetchone()[0]
            else path
        )
        selected = {**json.loads(selected["data"]), "path": selected["path"]}
        if selected["type"] != "dir":
            raise ValueError("Select a folder")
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
        result.update(
            entry=selected,
            entries=entries,
            next=offset + 256 if len(rows) > 256 else None,
            summary=json.loads(
                db.execute(
                    "SELECT data FROM metadata WHERE name = 'summary'",
                ).fetchone()[0],
            ),
            scanned_at=cached.stat().st_mtime,
            capacity=json.loads(row[0])
            if (
                row := db.execute(
                    "SELECT data FROM metadata WHERE name = 'capacity'",
                ).fetchone()
            )
            else None,
        )
    return result
