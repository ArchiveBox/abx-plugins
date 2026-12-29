from concurrent.futures import ThreadPoolExecutor
from queue import Empty, SimpleQueue
from urllib.parse import urlencode
from uuid import UUID

from django.conf import settings
from django.db import connections
from django.utils import timezone


def authorize_snapshot_replay(access, snapshot):
    from .models import APIToken, Peer

    # A link must stop working as soon as the key, Viewer grant or saved
    # search changes, including after a browser has redeemed the link.
    token = APIToken.objects.filter(
        pk=access,
        restricted=True,
        created_by__is_active=True,
        created_by__is_staff=False,
        created_by__is_superuser=False,
        permissions__content_type__app_label="core",
        permissions__codename="view_snapshot",
    ).first()
    if not token or not token.is_valid():
        return False
    peer = Peer.objects.filter(user_id=token.created_by_id, status="connected").first()
    return bool(peer and peer.selection()[1].filter(pk=snapshot.pk).exists())


def stream_external_snapshots(query, *, search_mode, user, config, stop_event):
    from .protocol import ERRORS, exchange, state
    from .models import Peer

    admin = user.is_superuser
    rows = SimpleQueue()
    directory = settings.ARCHIVEBOX_HOST.request_config()["DATA_DIR"]
    with state(directory) as current:
        # Release the discovery lock before starting network requests.
        data = current.copy()

    def search(peer):
        received = False

        def publish(row):
            nonlocal received
            if stop_event.is_set():
                return False
            received = True
            # Only the contacted server may provide links and images. Never
            # forward a peer-supplied redirect or an API key to the browser.
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                return
            target = f"{url}/snapshot/{UUID(row['id']).hex}/"
            hit = {k: row[k] for k in ("title", "url", "permissions", "created_at")}
            if not isinstance(hit["created_at"], str):
                return
            if admin or hit["permissions"] == "public":
                hit.update(external_server=peer.name, snapshot_url=target)
                if hit["permissions"] == "private":
                    hit["snapshot_url"] = (
                        target + "_auth?" + urlencode({"access": row["grant"]})
                    )
                hit["thumbnail_url"] = (
                    target + "_auth?" + urlencode({"access": row["thumbnail"]})
                )
                rows.put(hit)

        for url in peer.addresses:
            if stop_event.is_set():
                return
            try:
                exchange(
                    data,
                    peer,
                    url,
                    "search",
                    on_row=publish,
                    q=query,
                    mode=search_mode,
                )
                if url != peer.addresses[0]:
                    # A concurrent edit or disconnect wins. Discovery records
                    # must never become destinations for an existing API key.
                    try:
                        Peer.objects.filter(
                            pk=peer.pk,
                            status="connected",
                            addresses=peer.addresses,
                        ).update(
                            addresses=[url, *(u for u in peer.addresses if u != url)],
                            last_seen=timezone.now(),
                        )
                    finally:
                        connections.close_all()
                return
            except ERRORS:
                # Retrying a partial stream on another interface duplicates hits.
                if received:
                    return

    pool = ThreadPoolExecutor(max_workers=8)
    try:
        jobs = [pool.submit(search, p) for p in Peer.objects.filter(status="connected")]
        for job in jobs:
            job.add_done_callback(lambda _: rows.put(None))
        remaining = len(jobs)
        while remaining and not stop_event.is_set():
            try:
                row = rows.get(timeout=0.1)
            except Empty:
                continue
            if row is None:
                remaining -= 1
            else:
                yield row
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
