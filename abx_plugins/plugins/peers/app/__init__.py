from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from django.conf import settings
from django.utils import timezone


def stream_external_snapshots(query, *, search_mode, user, config, stop_event):
    from .protocol import ERRORS, credential_url, routes
    from .state import state
    from .models import Peer
    from .transport import fetch

    with state(settings.ARCHIVEBOX_HOST.request_config()["DATA_DIR"]) as data:
        connections = list(Peer.objects.filter(status="connected"))
    if not connections:
        return

    def search(peer):
        # A page bounds both the response size and work spent on a slow peer.
        params = urlencode({"search": query, "search_mode": search_mode, "limit": 50})
        for address in routes(data, peer):
            if stop_event.is_set():
                break
            try:
                url = credential_url(address, data)
                page = fetch(
                    url + "/api/v1/core/snapshots?" + params,
                    token=peer.api_key,
                    loopback=data.get("local", False),
                )
                if isinstance(page["items"], list):
                    return url, page["items"]
            except ERRORS:
                continue
        return None

    pool = ThreadPoolExecutor(max_workers=8)
    try:
        jobs = {pool.submit(search, peer): peer for peer in connections}
        for job in as_completed(jobs):
            if stop_event.is_set():
                break
            result = job.result()
            if not result:
                continue
            peer = jobs[job]
            url, items = result
            if url != peer.addresses[0]:
                # A concurrent edit or disconnect wins over this search.
                Peer.objects.filter(
                    pk=peer.pk, status="connected", addresses=peer.addresses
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
                    yield dict(
                        external_server=peer.name,
                        snapshot_url=replay.geturl(),
                        thumbnail_url=thumb.geturl(),
                        url=item["url"],
                        title=item["title"],
                        created_at=item["created_at"],
                        permissions=item["permissions"],
                    )
                except (KeyError, ValueError, AttributeError, TypeError):
                    continue
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
