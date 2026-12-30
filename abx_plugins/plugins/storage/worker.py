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
from abx_plugins.plugins.storage.scan import (
    LEVELS,
    connect,
    directory_level,
    native_scan,
    snapshot_root,
)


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
        "complete": False,
    }
    last_report = 0
    directory_started = started
    progress["index"] = work.name

    def report(path, *, force=False):
        nonlocal last_report
        if (directory / "cancel").exists():
            raise InterruptedError("Scan cancelled")
        now = time.monotonic()
        if now - directory_started >= timeout:
            raise TimeoutError("Storage scan timed out")
        if force or now - last_report >= 0.25:
            progress.update(
                path=str(path.relative_to(root)),
                elapsed_ms=int((now - started) * 1000),
            )
            write_text_atomic(directory / "progress.json", json.dumps(progress))
            last_report = now

    resume = (work / "scan.sqlite3").exists()
    with closing(sqlite3.connect(work / "scan.sqlite3")) as db:
        # Keep both the pending work and hard-link identities on disk. Neither
        # Python memory nor a native scan grows with the full collection tree.
        # Grouping reads must never block directory commits. This disposable
        # cache is local to TMP_DIR; WAL lets readers use the committed pages
        # while this single worker appends new ones.
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA synchronous = NORMAL")
        db.execute("PRAGMA cache_size = -8192")
        db.execute("PRAGMA temp_store = FILE")
        db.execute("PRAGMA max_page_count = 1048576")
        if not resume:
            db.execute("PRAGMA user_version = 1")
            db.execute(
                "CREATE TABLE entries (path TEXT PRIMARY KEY, parent INTEGER, data TEXT)",
            )
            db.execute("CREATE INDEX parents ON entries(parent)")
            for metric in ("disk", "apparent"):
                db.execute(
                    f"CREATE INDEX parent_{metric} ON entries(parent, json_extract(data, '$.{metric}') DESC)",
                )
                db.execute(
                    f"CREATE INDEX files_{metric} ON entries(json_extract(data, '$.type'), json_extract(data, '$.{metric}') DESC)",
                )
            db.execute("CREATE TABLE metadata (name TEXT PRIMARY KEY, data TEXT)")
            db.execute(
                "CREATE TABLE pending (path TEXT PRIMARY KEY, depth INTEGER, snapshot INTEGER, priority INTEGER, probe INTEGER)",
            )
            db.execute(
                "CREATE INDEX pending_order ON pending(snapshot, priority, depth)",
            )
            db.execute(
                "CREATE TABLE links (device TEXT, inode TEXT, PRIMARY KEY(device, inode))",
            )
        metrics = (
            "disk",
            "apparent",
            "du",
            "entries",
            "errors",
            "pending",
            "snapshots",
            "sampled",
            "snapshot_disk",
            "snapshot_apparent",
            "sampled_disk",
            "sampled_apparent",
        )
        samples: dict[str, Any] = {
            "count": 0,
            "disk": 0,
            "apparent": 0,
            "plugins": {},
            "directories": {},
        }
        if resume:
            # SQLite rolls back an interrupted directory. Its last committed
            # queue, totals, samples and hard-link identities are still exact.
            saved = dict(db.execute("SELECT name, data FROM metadata"))
            samples = json.loads(saved["samples"])
            progress = json.loads(saved["progress"])
            started -= progress["elapsed_ms"] / 1000
            capacity = json.loads(saved["capacity"])
        else:
            capacity = shutil.disk_usage(root)._asdict()

        def enqueue(path):
            relative = path.relative_to(root).as_posix()
            relative = "" if relative == "." else relative
            db.execute(
                "INSERT INTO pending VALUES (?, ?, ?, ?, ?)",
                (
                    relative,
                    len(path.parts) - len(root.parts),
                    int(snapshot_root(path) == path),
                    0
                    if relative == "archive" or relative.startswith("archive/")
                    else 1,
                    int(directory_level(path) is not None),
                ),
            )

        def add(target, values):
            for key in metrics:
                target[key] = target.get(key, 0) + values.get(key, 0)
            for level, count in values.get("remaining", {}).items():
                remaining = target.setdefault("remaining", {})
                remaining[level] = remaining.get(level, 0) + count
                if remaining[level] == 0:
                    del remaining[level]

        def save_progress():
            totals = json.loads(
                db.execute("SELECT data FROM entries WHERE path = ''").fetchone()[0],
            )
            progress["elapsed_ms"] = int((time.monotonic() - started) * 1000)
            db.executemany(
                "INSERT OR REPLACE INTO metadata VALUES (?, ?)",
                [
                    (
                        "summary",
                        json.dumps(
                            {
                                "complete": not totals["pending"],
                                "elapsed_ms": int((time.monotonic() - started) * 1000),
                                "totals": {
                                    key: totals[key]
                                    for key in (
                                        "disk",
                                        "apparent",
                                        "du",
                                        "entries",
                                        "errors",
                                    )
                                },
                            },
                        ),
                    ),
                    ("progress", json.dumps(progress)),
                    ("samples", json.dumps(samples)),
                    ("capacity", json.dumps(capacity)),
                ],
            )
            db.commit()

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
            # allocation first, then add each completed directory batch once.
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
            if kind == "dir":
                record.update(pending=1, snapshots=int(snapshot_root(path) == path))
                level = directory_level(path)
                if level is not None and level != "snapshot":
                    record["remaining"] = {level: 1}
            if snapshot_root(path) is not None:
                record.update(
                    snapshot_disk=record["disk"],
                    snapshot_apparent=record["apparent"],
                )
            db.execute(
                "INSERT INTO entries VALUES (?, ?, ?)",
                (relative, parent, json.dumps(record, separators=(",", ":"))),
            )
            progress["entries"] += 1
            return record

        if not resume:
            put(root, root.lstat())
            enqueue(root)
            save_progress()
        report(root, force=True)
        probe = None
        breadth = 32
        while True:
            row = None
            if probe is not None:
                # A probe is still serial shallow listings. Only its scheduling
                # is depth-first; no recursive remote refresh or native fan-out.
                prefix = probe + "/" if probe else ""
                row = db.execute(
                    "SELECT path FROM pending WHERE path = ? OR (path >= ? AND path < ?) ORDER BY depth DESC, rowid DESC LIMIT 1",
                    (probe, prefix, prefix + "\uffff"),
                ).fetchone()
                if row is None:
                    probe = None
            if row is None:
                row = db.execute(
                    "SELECT path FROM pending WHERE snapshot = 0 ORDER BY priority, depth, rowid LIMIT 1",
                ).fetchone()
                if breadth >= 32 or row is None:
                    # Interleave probes with breadth-first discovery, spreading
                    # the first 1000 samples across the snapshots found so far.
                    order = "random()" if samples["count"] < 1000 else "rowid"
                    candidate = db.execute(
                        f"SELECT path FROM pending WHERE probe = 1 ORDER BY {order} LIMIT 1",
                    ).fetchone()
                    if candidate is not None:
                        row = candidate
                        probe = row[0]
                        breadth = 0
                if row is None:
                    break
            if probe is None:
                breadth += 1
            path = root / row[0]
            directory_started = time.monotonic()
            report(path, force=True)
            info = path.lstat()
            delta: dict[str, Any] = {"pending": -1}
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
                        add(delta, put(entry, info))
                        enqueue(entry)
                    elif leaf and len(found) < batch_size:
                        found[entry] = info
                    else:
                        leaf = False
                        add(delta, put(entry, info))
                    if not leaf:
                        for file, metadata in found.items():
                            if file != path:
                                add(delta, put(file, metadata))
                        found.clear()
            if not leaf:
                # The excluded scratch directory may be the last entry; flush
                # any files buffered before it without handing that tree to dfdu.
                for file, metadata in found.items():
                    if file != path:
                        add(delta, put(file, metadata))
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
                    timeout=max(0.01, timeout - (time.monotonic() - directory_started)),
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
                            add(delta, put(entry, found[entry], json.loads(data)))
                        count += 1
                    if count != len(found):
                        raise ValueError("Directory changed during storage scan")
                batch.unlink()
            level = directory_level(path)
            if level is not None and level != "snapshot":
                # Listing one branch replaces its extrapolated child count with
                # the observed count, even while most sibling branches are unknown.
                next_level = LEVELS[LEVELS.index(level) + 1]
                observations = samples["directories"].setdefault(
                    level,
                    {"count": 0, "children": 0},
                )
                observations["count"] += 1
                observations["children"] += (
                    delta.get("snapshots", 0)
                    if next_level == "snapshot"
                    else delta.get("remaining", {}).get(next_level, 0)
                )
                delta.setdefault("remaining", {})[level] = -1
            # Commit complete directory batches and their ancestor totals
            # together. Readers see a consistent growing tree, never half a
            # native batch, and final aggregation needs no second full pass.
            current = row[0]
            while True:
                parent, raw = db.execute(
                    "SELECT parent, data FROM entries WHERE path = ?",
                    (current,),
                ).fetchone()
                record = json.loads(raw)
                add(record, delta)
                if (
                    snapshot_root(root / current) == root / current
                    and record["pending"] == 0
                ):
                    completed = {
                        "sampled": 1,
                        "sampled_disk": record["disk"],
                        "sampled_apparent": record["apparent"],
                    }
                    add(record, completed)
                    add(delta, completed)
                    if samples["count"] < 1000:
                        samples["count"] += 1
                        for metric in ("disk", "apparent"):
                            samples[metric] += record[metric]
                        snapshot_id = db.execute(
                            "SELECT rowid FROM entries WHERE path = ?",
                            (current,),
                        ).fetchone()[0]
                        for child_path, child_raw in db.execute(
                            "SELECT path, data FROM entries WHERE parent = ?",
                            (snapshot_id,),
                        ):
                            child = json.loads(child_raw)
                            if child["type"] == "dir":
                                plugin = samples["plugins"].setdefault(
                                    Path(child_path).name,
                                    {"count": 0, "disk": 0, "apparent": 0},
                                )
                                plugin["count"] += 1
                                for metric in ("disk", "apparent"):
                                    plugin[metric] += child[metric]
                db.execute(
                    "UPDATE entries SET data = ? WHERE path = ?",
                    (json.dumps(record, separators=(",", ":")), current),
                )
                if parent is None:
                    break
                current = db.execute(
                    "SELECT path FROM entries WHERE rowid = ?",
                    (parent,),
                ).fetchone()[0]
            progress["batches"] += 1
            progress["samples"] = samples["count"]
            db.execute("DELETE FROM pending WHERE path = ?", (row[0],))
            save_progress()
            report(path, force=True)
            if probe is not None and snapshot_root(path) is None:
                # Before reaching a snapshot, descend through just one sampled
                # child per level. Do not exhaust an entire user/day as a probe.
                prefix = row[0] + "/" if row[0] else ""
                candidate = db.execute(
                    "SELECT path FROM pending WHERE probe = 1 AND depth = ? AND path >= ? AND path < ? ORDER BY random() LIMIT 1",
                    (len(path.parts) - len(root.parts) + 1, prefix, prefix + "\uffff"),
                ).fetchone()
                probe = candidate[0] if candidate else None

        db.commit()
        progress["complete"] = True
        report(root, force=True)
    os.chmod(work / "scan.sqlite3", 0o600)


if __name__ == "__main__":
    root_arg, binary_arg, work_arg, directory_arg = map(Path, sys.argv[1:5])
    timeout_arg = float(sys.argv[5])
    threads_arg, batch_arg, memory_arg = map(int, sys.argv[6:9])
    try:
        # Linux enforces this before allocations, unlike an RSS sampler. macOS
        # does not enforce RLIMIT_AS; the supervising process checks group RSS.
        limits = {resource.RLIMIT_FSIZE: 4 * 1024**3}
        if sys.platform == "linux":
            limits[resource.RLIMIT_AS] = memory_arg * 4 * 1024**2
        for kind, ceiling in limits.items():
            # A service can impose tighter limits. Raising its hard limit
            # requires privileges, and raising its soft limit defeats policy.
            soft, hard = resource.getrlimit(kind)
            if hard == resource.RLIM_INFINITY or hard > ceiling:
                if soft == resource.RLIM_INFINITY or soft > ceiling:
                    soft = ceiling
                resource.setrlimit(kind, (soft, ceiling))
        # Yield CPU to captures and HTTP workers. Wall-clock limits apply to
        # each directory, so steady progress on a large collection can finish.
        try:
            os.nice(10)
        except PermissionError:
            # A service may prohibit even a voluntary priority reduction.
            pass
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
        # Either process can reach the deadline first. Preserve the timeout
        # exit status so the supervisor reports the same failure in both cases.
        sys.exit(124 if isinstance(error, TimeoutError) else 1)
