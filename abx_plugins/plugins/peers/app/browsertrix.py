"""Collection search and WACZ uploads on Browsertrix and Webrecorder's public gallery."""

import re
from datetime import datetime
from urllib.parse import urlencode, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

from .archivebox import origin
from .archives import media_type, number, public_result
from .transport import fetch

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


def gallery(url, *, authenticated):
    parts = urlsplit(url.strip())
    base = origin(parts._replace(path="", fragment="").geturl())
    if not base.startswith("https://"):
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


def collections(base, org, slug, token):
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
    for member in fetch(base + "/api/users/me", public=True, token=token)["orgs"]:
        if org and member["slug"] != org:
            continue
        oid = UUID(member["id"])
        path = f"{base}/api/orgs/{oid}/collections"
        for item in fetch(path, public=True, token=token)["items"]:
            if not slug or slug == item["id"]:
                yield member["slug"], item


def add(args, data):
    from .models import Peer

    token = args.get("token", "").strip()
    base, org, slug = gallery(args["url"], authenticated=bool(token))
    choices = {}
    for owner, item in collections(base, org, slug, token):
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
    _, created = Peer.objects.get_or_create(
        pk=uuid5(NAMESPACE_URL, address),
        defaults=dict(
            adapter="browsertrix",
            name=item["slug"].lower(),
            addresses=[address],
            catalog_url=api + ("/pages" if token else "/public/pages"),
            api_key=token,
            status="connected",
            version="",
        ),
    )
    if not created:
        raise ValueError("This Browsertrix collection is already listed.")


def replay(address, url, date):
    # ReplayWeb.page consumes a UTC capture timestamp and URL in the fragment.
    # The query component belongs to Browsertrix's own router.
    stamp = datetime.fromisoformat(date).strftime("%Y%m%d%H%M%S")
    return address + "/replay#" + urlencode({"url": url, "ts": stamp})


def search(peer, query, *, user, stop_event, **options):
    query = query.strip().removeprefix("url:")
    if not query or stop_event.is_set():
        return
    if peer.api_key and not user.is_superuser:
        return
    # Browsertrix interprets a URL in 'search' as a lower bound. Use the
    # exact URL filter so unrelated adjacent records never appear as matches.
    field = "url" if query.startswith(("http://", "https://")) else "search"
    params = urlencode({field: query, "pageSize": 20})
    pages = fetch(peer.catalog_url + "?" + params, public=True, token=peer.api_key)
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
    from zipfile import ZipFile

    root = snapshot.output_dir.resolve()
    for result in snapshot.archiveresult_set.filter(
        status="succeeded", output_str__endswith=".wacz"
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


def publish(peer, record, previous, path):
    base, _, cid = gallery(peer.addresses[0], authenticated=True)
    org, separator, suffix = peer.catalog_url.partition("/collections/")
    if (
        not peer.api_key
        or not separator
        or suffix != f"{UUID(cid)}/pages"
        or org != f"{base}/api/orgs/{UUID(org.rsplit('/', 1)[-1])}"
    ):
        raise ValueError("Invalid Browsertrix collection.")
    api = org + "/uploads"
    params = dict(name=record["title"] or record["url"], description=record["url"])
    stat = path.stat()
    version = f"{stat.st_size}:{stat.st_mtime_ns}"
    tags = record["tags"]
    if previous and previous["version"] == version:
        # Tag and title edits don't need a second upload of the same archive.
        response = fetch(
            api + "/" + previous["id"],
            dict(params, tags=tags, collectionIds=[cid]),
            method="PATCH",
            public=True,
            token=peer.api_key,
        )
        if not response.get("updated"):
            raise ValueError("Could not update Browsertrix upload.")
        return previous
    params.update(filename=path.name, collections=cid, tags=",".join(tags))
    if previous:
        params["replaceId"] = previous["id"]
    with path.open("rb") as stream:
        response = fetch(
            api + "/stream?" + urlencode(params),
            stream=stream,
            method="PUT",
            public=True,
            token=peer.api_key,
            response_timeout=120,
        )
    if not response.get("added") or not re.fullmatch(
        r"[\w-]+", response["id"], re.ASCII
    ):
        raise ValueError("Could not upload WACZ.")
    return {"id": response["id"], "version": version}
