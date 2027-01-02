"""ArchiveBox REST adapter. Only an admin can grant a local share."""

import http.client
import mimetypes
import secrets
import time
from hashlib import sha256
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from django.core.cache import caches
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from .archives import count_label, public_result
from .state import HEX, hostname, offer, profile
from .transport import fetch

PATH = "/api/v1/peers"
ERRORS = (
    ObjectDoesNotExist,
    IntegrityError,
    ValidationError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    http.client.HTTPException,
    RecursionError,
    OverflowError,
)


def origin(value):
    if not isinstance(value, str) or len(value) > 350 or not value.isascii():
        raise ValueError("Invalid server URL.")
    parts = urlsplit(value)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or parts.port == 0
    ):
        raise ValueError("Enter an HTTP or HTTPS server URL.")
    host = parts.hostname
    if ":" in host:
        host = f"[{ip_address(host)}]"
    else:
        hostname(host)
    port = (
        f":{parts.port}"
        if parts.port and parts.port != (443 if parts.scheme == "https" else 80)
        else ""
    )
    return f"{parts.scheme}://{host}{port}"


def identify(details):
    key, name, version = details["key"], hostname(details["id"]), details["version"]
    if (
        not HEX.fullmatch(key)
        or not name
        or not isinstance(version, str)
        or len(version) > 48
    ):
        raise ValueError("Invalid peer.")
    return dict(key=key, id=name, version=version)


def lookup(url, source=2, *, local=False) -> dict[str, Any]:
    url = origin(url)
    remote = identify(fetch(url + PATH, public=source == 1, loopback=local))
    return dict(
        **remote,
        state="available",
        url=url,
        source=source,
        expires=time.time() + 30,
    )


def credential_url(url, data):
    # Discovery records are unauthenticated. Only send keys over validated
    # TLS, to an actual Tailscale member, or between loopback-only servers.
    url = origin(url)
    host = urlsplit(url).hostname
    if (
        url.startswith("https://")
        or host in data.get("members", [])
        or (data.get("local") and host in ("127.0.0.1", "::1", "localhost"))
    ):
        return url
    raise ValueError("Connect using HTTPS or Tailscale to exchange API keys.")


QUERIES = {
    "none": "",
    "public": "permissions:public",
    "all": "permissions:public OR permissions:unlisted OR permissions:private",
}


def message(data, peer, *, editable=False):
    query, matches = peer.selection()
    scope = next((k for k, v in QUERIES.items() if v == query), "specific")
    # The table can cache counts. Authorization always uses the live queryset.
    key = f"peer-count:{peer.folder_id}:" + sha256(query.encode()).hexdigest()
    count = (
        matches.count()
        if editable
        else caches["progress"].get_or_set(key, matches.count, 20)
    )
    if editable:
        caches["progress"].set(key, count, 20)
    choice = offer(scope, query, "", count)
    if editable and query:
        from .publish import public_only

        # Pending records and even their count belong only to the local admin.
        public = peer.adapter != "archivebox" and public_only(peer.adapter)
        selected = selection(query, public=public).count()
        choice["awaitingReview"] = max(0, selected - count)
    result: dict[str, Any] = dict(**profile(data), state=peer.status, offer=choice)
    if peer.status == "connected":
        result["addresses"] = [url for _, url in data["addresses"]]
    return result


def remember(remote):
    details = identify(remote)
    choice = remote["offer"]
    valid = offer(choice["share"], choice["query"], "", choice["count"])
    caches["progress"].set("offer:" + details["key"], valid, None)


def connect(remote, status, key, addresses):
    from django.contrib.auth.models import Permission

    from .models import APIToken, Peer

    details = identify(remote)
    if not HEX.fullmatch(remote["token"]):
        raise ValueError("Invalid key")
    peer = Peer(id=UUID(details["key"]), status=status, addresses=addresses)
    peer.api_key, peer.version = remote["token"], details["version"]
    peer.rename(details["id"])
    peer.save(force_insert=True)
    # A key authenticates approval and cancellation. Search also needs
    # connected status and a live Viewer grant to this exact folder.
    token = APIToken.objects.create(created_by=peer.user, token=key, restricted=True)
    permissions = Permission.objects.filter(content_type__app_label="core")
    token.permissions.add(permissions.get(codename="view_snapshot"))
    return peer


def update(peer, remote, *, used=None):
    # Only an authenticated approval or direct change may supply addresses.
    # An announcement with a matching name cannot redirect a saved API key.
    if remote["state"] != "connected":
        raise ValueError
    details = identify(remote)
    remember(remote)
    urls = [origin(u) for u in remote["addresses"][:16]]
    preferred = used or next((u for u in peer.addresses if u in urls), None)
    if preferred:
        urls.insert(0, preferred)
    if urls:
        peer.addresses = list(dict.fromkeys(urls))
    if peer.name != details["id"]:
        peer.rename(details["id"])
    peer.status = "connected"
    peer.last_seen = timezone.now()
    peer.version = details["version"]
    peer.save(force_update=True)


def routes(data, peer):
    yield from peer.addresses
    if peer.status == "connected":
        from .discovery import resolve

        for url in resolve(data, peer):
            if url not in peer.addresses:
                yield url


def notify(peer, data, body=None):
    for url in routes(data, peer):
        try:
            # A callback address in an invitation is untrusted until the
            # corresponding service identifies itself to the approving admin.
            if not peer.last_seen and len(peer.addresses) == 1:
                details = lookup(
                    credential_url(url, data),
                    local=data.get("local", False),
                )
                if details["key"] != peer.pk.hex:
                    continue
            start = time.monotonic()
            reply = fetch(
                credential_url(url, data) + PATH + "/" + data["key"],
                body,
                method="PATCH" if body else "DELETE",
                token=peer.api_key,
                loopback=data.get("local", False),
            )
            if identify(reply)["key"] != peer.pk.hex:
                raise ValueError("Server identity changed.")
            if body:
                ms = max(1, round(1000 * (time.monotonic() - start)))
                caches["progress"].set("latency:" + peer.pk.hex, {url: ms}, 60)
            return reply, url
        except ERRORS:
            continue
    return None


def count(scope, query, *, public=False):
    if scope not in ("all", "public", "specific") or (
        scope == "specific" and not query
    ):
        return 0
    return selection(QUERIES.get(scope, query), public=public).count()


def selection(query, *, public):
    from .models import Folder, Snapshot

    # Compile the same smart-folder predicate used by the grant, without
    # saving a preview folder or materializing snapshots or domain groups.
    folder = Folder(name="Shares", rules={"query": query})
    matches = Snapshot.objects.in_folder(
        folder.pk,
        folders=[folder, *Folder.objects.all()],
    )
    return matches.filter(permissions="public") if public else matches


def review(request, peer, query, *, files, public=False):
    action = request.POST.get("share_action")
    if action == "anonymize" and (not files or not query):
        raise ValueError("Choose captures to re-archive.")
    if not query:
        return "", None
    if public and not files:
        return peer.share_signer(request.user.pk, query, files).sign_object([]), None
    matches = selection(query, public=public)
    if peer.adapter == "kiwix":
        destination = "Export to Kiwix?"
    else:
        name = (
            peer.name
            if peer.adapter == "archivebox"
            else urlsplit(peer.addresses[0]).netloc
        )
        destination = f"Share with {name}?"
    scope, html = settings.ARCHIVEBOX_HOST.capture_share(
        request, matches, destination, files=files
    )
    approval = peer.share_signer(request.user.pk, query, files).sign_object(
        scope, compress=True
    )
    previous = (peer.folder.rules or {}).get("approval") if peer.folder_id else None
    if action == "anonymize" and not html:
        raise ValueError("This selection has changed. Review it again.")
    if html and (approval != previous or action == "anonymize"):
        # A bare confirmed flag must never authorize a different destination,
        # a newly matched login or a change to a less public visibility.
        challenge = sha256(approval.encode()).hexdigest()
        if action not in ("confirmed", "anonymize") or not secrets.compare_digest(
            request.POST.get("confirmation", ""), challenge
        ):
            return "", {"review": html, "confirmation": challenge}
        if action == "anonymize":
            # Return before granting access. The replacement is a separate
            # crawl and the original stays outside the approved selection.
            return "", settings.ARCHIVEBOX_HOST.rearchive_as_anonymous(
                request, matches, scope
            )
    return approval, None


def change(request, data, peer):
    from .models import Folder, Peer

    args = request.POST
    action, key = args["action"], args.get("key")
    if action == "lookup":
        remote = lookup(args["url"], local=data.get("local", False))
        key = remote["key"]
        if key == data["key"] or Peer.objects.filter(pk=key).exists():
            raise ValueError("This server is already listed.")
        return remote
    expected = {
        "send": None,
        "accept": "incoming",
        "save": "connected",
        "remove": "connected",
        "cancel": "sent",
        "decline": "incoming",
    }
    if expected[action] != (peer and peer.status):
        raise ValueError("This connection has changed. Refresh the page.")
    if peer and action in ("remove", "cancel", "decline"):
        notify(peer, data)
        peer.revoke()
        return
    choice = offer(args["share"], args.get("query", ""), "", 0)
    query = QUERIES.get(choice["share"], choice["query"])
    approval = ""
    if action in ("save", "accept"):
        approval, prompt = review(request, peer, query, files=True)
        if prompt:
            return prompt
    if action == "save":
        # Existing grants are local decisions. Revocation must take effect
        # even when the other server is offline.
        with transaction.atomic():
            peer.grant(query, request.user, approval=approval)
        if response := notify(peer, data, message(data, peer)):
            update(peer, response[0], used=response[1])
        else:
            caches["progress"].set("latency:" + peer.pk.hex, {}, 60)
        return

    if query:
        Folder(rules={"query": query}, name="Shares").clean()
    choice["count"] = count(choice["share"], choice["query"])
    if action == "accept":
        # PATCH returns the other offer directly. Send our proposed share
        # before opening a transaction so a slow peer cannot block writers.
        body: dict[str, Any] = dict(**profile(data), state="connected", offer=choice)
        body["addresses"] = [url for _, url in data["addresses"]]
        response = notify(peer, data, body)
        if not response:
            raise ValueError("Could not reach the other server.")
        with transaction.atomic():
            update(peer, response[0], used=response[1])
            peer.grant(query, request.user, approval=approval)
        return

    target = data["discovered"].get(key, {})
    local = data.get("local", False)
    remote = lookup(
        args.get("url") or target["url"],
        target.get("source", 2),
        local=local,
    )
    if remote["key"] != key or key == data["key"]:
        raise ValueError("Server identity changed.")
    url = credential_url(remote["url"], data)
    # Send only one callback address until both admins have approved.
    reply_url = data.get("localhostUrl") if local else data.get("lanUrl")
    if not local:
        reply_url = (
            data.get("public")
            if url.startswith("https:")
            else data.get("tailnetUrl") or reply_url
        )
    if not reply_url:
        raise ValueError("Set a reachable server URL before connecting.")
    target = Peer(pk=UUID(remote["key"]), name=remote["id"])
    approval, prompt = review(request, target, query, files=True)
    if prompt:
        return prompt
    token = secrets.token_hex(16)
    body = dict(**profile(data), token=token, offer=choice, reply=reply_url)
    reply = fetch(url + PATH, body, loopback=local)
    if reply["state"] != "incoming" or reply["key"] != key:
        raise ValueError("Request was not accepted.")
    with transaction.atomic():
        connect(reply, "sent", token, [url]).grant(
            query, request.user, approval=approval
        )


def search(peer, query, *, data, search_mode, user, stop_event):
    from .models import Peer

    # A page bounds both the response size and work spent on a slow peer.
    params = urlencode({"search": query, "search_mode": search_mode, "limit": 50})
    for address in routes(data, peer):
        if stop_event.is_set():
            return
        try:
            url = credential_url(address, data)
            page = fetch(
                url + "/api/v1/core/snapshots?" + params,
                token=peer.api_key,
                loopback=data.get("local", False),
            )
            if isinstance(page["items"], list):
                items = page["items"]
                break
        except ERRORS:
            continue
    else:
        return
    if stop_event.is_set():
        return
    if url != peer.addresses[0]:
        # A concurrent edit or disconnect wins over this search.
        Peer.objects.filter(
            pk=peer.pk,
            status="connected",
            addresses=peer.addresses,
        ).update(
            addresses=[url, *(u for u in peer.addresses if u != url)],
            last_seen=timezone.now(),
        )
    for item in items[:50]:
        if stop_event.is_set():
            return
        try:
            if not user.is_superuser and item["permissions"] != "public":
                continue
            # Never let a response point the browser at another server.
            # Only use this snapshot's replay host or its same-origin URL.
            pk = UUID(item["id"]).hex
            original = urlsplit(url)
            replay = urlsplit(item["replay_url"])
            thumb = urlsplit(item["thumbnail_url"])
            if (
                replay.netloc
                not in (
                    original.netloc,
                    f"snap-{pk[-12:]}.{original.netloc}",
                )
                or thumb.netloc != replay.netloc
                or replay.scheme != original.scheme
                or thumb.scheme != original.scheme
            ):
                continue
            # Shared searches intentionally omit private catalog metadata.
            # A recognized file extension in the shared URL can still
            # identify a document without contacting its original host.
            path = urlsplit(item["url"]).path
            tags = item.get("tags") or []
            if not tags and mimetypes.guess_type(path)[0]:
                tags = [path.rsplit(".", 1)[-1].upper()]
            result = public_result(
                item["url"],
                item["title"],
                replay.geturl(),
                thumb.geturl(),
                item["created_at"],
                tags=tags,
                size=item.get("output_size"),
                stats=count_label(item.get("num_archiveresults"), "result"),
            )
            yield dict(result, permissions=item["permissions"])
        except (KeyError, ValueError, AttributeError, TypeError):
            continue
