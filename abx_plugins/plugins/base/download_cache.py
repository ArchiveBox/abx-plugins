"""Reuse completed downloads from the host's eligible snapshots."""

import hashlib
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

from .utils import write_text_atomic


class DownloadCache:
    def __init__(self, output: Path, ttl: int, identifier: str, *options):
        self.output = output
        self.ttl = ttl
        self.entry: Path | None = None
        self.same_schedule = False
        root = os.environ.get("PLUGIN_CACHE_DIR")
        data = os.environ.get("DATA_DIR")
        if not ttl or not root or not data:
            return
        self.data = Path(data).resolve()
        directory = Path(root) / output.name
        if directory.is_symlink() or not output.is_relative_to(self.data):
            return
        # Hash provider options and identity so a changed format or persona
        # gets a fresh download. Never store credentials or URLs in cache keys.
        key = json.dumps([os.environ.get("ACTIVE_PERSONA"), identifier, options])
        self.entry = directory / (hashlib.sha256(key.encode()).hexdigest() + ".json")

    @classmethod
    def for_media(cls, output: Path, config, url: str, *options):
        plugin = output.name.upper()
        args = [
            *getattr(config, f"{plugin}_ARGS"),
            *getattr(config, f"{plugin}_ARGS_EXTRA"),
        ]
        ttl = getattr(config, f"{plugin}_CACHE_TTL")
        # Native download archives must see the live feed on every run so new
        # items are discovered even if the previous capture is recent.
        if any(
            arg
            in {
                "--download-archive",
                "--no-download-archive",
                "--simulate",
                "-s",
                "--skip-download",
                "--no-download",
            }
            or "archive=" in arg
            for arg in args
        ):
            ttl = 0
        return cls(output, ttl, url, args, *options)

    def remember(self, files: list[Path]) -> None:
        """Record original files once. Cache hits must never extend their lifetime."""
        if not self.entry or not files:
            return
        try:
            sizes = {}
            for path in files:
                path = path.absolute()
                if (
                    path.parent != self.output
                    or path.is_symlink()
                    or not path.is_file()
                ):
                    return
                sizes[path.name] = path.stat().st_size
            record = {
                "snapdir": str(self.output.parent.relative_to(self.data)),
                "files": sizes,
            }
            if not sizes or not next(iter(sizes.values())):
                return
            self.entry.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_text_atomic(self.entry, json.dumps(record))
        except (OSError, ValueError):
            # A read-only or full local cache cannot invalidate a saved download.
            return

    def lookup(self) -> list[Path]:
        if not self.entry:
            return []
        try:
            if (
                self.entry.is_symlink()
                or not 0 <= time.time() - self.entry.stat().st_mtime <= self.ttl
            ):
                return []
            record = json.loads(self.entry.read_text())
            # The host rechecks visibility and ownership on each run. A cache
            # entry alone must never grant access to another snapshot's files.
            hints = json.loads(os.environ.get("CACHE_CANDIDATES", "[]"))
            snapdir = record["snapdir"]
            hint = next((item for item in hints if item["snapdir"] == snapdir), None)
            if not hint:
                return []
            source = self.data / snapdir / self.output.name
            if (
                source == self.output
                or not source.is_relative_to(self.data)
                or source.resolve(strict=True) != source
            ):
                return []
            files = []
            for name, size in record["files"].items():
                path = source / name
                if (
                    path.name != name
                    or path.is_symlink()
                    or not path.is_file()
                    or path.stat().st_size != size
                ):
                    return []
                files.append(path)
            self.same_schedule = bool(files) and hint.get("same_schedule") is True
            return files
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            return []

    def restore(self) -> list[Path]:
        # Keep each snapshot independently playable on object stores. Stage all
        # files before publication so a stale source cannot truncate prior output.
        files = self.lookup()
        if not files or self.same_schedule:
            return []
        try:
            with tempfile.TemporaryDirectory(dir=self.output) as temp:
                staging = Path(temp)
                for source in files:
                    shutil.copyfile(source, staging / source.name)
                for source in files:
                    (staging / source.name).replace(self.output / source.name)
            return [self.output / path.name for path in files]
        except OSError:
            return []
