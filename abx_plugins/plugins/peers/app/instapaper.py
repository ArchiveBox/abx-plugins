"""Instapaper API v2 bookmarks across Home, Archive and folders."""

from datetime import UTC, datetime
from time import time
from urllib.parse import urlencode

from django.core.cache import caches

from .transport import fetch

ORIGIN = "https://www.instapaper.com"
API = ORIGIN + "/api/2/bookmarks"


def bookmarks(peer, data, cursor=None, *, since=1):
    if not peer.api_key:
        raise ValueError("Enter an Instapaper access token.")
    # Only since includes archived and filed bookmarks. The default listing
    # would lose track of an item as soon as its owner moved it out of Home.
    limit, offset = 100, cursor or 0
    params = urlencode(dict(since=since, limit=limit, offset=offset))
    page = fetch(API + "?" + params, token=peer.api_key, public=True)
    items = []
    for item in page["bookmarks"]:
        if type(item["id"]) is not int or item["id"] <= 0:
            raise ValueError("Invalid Instapaper bookmark.")
        items.append(
            dict(
                id=item["id"],
                url=item["url"],
                name=item.get("title"),
                time=item["time"],
                createdAt=datetime.fromtimestamp(item["time"], UTC).isoformat(),
                tags=item["tags"],
                collectionId="",
            ),
        )
    # Deleted IDs consume slots too. A page with only deletions can
    # still have a following page of new bookmarks and tag changes.
    count = len(items) + len(page["deleted_ids"])
    return items, offset + count if count == limit else None


def latest_id(peer, data):
    # The API only has second precision. Remember IDs already present in
    # this second so a later save in the same second is still imported.
    started = int(time())
    seen = []
    cursor = None
    while True:
        items, cursor = bookmarks(peer, data, cursor, since=started - 1)
        seen.extend(item["id"] for item in items if item["time"] == started)
        if not cursor:
            return [started, sorted(seen)]


def receive(peer, directory, data, stop):
    from .bookmarks import checkpoint, import_bookmarks, sync_tags
    from .publish import authorized, renew

    # A tag edit can arrive long after the original save. Keep the last
    # successful poll separate from the opt-in date used for new imports.
    cache = caches["progress"]
    key = f"instapaper:{peer.pk}:{peer.modified_at.isoformat()}"
    after, known = peer.import_after or (None, [])
    since = cache.get(key) or (1 if peer.sync_tags or after is None else after)
    started = int(time())
    imported = False
    seen = set()
    cursor = None
    while True:
        if stop.is_set() or not authorized(peer):
            raise InterruptedError
        renew(peer)
        # Changes have second precision. Re-read the boundary second so a
        # save concurrent with the previous request can't slip through.
        items, cursor = bookmarks(peer, data, cursor, since=max(1, since - 1))
        if peer.sync_tags:
            sync_tags(peer, items, directory)
        if after is not None:
            fresh = [
                item
                for item in items
                if item["time"] > after
                or (item["time"] == after and item["id"] not in known)
            ]
            if fresh:
                import_bookmarks(peer, fresh, directory)
                imported = True
            seen.update(item["id"] for item in items if item["time"] == started)
        if not cursor:
            break
    # The progress cache covers idle polls. Avoid rewriting the stored
    # grant unless there were changes to import.
    if imported and after is not None and started > after:
        checkpoint(peer, [started, sorted(seen)])
    cache.set(key, started, 3600)


def matches(peer, query, data, stop_event):
    # The API has no text search. Stream matches without caching the
    # account or sending the local search query to Instapaper.
    term = query.casefold()
    cursor = None
    while not stop_event.is_set():
        items, cursor = bookmarks(peer, data, cursor)
        for item in items:
            tags = [tag["name"] for tag in item["tags"]]
            if any(
                term in value.casefold()
                for value in (item["url"] or "", item["name"] or "", *tags)
            ):
                yield item, f"{ORIGIN}/read/{item['id']}"
        if not cursor:
            break


def tag_changes(local, previous, remote):
    # Mutate only the membership of this bookmark. Deleting or renaming an
    # account tag would affect every other article using it.
    changes = {}
    if added := local - previous - remote.keys():
        changes["add_tags"] = [{"name": name} for name in sorted(added)]
    if removed := (previous - local) & remote.keys():
        changes["remove_tags"] = [{"id": remote[name]} for name in sorted(removed)]
    return changes


def publish(peer, record, previous, data):
    from .bookmarks import tag_names
    from .publish import authorized, metadata, record_digest, renew

    # Saving an existing URL resets its location and metadata. Instapaper
    # has no GET by ID or URL, so check the account once per delivery pass
    # with pending changes. Keep the lookup only in this worker's memory.
    if "instapaper" not in data:
        index = {}
        cursor = None
        while True:
            if not authorized(peer):
                raise InterruptedError
            renew(peer)
            items, cursor = bookmarks(peer, data, cursor)
            index.update((item["url"], item) for item in items if item["url"])
            if not cursor:
                break
        data["instapaper"] = index
        # An account scan can span many pages. Recheck the opt-in tag and
        # visibility before sending any part of the original snapshot.
        selected = peer.selection()[1].filter(
            url=record["url"],
            bookmarked_at=record["bookmarked_at"],
        )
        if not any(metadata(snapshot) == record for snapshot in selected):
            raise InterruptedError

    url, title = record["url"], record["title"]
    current = data["instapaper"].get(url)
    if not authorized(peer):
        raise InterruptedError
    if not previous:
        if current:
            raise ValueError("Bookmark already exists.")
        saved = fetch(
            API,
            dict(
                url=url,
                title=title or url,
                canonicalize=False,
                tags=[{"name": name} for name in record["tags"]],
            ),
            token=peer.api_key,
            public=True,
        )
        if saved["url"] != url or type(saved["id"]) is not int or saved["id"] <= 0:
            raise ValueError("Invalid Instapaper bookmark.")
        data["instapaper"][url] = saved
        key = saved["id"]
    else:
        if not current or current["id"] != previous["id"] or previous["url"] != url:
            raise ValueError("Bookmark moved.")
        key = current["id"]
        path = f"{API}/{key}"
        old = set(previous["tags"])
        if peer.sync_tags and tag_names(current) != old:
            raise ValueError("Bookmark tags changed.")
        # The update API does not accept a replacement URL. Leave remote
        # titles untouched if only the local tag selection changed.
        if title and previous["digest"] != record_digest(
            dict(record, tags=previous["tags"]),
        ):
            fetch(path, {"title": title}, token=peer.api_key, public=True)
        remote = {tag["name"]: tag["id"] for tag in current["tags"]}
        changes = tag_changes(set(record["tags"]), old, remote)
        if changes:
            if not authorized(peer):
                raise InterruptedError
            fetch(path + "/tags", changes, token=peer.api_key, public=True)
    return dict(id=key, collection="", tags=record["tags"])
