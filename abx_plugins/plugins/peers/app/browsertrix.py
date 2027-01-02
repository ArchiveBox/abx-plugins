"""Search Browsertrix collections and synchronize WACZ recordings and tags."""

import hashlib
import json
import logging
import re
import shutil
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5
from zipfile import ZipFile

from django.apps import apps
from django.conf import settings
from django.core.cache import caches
from django.utils.dateparse import parse_datetime

from .archivebox import credential_url, origin
from .archives import media_type, number, public_result
from .transport import fetch, read

CLOUD_URL = "https://app.browsertrix.com"
DEFAULT_URL = CLOUD_URL + "/explore/webrecorder"


def default_peer():
    from .models import Peer

    # Browsertrix replay uses slugs, but its search API requires both UUIDs.
    # Use the published IDs so listing the preset never contacts Webrecorder.
    address = DEFAULT_URL + "/collections/webrecorder-websites"
    return Peer(
        pk=uuid5(NAMESPACE_URL, address),
        adapter="browsertrix",
        name="webrecorder-websites",
        addresses=[address],
        catalog_url=CLOUD_URL
        + "/api/orgs/fdc12a92-24c8-4c2d-aad1-9be73c4a5d31"
        + "/collections/29b41745-fc38-4eab-b857-705b6b1516c9/public/pages",
        status="available",
        version="",
    )


def gallery(url, *, authenticated, local=False):
    parts = urlsplit(url.strip())
    base = origin(parts._replace(path="", fragment="").geturl())
    if authenticated:
        credential_url(base, {"local": local})
    elif not base.startswith("https://"):
        raise ValueError("Enter an HTTPS Browsertrix URL.")
    path = parts.path.rstrip("/")
    if not path and base == CLOUD_URL and not authenticated:
        return base, "webrecorder", ""
    if authenticated and path in ("", "/orgs"):
        return base, "", ""
    if authenticated:
        pattern = r"/orgs/([\w-]+)(?:/collections(?:/view/([\w-]+)(?:/replay)?)?)?"
    else:
        pattern = r"/explore/([\w-]+)(?:/collections/([\w-]+)(?:/replay|/about)?)?"
    if not (match := re.fullmatch(pattern, path, re.ASCII)):
        raise ValueError(
            "Enter a public Browsertrix gallery URL or use an organization URL with an access token.",
        )
    return base, *match.groups("")


def transport(base, token, data):
    # Match the local server exception for other authenticated peers. Public
    # galleries and internet hosts always require public IPs and TLS.
    local = bool(
        token
        and data.get("local")
        and urlsplit(base).hostname in ("127.0.0.1", "::1", "localhost"),
    )
    if token:
        credential_url(urlsplit(base)._replace(path="").geturl(), {"local": local})
    return dict(public=not local, loopback=local, token=token)


def collections(base, org, slug, token, data):
    if not token:
        path = f"{base}/api/public/orgs/{org}/collections"
        if slug:
            yield org, fetch(f"{path}/{slug}", public=True)
        else:
            for item in fetch(path, public=True)["collections"]:
                yield org, item
        return

    # /users/me scopes the picker to this account's organizations. Never take
    # an API endpoint or a host from the response or the selected option.
    for member in fetch(base + "/api/users/me", **transport(base, token, data))["orgs"]:
        if org and member["slug"] != org:
            continue
        oid = UUID(member["id"])
        path = f"{base}/api/orgs/{oid}/collections"
        for item in fetch(path, **transport(base, token, data))["items"]:
            if not slug or slug == item["id"]:
                yield member["slug"], item


def connection(args, data):
    from .models import Peer

    token = args.get("token", "").strip()
    base, org, slug = gallery(
        args["url"],
        authenticated=bool(token),
        local=data.get("local"),
    )
    choices = {}
    for owner, item in collections(base, org, slug, token, data):
        # A direct share link can resolve an unlisted collection. Its URL
        # must not become a public result available to every staff member.
        if not token and item.get("access") != "public":
            continue
        if not re.fullmatch(r"[\w-]+", owner, re.ASCII):
            continue
        if not re.fullmatch(r"[\w-]{1,253}", item["slug"], re.ASCII):
            continue
        key = item["id"] if token else item["slug"]
        choices[key] = (owner, item)
    if not choices:
        raise ValueError("No matching Browsertrix collections.")
    if "collection" not in args:
        return {
            "collections": {
                key: (owner + " · " if not org else "") + item["name"]
                for key, (owner, item) in choices.items()
            },
            "counts": {
                key: item.get("pageCount") for key, (_, item) in choices.items()
            },
        }
    if args["collection"] not in choices:
        raise ValueError("Choose a Browsertrix collection.")
    owner, item = choices[args["collection"]]
    oid, cid = UUID(item["oid"]), UUID(item["id"])
    api = f"{base}/api/orgs/{oid}/collections/{cid}"
    address = (
        f"{base}/orgs/{owner}/collections/view/{cid}"
        if token
        else f"{base}/explore/{owner}/collections/{item['slug']}"
    )
    return Peer(
        pk=uuid5(NAMESPACE_URL, address),
        adapter="browsertrix",
        name=item["slug"].lower(),
        addresses=[address],
        catalog_url=api + ("/pages" if token else "/public/pages"),
        api_key=token,
        status="connected",
        version="",
    )


def replay(address, url, date):
    # ReplayWeb.page consumes a UTC capture timestamp and URL in the fragment.
    # The query component belongs to Browsertrix's own router.
    stamp = datetime.fromisoformat(date).strftime("%Y%m%d%H%M%S")
    return address + "/replay#" + urlencode({"url": url, "ts": stamp})


def search(peer, query, *, data, user, stop_event, **options):
    query = query.strip().removeprefix("url:")
    if not query or stop_event.is_set():
        return
    if peer.api_key and not user.is_superuser:
        return
    # Browsertrix interprets a URL in 'search' as a lower bound. Use the
    # exact URL filter so unrelated adjacent records never appear as matches.
    field = "url" if query.startswith(("http://", "https://")) else "search"
    params = urlencode({field: query, "pageSize": 20})
    pages = fetch(
        peer.catalog_url + "?" + params,
        **transport(peer.catalog_url, peer.api_key, data),
    )
    for page in pages["items"]:
        if stop_event.is_set():
            return
        url, date = page.get("url"), page.get("ts")
        if (
            not isinstance(date, str)
            or not isinstance(url, str)
            or page.get("isError")
            or not url.startswith(("http://", "https://"))
        ):
            continue
        try:
            link = replay(peer.addresses[0], url, date)
        except ValueError:
            # A malformed timestamp cannot identify a replay, but other
            # captures from this same collection may still be valid.
            continue
        result = public_result(
            url,
            page.get("title"),
            link,
            date=date,
            tags=[
                media_type(page.get("mime")),
                "Seed" if page.get("isSeed") else "",
                "WACZ" if str(page.get("filename")).endswith(".wacz") else "",
            ],
            stats=f"HTTP {code}" if (code := number(page.get("status"))) else "",
        )
        if peer.api_key:
            result["permissions"] = "private"
        yield result


def recording(snapshot):
    # Only upload a finalized primary WACZ from this snapshot's result
    # inventory. Never follow paths from a page or package the whole directory.
    root = snapshot.output_dir.resolve()
    for result in snapshot.archiveresult_set.filter(
        status="succeeded",
        output_str__endswith=".wacz",
    ).order_by("-end_ts"):
        path = root / result.output_str
        if (
            path.parent.parent != root
            or path.parent != root / result.plugin
            or path.name not in result.output_files
            or path.resolve() != path
            or not path.is_file()
        ):
            continue
        with ZipFile(path) as archive:
            if "datapackage.json" in archive.namelist():
                return path
    return None


def endpoint(peer, data):
    base, _, cid = gallery(
        peer.addresses[0],
        authenticated=True,
        local=data.get("local"),
    )
    org, separator, suffix = peer.catalog_url.partition("/collections/")
    if (
        not peer.api_key
        or not separator
        or suffix != f"{UUID(cid)}/pages"
        or org != f"{base}/api/orgs/{UUID(org.rsplit('/', 1)[-1])}"
    ):
        raise ValueError("Invalid Browsertrix collection.")
    return org, cid, transport(base, peer.api_key, data)


def archived_item(org, cid, key, options):
    if not re.fullmatch(r"[\w-]+", key, re.ASCII):
        raise ValueError("Invalid Browsertrix item.")
    item = fetch(f"{org}/all-crawls/{key}?withDependencies=true", **options)
    if (
        item["id"] != key
        or cid not in item["collectionIds"]
        or item["state"] not in ("complete", "stopped")
    ):
        raise ValueError("Browsertrix item unavailable.")
    return item


def tag_names(item):
    tags = item["tags"]
    if not isinstance(tags, list) or not all(
        isinstance(tag, str) and tag.strip() for tag in tags
    ):
        raise ValueError("Invalid Browsertrix tags.")
    return {tag.strip() for tag in tags}


def publish(peer, record, previous, path, data):
    from .publish import authorized

    org, cid, options = endpoint(peer, data)
    stat = path.stat()
    version = f"{stat.st_size}:{stat.st_mtime_ns}"
    tags = set(record["tags"])
    name = record["title"] or record["url"]
    params = dict(name=name, description=record["url"], collections=cid)
    if previous:
        key = previous["id"]
        item = archived_item(org, cid, key, options)
        remote = tag_names(item)
        if peer.sync_tags and remote != set(previous.get("tags", ())):
            # An edit after the last poll must be merged before we PATCH.
            raise ValueError("Browsertrix tags changed.")
        tags.update(remote - set(previous.get("tags", ())))
        if previous["version"] == version:
            # Omit collectionIds. An item can belong to several collections,
            # and editing tags must not change its membership or description.
            changes = {}
            if remote != tags:
                changes["tags"] = sorted(tags)
            if previous.get("title") != name:
                changes["name"] = name
            if changes and not authorized(peer):
                raise InterruptedError
            if changes and not fetch(
                f"{org}/all-crawls/{key}",
                changes,
                method="PATCH",
                **options,
            ).get("updated"):
                raise ValueError("Could not update Browsertrix item.")
            return dict(previous, tags=record["tags"], title=name)
        # A native crawl is historical. Only replace uploads made by this
        # connection, never a crawl or another user's original recording.
        if previous.get("imported") or item["type"] != "upload":
            raise ValueError("Cannot replace an imported recording.")
        params.update(
            replaceId=key,
            collections=",".join(item["collectionIds"]),
            description=item.get("description") or "",
        )
    params.update(filename=path.name, tags=",".join(sorted(tags)))
    if not authorized(peer):
        raise InterruptedError
    with path.open("rb") as stream:
        response = fetch(
            org + "/uploads/stream?" + urlencode(params),
            stream=stream,
            method="PUT",
            response_timeout=120,
            **options,
        )
    if not response.get("added") or not re.fullmatch(
        r"[\w-]+",
        response["id"],
        re.ASCII,
    ):
        raise ValueError("Could not upload WACZ.")
    return dict(id=response["id"], version=version, tags=record["tags"], title=name)


def download(org, item, options, output):
    # Use the authenticated download route, never a storage URL supplied by
    # a remote item. A multi-WACZ includes dependencies needed for replay.
    resources = item["resources"]
    size = sum(r["size"] for r in resources)
    if size <= 0 or size >= shutil.disk_usage(Path(output.name).parent).free:
        raise ValueError("Insufficient space for WACZ.")
    read(
        f"{org}/all-crawls/{item['id']}/download?preferSingleWACZ=true&withDependencies=true",
        output=output,
        limit=size + 2 * 1024 * 1024,
        response_timeout=120,
        **options,
    )
    output.flush()
    verify_wacz(output, resources)


def verify_wacz(output, resources):
    with ZipFile(output) as archive:
        # Validate in place. Remote archive member names never become paths
        # on disk, and even a compressed manifest has a bounded read.
        if archive.getinfo("datapackage.json").file_size > 2 * 1024 * 1024:
            raise ValueError("Oversized WACZ manifest.")
        package = json.loads(archive.read("datapackage.json"))
        if not package.get("resources") or not isinstance(package["resources"], list):
            raise ValueError("Empty WACZ.")
        if package.get("profile") == "multi-wacz-package":
            entries = {r["name"]: r for r in resources}
            if set(entries) != {r["path"] for r in package["resources"]}:
                raise ValueError("Incomplete WACZ.")
            for filename, resource in entries.items():
                if archive.getinfo(filename).file_size != resource["size"]:
                    raise ValueError("Incomplete recording.")
                with archive.open(filename) as part:
                    verify_hash(part, resource)
        else:
            if not any(
                r["path"].startswith("archive/")
                and r["path"].endswith((".warc.gz", ".warc"))
                and r["path"] in archive.namelist()
                for r in package["resources"]
            ):
                raise ValueError("Missing WARC.")
            if len(resources) != 1 or output.seek(0, 2) != resources[0]["size"]:
                raise ValueError("Incomplete recording.")
            output.seek(0)
            verify_hash(output, resources[0])


def verify_hash(stream, resource):
    expected = resource.get("hash")
    if expected and hashlib.file_digest(
        stream,
        "sha256",
    ).hexdigest() != expected.removeprefix("sha256:"):
        raise ValueError("WACZ checksum mismatch.")


def import_item(peer, org, cid, key, options, directory):
    from .models import Snapshot
    from .publish import (
        incoming_write,
        metadata,
        record_digest,
        save_receipt,
        authorized,
    )

    item = archived_item(org, cid, key, options)
    # A single recording may contain thousands of pages. Store its complete
    # WACZ once, with the first captured seed as its local replay entry point.
    pages = [page for page in item.get("initialPages") or [] if not page.get("isError")]
    if not pages:
        pages = fetch(f"{org}/all-crawls/{key}/pages?pageSize=20", **options)["items"]
    page = next((p for p in pages if not p.get("isError") and p.get("isSeed")), None)
    page = page or next((p for p in pages if not p.get("isError")), None)
    if not page or not page["url"].startswith(("http://", "https://")):
        raise ValueError("No replayable page.")
    url = page["url"]
    date = parse_datetime(page["ts"])
    if (
        not date
        or not date.tzinfo
        or any(c.isspace() for c in url)
        or urlsplit(url).username is not None
    ):
        raise ValueError("Invalid capture.")
    # Discover the installed replay provider and its canonical output.
    # This keeps the recording available through the normal Snapshot viewer.
    plugin, filename = next(
        (name, entry.manifest["default_output_path"])
        for name, entry in settings.ARCHIVEBOX_HOST.plugin_catalog().items()
        if "wacz" in entry.manifest.get("static_assets", {})
        and entry.manifest.get("default_output_path", "").endswith(".wacz")
    )
    if Path(filename).name != filename:
        raise ValueError("Invalid WACZ output.")
    crawl = apps.get_model("crawls.Crawl")
    if not authorized(peer):
        raise InterruptedError
    with NamedTemporaryFile(dir=directory, delete_on_close=False) as temp:
        download(org, item, options, temp)
        temp.close()
        # Stage the large file before taking the database write claim.
        # Sealed rows must never queue a second capture of the live page.
        with incoming_write(peer):
            job = crawl.objects.create(
                urls=url,
                label="Browsertrix",
                created_by=peer.folder.owner,
                max_depth=0,
                config={"PERMISSIONS": "private"},
                status="sealed",
                retry_at=None,
            )
            snapshot = Snapshot.objects.create(
                crawl=job,
                url=url,
                title=(page.get("title") or item.get("name") or "")[:512],
                downloaded_at=date,
                bookmarked_at=date,
                config={"PERMISSIONS": "private"},
                status="sealed",
                retry_at=None,
            )
            snapshot.save_tags(tag_names(item), created_by=peer.folder.owner)
            target = snapshot.output_dir / plugin / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            Path(temp.name).replace(target)
            result = snapshot.archiveresult_set.create(
                plugin=plugin,
                status="succeeded",
                start_ts=date,
                end_ts=date,
                output_str=f"{plugin}/{filename}",
            )
            result.update_output_metadata_from_filesystem()
            stat = target.stat()
            record = metadata(snapshot)
            save_receipt(
                directory / str(snapshot.pk),
                dict(
                    id=key,
                    imported=True,
                    title=record["title"] or url,
                    tags=record["tags"],
                    version=f"{stat.st_size}:{stat.st_mtime_ns}",
                    digest=record_digest(record, (stat.st_size, stat.st_mtime_ns)),
                ),
            )
        snapshot.write_index_jsonl()


def receive(peer, directory, data, stop):
    from .models import Snapshot
    from .publish import authorized, renew, sync_snapshot_tags

    org, cid, options = endpoint(peer, data)
    # Revisit a bounded page every poll. Browsertrix tag edits and adding
    # older items to a collection don't change their original finish time.
    cache = caches["progress"]
    cursor = f"browsertrix:{peer.pk}:{peer.created_at.isoformat()}"
    page = cache.get(cursor, 1)
    params = urlencode(dict(collectionId=cid, pageSize=20, page=page))
    if not authorized(peer) or stop.is_set():
        raise InterruptedError
    renew(peer)
    batch = fetch(f"{org}/all-crawls?{params}", **options)
    receipts = {}
    for receipt in directory.iterdir():
        if re.fullmatch(r"[0-9a-f]{32}", receipt.name):
            previous = json.loads(receipt.read_text())
            receipts[previous["id"]] = (receipt, previous)
    failed = False
    for item in batch["items"]:
        if (
            item["state"] not in ("complete", "stopped")
            or cid not in item["collectionIds"]
        ):
            continue
        key = item["id"]
        if stop.is_set():
            raise InterruptedError
        try:
            if key not in receipts:
                if peer.import_wacz:
                    renew(peer)
                    import_item(peer, org, cid, key, options, directory)
            elif peer.sync_tags:
                receipt, previous = receipts[key]
                remote = tag_names(item)
                if set(previous.get("tags", ())) == remote and "tags" in previous:
                    continue
                snapshot = (
                    Snapshot.objects.filter(pk=receipt.name)
                    .exclude(status="deleting")
                    .only("url")
                    .first()
                )
                if snapshot:
                    # Older upload receipts had no tag baseline. Keep local
                    # tags on first reconciliation instead of inferring removals.
                    previous.setdefault("tags", [])
                    version = tuple(map(int, previous["version"].split(":")))
                    sync_snapshot_tags(
                        peer,
                        snapshot,
                        receipt,
                        previous,
                        remote,
                        version,
                    )
        except InterruptedError:
            raise
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Browsertrix item sync failed: %s",
                type(exc).__name__,
            )
            # A damaged recording must not block other items or later pages.
            failed = True
    cache.set(
        cursor,
        page + 1 if page * batch["pageSize"] < batch["total"] else 1,
        3600,
    )
    if failed:
        raise ValueError("Could not synchronize every Browsertrix item.")
