from concurrent.futures import ThreadPoolExecutor, as_completed
from uuid import UUID, uuid4

from django.conf import settings


def external_search_cache_key(**kwargs):
    # Grants are controlled remotely and can change at any moment.
    return uuid4().hex


def search_external_snapshots(query, *, search_mode, user, config):
    from .protocol import ERRORS, exchange, state
    from .models import Peer

    admin = user.is_superuser
    params = dict(q=query, mode=search_mode)

    def search(peer):
        for url in peer.addresses:
            try:
                reply, _ = exchange(data, peer, url, "search", **params)
                # Keep links pinned to the origin contacted and ignore any
                # unsolicited extra fields, including third-party asset URLs.
                items = []
                for row in reply["items"]:
                    target = f"{url}/snapshot/{UUID(row['id']).hex}/"
                    fields = ("title", "url", "permissions", "created_at")
                    hit = {k: row[k] for k in fields}
                    if admin or hit["permissions"] == "public":
                        hit.update(external_server=peer.name, snapshot_url=target)
                        items.append(hit)
                return items
            except ERRORS:
                continue
        return []

    directory = settings.ARCHIVEBOX_HOST.request_config()["DATA_DIR"]
    with state(directory) as data, ThreadPoolExecutor(max_workers=8) as pool:
        jobs = [pool.submit(search, p) for p in Peer.objects.filter(status="connected")]
        for job in as_completed(jobs):
            yield from job.result()
