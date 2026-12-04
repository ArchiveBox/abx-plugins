"""Bounded directory batches for the vendored scanner; run in a disposable process."""

from contextlib import closing
from pathlib import Path
from typing import Any
import json
import os
import resource
import shutil
import sqlite3
import stat
import sys
import time

from abx_plugins.plugins.base.utils import write_text_atomic
from abx_plugins.plugins.storage.scan import connect, native_scan


def inventory(
    root,
    binary,
    work,
    directory,
    timeout,
    threads,
    batch_size,
    lock_fd=None,
):
    root = root.resolve()
    work = work.resolve()
    started = time.monotonic()
    progress: dict[str, Any] = {
        "batches": 0,
        "entries": 0,
        "path": "",
        "elapsed_ms": 0,
        "started_at": time.time(),
    }
    last_report = 0

    def report(path, *, force=False):
        nonlocal last_report
        if (directory / "cancel").exists():
            raise InterruptedError("Scan cancelled")
        now = time.monotonic()
        if now - started >= timeout:
            raise TimeoutError("Storage scan timed out")
        if force or now - last_report >= 0.25:
            progress.update(
                path=str(path.relative_to(root)),
                elapsed_ms=int((now - started) * 1000),
            )
            write_text_atomic(directory / "progress.json", json.dumps(progress))
            last_report = now

    with closing(sqlite3.connect(work / "scan.sqlite3")) as db:
        # Keep both the pending work and hard-link identities on disk. Neither
        # Python memory nor a native scan grows with the full collection tree.
        db.execute("PRAGMA cache_size = -8192")
        db.execute("PRAGMA temp_store = FILE")
        db.execute("PRAGMA max_page_count = 1048576")
        db.execute("PRAGMA user_version = 1")
        db.execute(
            "CREATE TABLE entries (path TEXT PRIMARY KEY, parent INTEGER, data TEXT)",
        )
        db.execute("CREATE INDEX parents ON entries(parent)")
        db.execute("CREATE TABLE metadata (name TEXT PRIMARY KEY, data TEXT)")
        db.execute("CREATE TABLE pending (path TEXT PRIMARY KEY)")
        db.execute(
            "CREATE TABLE links (device TEXT, inode TEXT, PRIMARY KEY(device, inode))",
        )
        db.execute("INSERT INTO pending VALUES ('')")

        def put(path, info, record=None):
            relative = path.relative_to(root).as_posix()
            relative = "" if relative == "." else relative
            parent = None
            if relative:
                name = path.parent.relative_to(root).as_posix()
                parent = db.execute(
                    "SELECT rowid FROM entries WHERE path = ?",
                    ("" if name == "." else name,),
                ).fetchone()[0]
            kind = (
                "dir"
                if stat.S_ISDIR(info.st_mode)
                else "file"
                if stat.S_ISREG(info.st_mode)
                else "symlink"
                if stat.S_ISLNK(info.st_mode)
                else "other"
            )
            record = (
                dict(record)
                if record
                else {
                    "type": kind,
                    "disk": info.st_blocks * 512,
                    "apparent": info.st_size,
                    "du": info.st_blocks * 512,
                }
            )
            # Native directory totals overlap across batches. Store their own
            # allocation first, then aggregate children once, from leaves upward.
            if kind == "dir":
                record.update(
                    disk=info.st_blocks * 512,
                    apparent=info.st_size,
                    du=info.st_blocks * 512,
                )
            elif (
                kind == "file"
                and info.st_nlink > 1
                and (record["apparent"] or record["disk"])
            ):
                inserted = db.execute(
                    "INSERT OR IGNORE INTO links VALUES (?, ?)",
                    (str(info.st_dev), str(info.st_ino)),
                ).rowcount
                if not inserted:
                    record.update(disk=0, apparent=0, du=0)
            record.pop("path", None)
            record.pop("mtime", None)
            record.update(entries=1, errors=0)
            db.execute(
                "INSERT INTO entries VALUES (?, ?, ?)",
                (relative, parent, json.dumps(record, separators=(",", ":"))),
            )
            progress["entries"] += 1

        while row := db.execute(
            "SELECT path FROM pending ORDER BY rowid DESC LIMIT 1",
        ).fetchone():
            path = root / row[0]
            report(path, force=True)
            info = path.lstat()
            put(path, info)
            found = {path: info}
            leaf = True
            # ArchiveBox already shards its archive into small directories.
            # Read exactly this level, without recursively probing descendants
            # and then reading the same ancestors again to split the work.
            with os.scandir(path) as children:
                for child in children:
                    report(path)
                    entry = Path(child.path)
                    if entry == work:
                        # A native scan must not include its own growing index.
                        leaf = False
                        continue
                    info = child.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        leaf = False
                        db.execute(
                            "INSERT INTO pending VALUES (?)",
                            (entry.relative_to(root).as_posix(),),
                        )
                    elif leaf and len(found) < batch_size:
                        found[entry] = info
                    else:
                        leaf = False
                        put(entry, info)
                    if not leaf:
                        for file, metadata in found.items():
                            if file != path:
                                put(file, metadata)
                        found.clear()
            if not leaf:
                # The excluded scratch directory may be the last entry; flush
                # any files buffered before it without handing that tree to dfdu.
                for file, metadata in found.items():
                    if file != path:
                        put(file, metadata)
                found.clear()
            if leaf:
                # Only a leaf directory goes to dfdu: its immediate entries are
                # the complete native job, with no nested traversal to fan out.
                report(path, force=True)
                batch = work / "batch.sqlite3"
                native_scan(
                    path,
                    binary,
                    batch,
                    timeout=max(0.01, timeout - (time.monotonic() - started)),
                    threads=threads,
                    max_entries=batch_size,
                    lock_fd=lock_fd,
                )
                with closing(connect(batch)) as source:
                    count = 0
                    for relative, data in source.execute(
                        "SELECT path, data FROM entries ORDER BY rowid",
                    ):
                        entry = path / relative
                        if entry not in found:
                            raise ValueError("Directory changed during storage scan")
                        if relative:
                            put(entry, found[entry], json.loads(data))
                        count += 1
                    if count != len(found):
                        raise ValueError("Directory changed during storage scan")
                batch.unlink()
            # The queue is a stack so each subtree finishes before another is
            # opened. Cancellation is checked before the next directory starts.
            progress["batches"] += 1
            db.execute("DELETE FROM pending WHERE path = ?", (row[0],))
            db.commit()
            report(path, force=True)

        # Parents are inserted before children, so reverse rowid order gives a
        # disk-backed postorder without a Python tree or a recursive SQL stack.
        for (rowid,) in db.execute("SELECT rowid FROM entries ORDER BY rowid DESC"):
            parent, raw = db.execute(
                "SELECT parent, data FROM entries WHERE rowid = ?",
                (rowid,),
            ).fetchone()
            record = json.loads(raw)
            if parent is not None:
                raw_parent = db.execute(
                    "SELECT data FROM entries WHERE rowid = ?",
                    (parent,),
                ).fetchone()[0]
                aggregate = json.loads(raw_parent)
                for key in ("disk", "apparent", "du", "entries", "errors"):
                    aggregate[key] += record[key]
                db.execute(
                    "UPDATE entries SET data = ? WHERE rowid = ?",
                    (json.dumps(aggregate, separators=(",", ":")), parent),
                )
            report(root)
        totals = json.loads(
            db.execute("SELECT data FROM entries WHERE path = ''").fetchone()[0],
        )
        summary = {
            "complete": True,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "totals": {
                key: totals[key]
                for key in ("disk", "apparent", "du", "entries", "errors")
            },
        }
        db.executemany(
            "INSERT INTO metadata VALUES (?, ?)",
            [
                ("summary", json.dumps(summary)),
                ("capacity", json.dumps(shutil.disk_usage(root)._asdict())),
            ],
        )
        for metric in ("disk", "apparent"):
            db.execute(
                f"CREATE INDEX parent_{metric} ON entries(parent, json_extract(data, '$.{metric}') DESC)",
            )
            db.execute(
                f"CREATE INDEX files_{metric} ON entries(json_extract(data, '$.type'), json_extract(data, '$.{metric}') DESC)",
            )
        db.execute("DROP TABLE pending")
        db.execute("DROP TABLE links")
        db.execute("DROP INDEX parents")
        db.commit()
        report(root, force=True)
    os.chmod(work / "scan.sqlite3", 0o600)


if __name__ == "__main__":
    root_arg, binary_arg, work_arg, directory_arg = map(Path, sys.argv[1:5])
    timeout_arg = float(sys.argv[5])
    threads_arg, batch_arg, memory_arg = map(int, sys.argv[6:9])
    try:
        # Linux enforces this before allocations, unlike an RSS sampler. macOS
        # does not enforce RLIMIT_AS; the supervising process checks group RSS.
        if sys.platform == "linux":
            resource.setrlimit(
                resource.RLIMIT_AS,
                (memory_arg * 4 * 1024**2, memory_arg * 4 * 1024**2),
            )
        resource.setrlimit(resource.RLIMIT_FSIZE, (4 * 1024**3, 4 * 1024**3))
        resource.setrlimit(
            resource.RLIMIT_CPU,
            (int(timeout_arg) + 1, int(timeout_arg) + 1),
        )
        inventory(
            root_arg,
            binary_arg,
            work_arg,
            directory_arg,
            timeout_arg,
            threads_arg,
            batch_arg,
            int(sys.argv[9]) if int(sys.argv[9]) >= 0 else None,
        )
    except Exception as error:
        (work_arg / "error.txt").write_text(str(error))
        sys.exit(1)
