"""Publish selected snapshots from the supervised peers worker."""

import json
import logging
import subprocess
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from zipfile import ZipFile

from django.conf import settings
from django.core.cache import caches
from django.db import close_old_connections, connections, transaction
from django.apps import apps
from django.db.models import Prefetch, Q
from django.utils import timezone

from . import bittorrent, bookmarks, browsertrix, raindrop
from .state import state

ROOT = Path(__file__).parent
logger = logging.getLogger(__name__)


def destination(adapter, *, authenticated, trackers=()):
    if authenticated and adapter in bookmarks.TITLES:
        return f"Send URLs, titles and tags to {bookmarks.TITLES[adapter]}"
    if authenticated and adapter == "browsertrix":
        return "Upload WACZ recordings with URLs, titles and tags"
    if adapter == "kiwix":
        return "ArchiveBox builds a local ZIM with public URLs, titles and tags."
    if adapter == "bittorrent" or adapter in trackers:
        return "Seed public URLs, titles and tags as JSONL on this tracker"
    return ""


def capability(peer, trackers):
    if (
        peer.adapter in trackers
        and peer.addresses[0] not in trackers[peer.adapter].urls
    ):
        return ""
    return destination(
        peer.adapter,
        authenticated=bool(peer.api_key),
        trackers=trackers,
    )


def public_only(adapter):
    return adapter not in ("browsertrix", *bookmarks.TITLES)


def metadata(snapshot) -> dict[str, Any]:
    # The full snapshot serializer includes local paths, persona and owner
    # information. Use only the fields explicitly offered on the card.
    return dict(
        type="Snapshot",
        url=snapshot.url,
        title=snapshot.title or "",
        tags=sorted(tag.name for tag in snapshot.tags.all()),
        bookmarked_at=snapshot.bookmarked_at.isoformat(),
    )


def records(matches, *, include_files=False):
    # Tag renames and bulk edits can change membership without touching
    # Snapshot.modified_at. Reconcile the live selection in bounded pages.
    query = matches.exclude(status="deleting").filter(
        Q(url__startswith="https://") | Q(url__startswith="http://"),
    )
    query = (
        query.only("url", "title", "bookmarked_at", "status")
        .order_by("pk")
        .prefetch_related("tags")
    )
    if include_files:
        # Fetch only primary outputs. In particular, per-request resource
        # inventories can contain thousands of unrelated responses.
        results = (
            apps.get_model("core.ArchiveResult")
            .objects.filter(
                status="succeeded",
                output_str__iregex=r"^[^/]+/[^/]+\.(html?|xhtml|png|jpe?g|webp|mhtml|pdf|wacz)$",
            )
            .only("snapshot_id", "plugin", "output_files", "output_str", "output_json")
            .order_by("-end_ts", "pk")
        )
        query = (
            query.select_related("crawl__created_by")
            .only(
                "url",
                "title",
                "bookmarked_at",
                "status",
                "fs_version",
                "timestamp",
                "created_at",
                "downloaded_at",
                "modified_at",
                "crawl__created_by__username",
            )
            .prefetch_related(
                Prefetch(
                    "archiveresult_set",
                    queryset=results,
                    to_attr="saved_results",
                ),
            )
        )
    while batch := list(query[: 32 if include_files else 256]):
        for snapshot in batch:
            yield snapshot, metadata(snapshot)
        query = query.filter(pk__gt=batch[-1].pk)


def renew(peer):
    # Renew the claim before each request. A slow batch may outlive the
    # poll interval; another server must not start the same upload.
    from .models import Peer

    now = timezone.now()
    if not Peer.objects.filter(
        pk=peer.pk,
        last_seen=peer.last_seen,
        modified_at=peer.modified_at,
    ).update(last_seen=now):
        raise InterruptedError
    # Inbound writes renew inside the transaction. A rollback must leave
    # the original claim available for release in deliver().
    transaction.on_commit(lambda: setattr(peer, "last_seen", now))


def record_digest(record, version=None):
    return sha256(json.dumps([record, version]).encode()).hexdigest()


def save_receipt(receipt, result):
    with NamedTemporaryFile(mode="w", dir=receipt.parent, delete=False) as temp:
        json.dump(result, temp)
    Path(temp.name).replace(receipt)


@contextmanager
def incoming_write(peer):
    # Renew first to serialize with grant edits and avoid upgrading a
    # deferred SQLite read transaction while capture workers are writing.
    with transaction.atomic():
        renew(peer)
        if not authorized(peer):
            raise InterruptedError
        yield


def merge_tags(*, local, previous, remote):
    # Apply only the remote delta. Replacing or unioning the full sets
    # would lose concurrent additions or resurrect locally removed tags.
    return (local - (previous - remote)) | (remote - previous)


def sync_snapshot_tags(peer, snapshot, receipt, previous, remote, version=None):
    from .models import Snapshot

    old = set(previous["tags"])
    if old == remote:
        return
    with incoming_write(peer):
        current = Snapshot.objects.select_for_update().get(
            pk=snapshot.pk,
            url=snapshot.url,
        )
        record = metadata(current)
        local = set(record["tags"])
        merged = merge_tags(local=local, previous=old, remote=remote)
        current.remove_tag_ids(
            list(
                current.tags.filter(name__in=local - merged).values_list(
                    "pk",
                    flat=True,
                ),
            ),
        )
        current.save_tags(merged - local, created_by=peer.folder.owner, append=True)
    # Avoid echoing the incoming edit as a PUT. Keep any concurrent
    # local title, URL or tag edit pending for the outgoing pass.
    if previous["digest"] == record_digest(
        dict(record, tags=previous["tags"]),
        version,
    ):
        previous["digest"] = record_digest(dict(record, tags=sorted(remote)), version)
    previous["tags"] = sorted(remote)
    save_receipt(receipt, previous)


def send(peer, snapshot, record, directory, data):
    # Keep the returned remote ID across restarts. A later change must
    # update the same item, never an arbitrary match from a text search.
    receipt = directory / str(snapshot.pk)
    previous = json.loads(receipt.read_text()) if receipt.exists() else {}
    path = None
    if peer.adapter == "browsertrix":
        if snapshot.status != "sealed" or not (path := browsertrix.recording(snapshot)):
            return False
    version = (path.stat().st_size, path.stat().st_mtime_ns) if path else None
    digest = record_digest(record, version)
    if previous.get("digest") == digest:
        return True

    if peer.adapter == "raindrop" and not raindrop.ready(peer, snapshot, data):
        return False
    # A queued write may have been revoked while another upload was running.
    if not authorized(peer):
        raise InterruptedError
    renew(peer)
    current = peer.selection()[1].filter(pk=snapshot.pk).first()
    if not current or metadata(current) != record:
        return False
    if path:
        result = browsertrix.publish(peer, record, previous, path, data)
    else:
        provider = bookmarks.providers()[peer.adapter]
        options = {"receipt": receipt} if peer.adapter == "karakeep" else {}
        result = provider.publish(peer, record, previous, data, **options)
        result.setdefault("url", record["url"])
    save_receipt(receipt, dict(result, digest=digest))
    return True


def authorized(peer):
    # Check the saved policy again immediately before an external side
    # effect. A folder can be edited independently of its peer.
    from .models import Peer

    config = settings.ARCHIVEBOX_HOST.request_config()
    return (
        config.get("PEERS_ENABLED", True)
        and capability(peer, bittorrent.tracker_plugins(config))
        and Peer.objects.filter(
            pk=peer.pk,
            modified_at=peer.modified_at,
            status="connected",
            folder_id=peer.folder_id,
            folder__rules=peer.folder.rules,
            folder__permissions="private",
            folder__owner_id=peer.folder.owner_id,
            folder__owner__is_active=True,
            folder__owner__is_superuser=True,
            folder__editors=None,
            folder__shared_with=None,
        ).exists()
    )


def publish(peer, config, stop, seeds):
    query, matches = peer.selection()
    incoming = peer.import_after is not None or peer.import_wacz or peer.sync_tags
    if not query and not incoming:
        return {}
    directory = Path(config["DATA_DIR"]) / "peers" / peer.pk.hex
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if public_only(peer.adapter):
        return publish_public(peer, matches, directory, config, seeds)

    # Re-adding the same endpoint with a different token may select an
    # entirely different account. Never reuse the old account's remote IDs.
    directory /= peer.created_at.strftime("%Y%m%d%H%M%S%f")
    directory.mkdir(exist_ok=True)
    data = state()
    result = {}
    if incoming:
        try:
            provider = browsertrix if peer.adapter == "browsertrix" else bookmarks
            provider.receive(peer, directory, data, stop)
            result["received"] = True
        except InterruptedError:
            return {}
        except Exception as exc:
            logger.warning("Peer %s: %s", peer.name, type(exc).__name__)
            result["received"] = False
    sent = failed = pending = 0
    for snapshot, record in records(matches):
        if stop.is_set():
            break
        try:
            if send(peer, snapshot, record, directory, data):
                sent += 1
            else:
                pending += 1
        except InterruptedError:
            return {}
        except Exception as exc:
            # Do not log credentials, the URL, or remote exception text.
            logger.warning("Peer %s: %s", peer.name, type(exc).__name__)
            failed += 1
    return dict(result, sent=sent, failed=failed, pending=pending)


def archived_file(root, name):
    # A successful result may still point to a symlink or an unsafe ZIP
    # member name. Only share named documents directly under their producer.
    path = Path(name)
    if (
        path.is_absolute()
        or len(path.parts) != 2
        or path.as_posix() != name
        or any(part.startswith(".") for part in path.parts)
        or any(char in name for char in "\\:\x00")
        or path.suffix.lower()
        not in {
            ".htm",
            ".html",
            ".xhtml",
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
            ".mhtml",
            ".pdf",
            ".wacz",
        }
    ):
        return None
    path = root / path
    return path if path.is_file() and path.resolve() == path else None


def archived_files(snapshot, *, pages_only):
    # Use the canonical HTML role to prefer the self-contained page. Other
    # documents must be primary outputs, never a directory walk or a log.
    if snapshot.status != "sealed":
        return {}
    root = snapshot.output_dir.resolve()
    pages = []
    files = {}
    for result in snapshot.saved_results:
        name = result.output_str
        if (
            not name.startswith(result.plugin + "/")
            or result.output_file_path(name) != name
        ):
            continue
        path = archived_file(root, name)
        if not path:
            continue
        stat = path.stat()
        if not stat.st_size:
            continue
        source = (str(path), stat.st_size, stat.st_mtime_ns)
        if path.suffix.lower() in (".html", ".htm", ".xhtml"):
            graph = result.output_json
            if not isinstance(graph, dict) or not isinstance(graph.get("@graph"), list):
                continue
            for node in graph["@graph"]:
                if (
                    isinstance(node, dict)
                    and node.get("name") == "html"
                    and node.get("@type") == "MediaObject"
                    and node.get("contentUrl") in (name, path.name)
                    and type(node.get("position")) is int
                ):
                    pages.append((node["position"], name, source))
        elif not pages_only:
            files.setdefault(name, source)
    if pages:
        _, name, source = min(pages)
        files[name] = source
    return files


def write_zip(manifest, target):
    # Local paths and change timestamps are private build inputs. Only the
    # snapshot-relative names and public metadata go into the torrent.
    with ZipFile(target, "w") as archive, manifest.open() as records:
        with archive.open("archivebox.jsonl", "w", force_zip64=True) as index:
            for line in records:
                record = json.loads(line)
                record["files"] = list(record["files"])
                index.write((json.dumps(record, ensure_ascii=False) + "\n").encode())
        records.seek(0)
        for line in records:
            for name, (source, size, modified) in json.loads(line)["files"].items():
                path = Path(source)
                stat = path.stat()
                if path.resolve() != path or (stat.st_size, stat.st_mtime_ns) != (
                    size,
                    modified,
                ):
                    raise ValueError("Archived file changed.")
                archive.write(path, name)


def publish_public(peer, matches, directory, config, seeds):
    # Rebuild on file changes even when the metadata hasn't changed. Never
    # seed a mutable snapshot directory or an unfinished edition.
    zim = peer.adapter == "kiwix"
    include_files = peer.include_files
    target = directory / (
        "archivebox.zim"
        if zim
        else "archivebox.zip"
        if include_files
        else "archivebox.jsonl"
    )
    library = directory / "library.xml"
    marker = directory / "archivebox.sha256"
    digest = sha256()
    selection = sha256()
    count = total = 0
    with NamedTemporaryFile(dir=directory, delete_on_close=False) as output:
        for snapshot, record in records(matches, include_files=include_files):
            if include_files:
                selection.update(
                    json.dumps([str(snapshot.pk), snapshot.status, record]).encode(),
                )
                files = archived_files(snapshot, pages_only=zim)
                record["files"] = {
                    f"archive/{snapshot.pk}/{name}": source
                    for name, source in files.items()
                }
                total += len(files)
            line = (json.dumps(record, ensure_ascii=False) + "\n").encode()
            output.write(line)
            digest.update(line)
            count += 1
        output.close()
        manifest = Path(output.name)
        if not authorized(peer):
            return {}
        if not count:
            return dict(sent=0)
        result = dict(sent=count)
        if include_files:
            result["files"] = total
        if (
            not target.exists()
            or (zim and not library.exists())
            or not marker.exists()
            or marker.read_text() != digest.hexdigest()
        ):
            stop_seed(seeds, peer.pk)
            with (
                NamedTemporaryFile(dir=directory, delete_on_close=False) as product,
                NamedTemporaryFile(dir=directory, delete_on_close=False) as catalog,
            ):
                product.close()
                catalog.close()
                temp = Path(product.name)
                if zim:
                    subprocess.run(
                        [
                            "uv",
                            "run",
                            "--script",
                            ROOT / "zim.py",
                            manifest,
                            temp,
                            catalog.name,
                        ],
                        check=True,
                    )
                elif include_files:
                    write_zip(manifest, temp)
                else:
                    temp = manifest
                if include_files:
                    # Packaging can take minutes. A user may have made a
                    # snapshot private without changing the peer's grant.
                    current = sha256()
                    for snapshot, record in records(peer.selection()[1]):
                        current.update(
                            json.dumps(
                                [str(snapshot.pk), snapshot.status, record],
                            ).encode(),
                        )
                    if current.digest() != selection.digest():
                        return {}
                if not authorized(peer):
                    return {}
                temp.replace(target)
                if zim:
                    Path(catalog.name).replace(library)
                marker.write_text(digest.hexdigest())
        if zim:
            return dict(result, zim=True)
        if peer.pk not in seeds:
            seeds[peer.pk] = bittorrent.seed(peer, target, config)
        process = seeds[peer.pk]
        if process.poll() is not None:
            del seeds[peer.pk]
            raise ValueError("Seeding stopped.")
        info = directory / "info_hash.txt"
        if not info.exists():
            return dict(sent=0, digest="")
        return dict(result, digest=info.read_text().strip())


def stop_seed(seeds, key):
    if process := seeds.pop(key, None):
        process.terminate()
        process.wait()


def unpublish(directory):
    if not directory.is_dir():
        return
    library = directory / "library.xml"
    if library.exists() and (directory / "archivebox.zim").exists():
        # A monitored Kiwix library needs an explicit empty feed to drop
        # an already-open book, even when the underlying file is removed.
        library.write_text('<feed xmlns="http://www.w3.org/2005/Atom"/>')
    for name in (
        "archivebox.zim",
        "archivebox.jsonl",
        "archivebox.zip",
        "archivebox.sha256",
        "info_hash.txt",
    ):
        (directory / name).unlink(missing_ok=True)


def deliver(peer, config, stop, seeds):
    from .models import Peer

    claimed = False
    try:
        # Several servers can serve one collection. Only one may create
        # remote items for this connection. Claim with a short compare-and-
        # swap; no database transaction spans network I/O.
        if not public_only(peer.adapter):
            now = timezone.now()
            if peer.last_seen and now - peer.last_seen < timedelta(minutes=5):
                return
            if not Peer.objects.filter(
                pk=peer.pk,
                last_seen=peer.last_seen,
                modified_at=peer.modified_at,
            ).update(last_seen=now):
                return
            peer.last_seen = now
            claimed = True
        result = publish(peer, config, stop, seeds)
    except Exception as exc:
        logger.warning("Peer %s: %s", peer.name, type(exc).__name__)
        result = {"failed": 1}
    finally:
        if claimed:
            Peer.objects.filter(pk=peer.pk, last_seen=peer.last_seen).update(
                last_seen=None,
            )
        connections.close_all()
    if "digest" not in result:
        stop_seed(seeds, peer.pk)
    if public_only(peer.adapter) and not (result.get("zim") or "digest" in result):
        # A monitored library outlives the worker. Never keep serving an
        # old book if the current public selection cannot be published.
        unpublish(Path(config["DATA_DIR"]) / "peers" / peer.pk.hex)
    if result:
        caches["progress"].set("publish:" + peer.pk.hex, result, 120)


def run(stop):
    from .models import Peer

    seeds, running = {}, {}
    try:
        # A slow remote service must not postpone stopping another seed.
        with ThreadPoolExecutor(max_workers=4) as pool:
            while not stop.is_set():
                close_old_connections()
                config = settings.ARCHIVEBOX_HOST.request_config()
                trackers = bittorrent.tracker_plugins(config)
                active = {}
                if config.get("PEERS_ENABLED", True):
                    active = {
                        p.pk: p
                        for p in Peer.objects.filter(
                            # Deleting a share folder in the Library sets
                            # the link to NULL. Withdraw its ZIM too.
                            Q(folder__isnull=False) | Q(adapter="kiwix"),
                            status="connected",
                            user__isnull=True,
                        ).select_related("folder", "folder__owner")
                        if capability(p, trackers)
                    }
                for key, job in list(running.items()):
                    if job.done():
                        job.result()
                        del running[key]
                for key in set(seeds) - active.keys() - running.keys():
                    stop_seed(seeds, key)
                for key, peer in active.items():
                    if key not in running:
                        running[key] = pool.submit(deliver, peer, config, stop, seeds)
                stop.wait(15)
    finally:
        for key in list(seeds):
            stop_seed(seeds, key)
