"""Authenticated peer messages. Only the admin view can grant a local share."""

import http.client
from hashlib import sha256
from uuid import UUID
from django.core.cache import caches
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import transaction, IntegrityError
import secrets
import time
from typing import Any
from ipaddress import ip_address
from urllib.parse import urlsplit


from ..hub.transport import fetch
from .state import HEX, hostname, offer, profile, state

PATH = "/peers/v1/"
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


def message(data, peer):
    query, matches = peer.selection()
    scope = next((k for k, v in QUERIES.items() if v == query), "specific")
    # A heartbeat needs a recent count. Authorization always uses the live queryset.
    key = f"peer-count:{peer.folder_id}:" + sha256(query.encode()).hexdigest()
    count = caches["progress"].get_or_set(key, matches.count, 20)
    choice = offer(scope, query, "", count)
    result: dict[str, Any] = dict(**profile(data), state=peer.status, offer=choice)
    if peer.status == "connected":
        result["addresses"] = [url for _, url in data["addresses"]]
    return result


def remember(remote):
    details = identify(remote)
    choice = remote["offer"]
    valid = offer(choice["share"], choice["query"], "", choice["count"])
    caches["progress"].set("offer:" + details["key"], valid, 300)


def connect(remote, status, key, addresses):
    from .models import Peer, APIToken
    from django.contrib.auth.models import Permission

    details = identify(remote)
    if not HEX.fullmatch(remote["token"]):
        raise ValueError("Invalid key")
    peer = Peer(id=UUID(details["key"]), status=status, addresses=addresses)
    peer.api_key, peer.version = remote["token"], details["version"]
    peer.rename(details["id"])
    peer.save(force_insert=True)
    # A key authenticates polls before approval. Search additionally needs
    # connected status and a live Viewer grant to this exact folder.
    token = APIToken.objects.create(created_by=peer.user, token=key, restricted=True)
    permissions = Permission.objects.filter(content_type__app_label="core")
    token.permissions.add(permissions.get(codename="view_snapshot"))
    return peer


def receive(directory, remote, request):
    from .models import Peer, APIToken

    with state(directory) as data:
        source = request.META["REMOTE_ADDR"]
        protected = request.is_secure() or source in data.get("members", ())
        if not protected and not data.get("local"):
            raise ValueError
        key = identify(remote)["key"]
        if key == data["key"]:
            raise ValueError
        action = remote["action"]
        if action == "invite":
            if Peer.objects.filter(status="incoming").count() >= 64:
                raise ValueError
            token = secrets.token_hex(16)
            with transaction.atomic():
                connect(remote, "incoming", token, [])
                remember(remote)
            return dict(**profile(data), state="incoming", token=token)
        peer = Peer.objects.filter(
            pk=key,
            user__is_active=True,
            user__is_staff=False,
            user__is_superuser=False,
        ).first()
        if not peer:
            return dict(**profile(data), state="gone")
        token = APIToken.objects.get(created_by=peer.user, restricted=True)
        auth = request.headers.get("Authorization", "")
        expected = "Bearer " + token.token
        if not token.is_valid() or not secrets.compare_digest(auth, expected):
            raise ValueError
        if action == "remove":
            peer.revoke()
            return dict(**profile(data), state="gone")
        if action == "search":
            view = token.permissions.filter(codename="view_snapshot")
            if peer.status != "connected" or not view.exists():
                raise ValueError
            _, allowed = peer.selection()
            hits = allowed.search(query=remote["q"], search=remote["mode"], limit=50)
            fields = ("id", "title", "url", "permissions", "created_at")
            return {"items": list(hits.values(*fields))}
        if action != "sync":
            raise ValueError
        remember(remote)
        if peer.status == remote["state"] == "connected":
            urls = [origin(u) for u in remote["addresses"][:16]]
            preferred = peer.addresses[:1]
            if preferred and preferred[0] in urls:
                urls = list(dict.fromkeys(preferred + urls))
            if urls and urls != peer.addresses:
                Peer.objects.filter(pk=key, user_id=peer.user_id).update(addresses=urls)
        return message(data, peer)


def exchange(data, peer, url, action="sync", **args):
    body = message(data, peer) if action == "sync" else profile(data)
    start = time.monotonic()
    reply = fetch(
        credential_url(url, data) + PATH,
        dict(body, action=action, **args),
        token=peer.api_key,
        loopback=data.get("local", False),
    )
    if action != "search" and identify(reply)["key"] != peer.pk.hex:
        raise ValueError("Server identity changed.")
    return reply, max(1, round(1000 * (time.monotonic() - start)))
