"""Reuse completed downloads from the host's eligible snapshots."""

import ctypes
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Mapping
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from .hash_inventory import read_inventory
from .utils import PLUGINS_DIR, _load_schema, write_text_atomic


def cache_filename(persona, identifier, *options) -> str:
    # The host can nominate an old acquisition for a fresh access check even
    # after many more recent captures. URLs and options stay out of filenames.
    key = json.dumps([persona, identifier, options])
    return hashlib.sha256(key.encode()).hexdigest() + ".json"


def cached_snapshot_dirs(config, url: str, providers):
    """Return untrusted locations for the host's scoped query, never authorization."""
    # Cache identity follows the provider's download options. Asking discovered
    # modules for it keeps this helper independent of specific plugins and SDKs.
    for plugin, provider in providers.items():
        prefix = plugin.upper()
        if not config.get(f"{prefix}_ENABLED") or not config.get(f"{prefix}_CACHE_TTL"):
            continue
        if not hasattr(provider, "cache_key"):
            continue
        # A provider can be unavailable in a partially configured
        # collection. Its missing options must not discard other candidates.
        try:
            identifier, options = provider.cache_key(config, url)
        except (KeyError, TypeError, ValueError):
            continue
        if not identifier:
            continue
        entry = (
            Path(config["PLUGIN_CACHE_DIR"])
            / plugin
            / cache_filename(config.get("ACTIVE_PERSONA"), identifier, *options)
        )
        try:
            if entry.is_symlink() or entry.parent.is_symlink():
                continue
            record = json.loads(entry.read_text())
            yield record["snapdir"]
            yield from record.get("previous", {})
        except (KeyError, TypeError, ValueError, OSError):
            continue


@lru_cache(maxsize=8)
def _shared_roots(data: str, candidates: str) -> frozenset[Path]:
    return frozenset(
        Path(data) / hint["snapdir"]
        for hint in json.loads(candidates)
        if hint.get("shared") is True
    )


# Only installed downloaders that own a cache key may share files. Never
# infer this permission from a snapshot directory, config value or symlink
# controlled by captured content. The host still scopes every candidate.
_CACHE_OWNERS = frozenset(
    path.parent.name
    for path in Path(__file__).parent.parent.glob("*/download_cache.py")
    if path.parent != Path(__file__).parent
    and not path.is_symlink()
    and not path.parent.is_symlink()
)


@lru_cache(maxsize=1)
def _inventory_paths():
    # Hooks run without the host catalog. Read the installed declarations once,
    # only when a download actually has a previous snapshot to consult.
    return tuple(
        Path(config.parent.name) / output["contentUrl"]
        for config in PLUGINS_DIR.glob("*/config.json")
        for output in _load_schema(config).get("canonical_outputs", ())
        if output.get("name") == "file_inventory" and output.get("contentUrl")
    )


def _shared_inventory(root):
    for relative in _inventory_paths():
        path = root / relative
        # Both cache lookups must reject redirected inventories and markers.
        if any(
            marker.resolve(strict=True) != marker
            for marker in (path, path.with_suffix(".sha256"))
        ):
            return None
        inventory = read_inventory(path, verify=True)
        if inventory is not None:
            return inventory
    return None


def shared_file_metadata(path: Path, env: Mapping[str, str]):
    """Only a direct reference to the same inventoried plugin file can cross snapshots."""
    try:
        plugin = path.parent.name
        if plugin not in _CACHE_OWNERS or path.name.startswith((".", "on_Snapshot__")):
            return None
        data = Path(env["DATA_DIR"]).resolve(strict=True)
        roots = _shared_roots(str(data), env["CACHE_CANDIDATES"])
        if not roots:
            return None
        source = path
        if path.is_symlink():
            link = path.readlink()
            if link.is_absolute() or path.parent.resolve(strict=True) != path.parent:
                return None
            source = Path(os.path.normpath(path.parent / link))
        root = source.parents[1]
        if (
            root not in roots
            or not root.is_relative_to(data)
            or source != root / plugin / path.name
            or source.resolve(strict=True) != source
            or not source.is_file()
        ):
            return None
        inventory = _shared_inventory(root)
        entry = (inventory or {}).get(f"{plugin}/{path.name}")
        if (
            entry
            and entry.get("hash")
            and not entry["is_dir"]
            and entry["size"] == source.stat().st_size
        ):
            return entry
    except (
        AttributeError,
        IndexError,
        KeyError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
    ):
        pass
    return None


# Hooks run in their own process. Avoid creating an empty object per failed
# FICLONE and retrying an unsupported operation thousands of times per feed.
_unsupported: set[tuple[int, int, str]] = set()


def share_file(source: Path, staged: Path, destination: Path) -> None:
    """Stage a private clone or a link to a retained download, preserving fetch time."""
    devices = source.stat().st_dev, staged.parent.stat().st_dev
    if (*devices, "clone") not in _unsupported:
        try:
            if sys.platform == "darwin":
                libc = ctypes.CDLL(None, use_errno=True)
                if libc.clonefile(os.fsencode(source), os.fsencode(staged), 0):
                    raise OSError(ctypes.get_errno(), "clonefile")
            elif sys.platform == "linux":
                import fcntl

                with source.open("rb") as src, staged.open("xb") as dst:
                    fcntl.ioctl(dst.fileno(), 0x40049409, src.fileno())  # FICLONE
            else:
                raise OSError("clone unavailable")
            shutil.copystat(source, staged)
            return
        except OSError:
            staged.unlink(missing_ok=True)
            _unsupported.add((*devices, "clone"))
    if (*devices, "link") not in _unsupported:
        try:
            os.link(source, staged)
            return
        except OSError:
            _unsupported.add((*devices, "link"))
    # Object stores can support only relative links. Older hosts sanitize
    # cross-snapshot links, so require explicit support and a sealed inventory.
    if shared_file_metadata(source, os.environ):
        try:
            staged.symlink_to(os.path.relpath(source, destination.parent))
            return
        except OSError:
            pass
    shutil.copy2(source, staged)


def detach_shared_files(output: Path) -> None:
    # A retry may rewrite an existing media file or sidecar in place. Give
    # the downloader its own inode before it can change a previous capture.
    for path in output.iterdir():
        if path.is_symlink():
            path.unlink()
        elif path.is_file() and path.stat().st_nlink > 1:
            with tempfile.TemporaryDirectory(dir=output) as temp:
                private = Path(temp) / path.name
                shutil.copy2(path, private)
                private.replace(path)


class DownloadCache:
    def __init__(self, output: Path, ttl: int, identifier: str, *options):
        self.output = output
        self.ttl = ttl
        self.entry: Path | None = None
        self.feed = False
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
        self.entry = directory / cache_filename(
            os.environ.get("ACTIVE_PERSONA"),
            identifier,
            *options,
        )

    @classmethod
    def for_media(cls, output: Path, config, key):
        # The capture and the host must hash exactly the same options.
        # Only the downloader knows which format/size settings change bytes.
        identifier, options = key
        args = options[0]
        plugin = output.name.upper()
        ttl = getattr(config, f"{plugin}_CACHE_TTL")
        if any(
            arg
            in {
                "--no-download-archive",
                "--simulate",
                "-s",
                "--skip-download",
                "--no-download",
            }
            for arg in args
        ):
            ttl = 0
        cache = cls(output, ttl, identifier, *options)
        # Native archives must see the live feed even on a cache hit. Merge
        # retained files only after the downloader has finished writing new ones.
        cache.feed = any(
            arg == "--download-archive" or "archive=" in arg for arg in args
        )
        return cache

    def remember(self, files: list[Path], previous: list[Path] | None = None) -> None:
        """Record original files once. Cache hits must never extend their lifetime."""
        if not self.entry or not (files or previous):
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
            if sizes and not next(iter(sizes.values())):
                return
            origins = {}
            if sizes:
                origins[str(self.output.parent.relative_to(self.data))] = sizes
            # Retain original locations across incremental feed updates. Never
            # chain symlinks through a snapshot which might later be removed.
            if previous:
                for path in previous:
                    if path.name not in sizes:
                        directory = str(path.parents[1].relative_to(self.data))
                        origins.setdefault(directory, {})[path.name] = (
                            path.stat().st_size
                        )
            first = next(iter(origins))
            record = {"snapdir": first, "files": origins.pop(first)}
            if origins:
                record["previous"] = origins
            self.entry.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write_text_atomic(self.entry, json.dumps(record))
        except (OSError, ValueError):
            return

    def _feed_files(self) -> list[Path]:
        """Recover a native archive created before file locations were cached."""
        files = {}
        for hint in json.loads(os.environ.get("CACHE_CANDIDATES", "[]")):
            if not hint.get("same_schedule"):
                continue
            try:
                age = (
                    time.time() - datetime.fromisoformat(hint["created_at"]).timestamp()
                )
                if age < 0 or (self.ttl != -1 and age > self.ttl):
                    continue
                root = self.data / hint["snapdir"]
                if (
                    not root.is_relative_to(self.data)
                    or root.resolve(strict=True) != root
                ):
                    continue
                inventory = _shared_inventory(root) or {}
                for name, meta in inventory.items():
                    path = root / name
                    if (
                        path.parent != root / self.output.name
                        or path.name.startswith((".", "on_Snapshot__"))
                        or not meta["hash"]
                    ):
                        continue
                    if (
                        path.name not in files
                        and path.resolve(strict=True) == path
                        and path.is_file()
                        and path.stat().st_size == meta["size"]
                    ):
                        files[path.name] = path
            except (KeyError, ValueError, RuntimeError, OSError):
                continue
        # A skipped gallery may have written only info.json. Never report a
        # sidecar as the primary media from that run.
        media = [
            f
            for f in files.values()
            if f.suffix.lower()
            not in {".json", ".txt", ".description", ".vtt", ".log", ".part"}
        ]
        if not media:
            return []
        return [media[0], *(f for f in files.values() if f != media[0])]

    def lookup(self) -> list[Path]:
        if not self.entry:
            return []
        try:
            if self.feed and not self.entry.exists():
                files = self._feed_files()
                if files:
                    # Backfill the local hint once for pre-cache native archives.
                    self.remember([], files)
                return files
            age = time.time() - self.entry.stat().st_mtime
            if (
                self.entry.is_symlink()
                or age < 0
                or (self.ttl != -1 and age > self.ttl)
            ):
                return []
            record = json.loads(self.entry.read_text())
            # The host rechecks visibility and ownership on each run. A cache
            # entry alone must never grant access to another snapshot's files.
            hints = json.loads(os.environ.get("CACHE_CANDIDATES", "[]"))
            allowed = {hint["snapdir"] for hint in hints}
            files = []
            for snapdir, sizes in [
                (record["snapdir"], record["files"]),
                *record.get("previous", {}).items(),
            ]:
                if snapdir not in allowed:
                    continue
                source = self.data / snapdir / self.output.name
                if (
                    source == self.output
                    or not source.is_relative_to(self.data)
                    or source.resolve(strict=True) != source
                ):
                    return []
                for name, size in sizes.items():
                    path = source / name
                    if (
                        path.name != name
                        or name.startswith((".", "on_Snapshot__"))
                        or path.is_symlink()
                        or not path.is_file()
                        or path.stat().st_size != size
                    ):
                        return []
                    files.append(path)
            return files
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            return []

    def restore(self, downloads: list[Path] | None = None) -> list[Path]:
        if self.feed and downloads is None:
            return []
        files = self.lookup()
        if downloads:
            self.remember(downloads, files)
        if not files:
            return []
        try:
            with tempfile.TemporaryDirectory(dir=self.output) as temp:
                staging = Path(temp)
                for source in files:
                    destination = self.output / source.name
                    if self.feed and destination.exists():
                        continue
                    share_file(source, staging / source.name, destination)
                for staged in staging.iterdir():
                    staged.replace(self.output / staged.name)
            return [self.output / path.name for path in files]
        except OSError:
            return []
