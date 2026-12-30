"""Connection requests use the host API. Searches use its normal snapshot list."""

import secrets
from uuid import UUID

from django.conf import settings
from django.db import transaction
from ninja import Body, Router
from ninja.errors import HttpError

from .app.archivebox import ERRORS, connect, identify, message, origin, remember, update
from .app.models import Peer
from .app.state import profile, state

router = Router(tags=["Peers"])
routers = (("/peers", router),)


def snapshot_token_queryset(token):
    # Revoking the Viewer grant or disconnecting must also invalidate replay.
    peer = Peer.objects.filter(
        adapter="archivebox",
        user=token.created_by,
        status="connected",
    ).first()
    return peer.selection()[1] if peer else None


def context(request):
    config = settings.ARCHIVEBOX_HOST.request_config(request)
    if not config.get("PEERS_ENABLED", True):
        raise HttpError(404, "Not found")
    data = state()
    trusted = (
        request.is_secure()
        or data.get("local")
        or request.META["REMOTE_ADDR"] in data.get("members", ())
    )
    if request.method != "GET" and not trusted:
        raise HttpError(403, "HTTPS or Tailscale required")
    return data


def authenticate(request):
    user = settings.ARCHIVEBOX_HOST.authenticate(request, api=True, restricted=True)
    if (
        user
        and not user.is_staff
        and not user.is_superuser
        and request._api_token.restricted
    ):
        return user


@router.get("", auth=None)
def server(request):
    return profile(context(request))


@router.post("", auth=None)
def invite(request, body: Body[dict]):
    data = context(request)
    if (
        len(request.body) > 65536
        or Peer.objects.filter(adapter="archivebox", status="incoming").count() >= 64
    ):
        raise HttpError(400, "Invalid invitation")
    try:
        if identify(body)["key"] == data["key"]:
            raise ValueError
        token = secrets.token_hex(16)
        with transaction.atomic():
            connect(body, "incoming", token, [origin(body["reply"])])
            remember(body)
        return dict(**profile(data), state="incoming", token=token)
    except ERRORS as exc:
        raise HttpError(400, "Invalid invitation") from exc


@router.patch("/{key}", auth=authenticate)
def update_connection(request, key: UUID, body: Body[dict]):
    data = context(request)
    peer = Peer.objects.filter(
        adapter="archivebox",
        pk=key,
        user=request.auth,
        status__in=("sent", "connected"),
    ).first()
    if not peer:
        raise HttpError(404, "Unknown connection")
    try:
        if len(request.body) > 65536 or identify(body)["key"] != key.hex:
            raise ValueError
        update(peer, body)
        return message(data, peer)
    except ERRORS as exc:
        raise HttpError(400, "Invalid connection") from exc


@router.delete("/{key}", auth=authenticate)
def remove_connection(request, key: UUID):
    data = context(request)
    peer = Peer.objects.filter(adapter="archivebox", pk=key, user=request.auth).first()
    if not peer:
        raise HttpError(404, "Unknown connection")
    peer.revoke()
    return dict(**profile(data), state="gone")
