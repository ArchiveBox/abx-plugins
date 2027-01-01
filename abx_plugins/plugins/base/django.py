"""Native Django integration shared by plugin apps and their hosts."""

import asyncio
from collections.abc import Iterator
from typing import cast
from uuid import NAMESPACE_URL, uuid5

from django.core.handlers.asgi import ASGIRequest
from django.dispatch import Signal


webhook_event = Signal()


def register_webhooks(model, *, events=None, status_events=None):
    """Register a model in signal_webhooks from its AppConfig.ready()."""
    from signal_webhooks.settings import webhook_settings
    from signal_webhooks.utils import reference_for_model

    declarations = (
        events if events is not None else getattr(model, "webhook_events", {})
    )
    if status_events is not None:
        model._meta.get_field("status")
        if set(status_events.values()) - declarations.keys():
            raise ValueError("Status transitions require declared webhook events")
        setattr(model, "webhook_status_events", status_events)
    if events is not None:
        setattr(model, "webhook_events", events)
    # Reuse the package registry so native CRUD handlers and model validation
    # see the same registration; preserve an explicitly disabled/custom handler.
    webhook_settings.HOOKS.setdefault(reference_for_model(model), ...)


class RangedFileReader:
    """
    Wraps a file like object with an iterator that runs over part (or all) of
    the file defined by start and stop. Blocks of block_size will be returned
    from the starting position, up to, but not including the stop point.
    https://github.com/satchamo/django/commit/2ce75c5c4bee2a858c0214d136bfcd351fcde11d
    """

    # ASGI hands each blocking read to an executor. Match Django's ASGI send
    # chunk size so a 256 KiB WACZ range needs four handoffs instead of 32,
    # while large downloads still release control and apply backpressure.
    block_size = 64 * 1024

    def __init__(self, file_like, start=0, stop=float("inf"), block_size=None):
        self.f = file_like
        self.block_size = block_size or RangedFileReader.block_size
        self.start = start
        self.stop = stop

    def __iter__(self) -> Iterator[bytes]:
        try:
            self.f.seek(self.start)
            position = self.start
            while position < self.stop:
                data = self.f.read(min(self.block_size, self.stop - position))
                if not data:
                    break

                yield data
                position += len(data)
        finally:
            self.close()

    def close(self):
        self.f.close()


def _is_asgi_request(request) -> bool:
    return isinstance(request, ASGIRequest) or "scope" in request.__dict__


async def _stream_ranged_file_async(ranged_file: "RangedFileReader"):
    iterator = iter(ranged_file)
    # A bounded HTTP range already tells us when its body is complete. Avoid
    # scheduling a second read just to discover EOF: under CPU/executor load
    # that handoff can hold the request slot long after its last byte was sent.
    # Other file iterators still terminate at their actual EOF.
    remaining = (
        ranged_file.stop - ranged_file.start
        if isinstance(ranged_file, RangedFileReader)
        else float("inf")
    )
    try:
        while remaining > 0:
            read = asyncio.create_task(asyncio.to_thread(next, iterator, None))
            try:
                chunk = cast(bytes | None, await asyncio.shield(read))
            except asyncio.CancelledError:
                # Cancellation cannot stop the kernel read. Keep its task alive
                # until it releases BufferedReader's lock before scheduling close:
                # otherwise every disconnected slow reader consumes TWO executor
                # workers and can starve unrelated cached-file responses. A read
                # error after disconnect has no recipient; normal errors propagate.
                await asyncio.gather(read, return_exceptions=True)
                raise
            if chunk is None:
                break
            remaining -= len(chunk)
            yield chunk
    finally:
        # Closing the file can itself perform filesystem work. Keep cleanup
        # off the event loop too, after the pending read has released its lock.
        await asyncio.to_thread(ranged_file.close)


def rule_id(name):
    # This URL is the original fixture identity, independent of later renames.
    return uuid5(NAMESPACE_URL, f"https://archivebox.io/admin/rules/{name}")


def rule_fields(values):
    # Include empty legacy HTTP fields because those can still be edited.
    return {
        "position": 0,
        "stop_processing": False,
        "stop_on_failure": True,
        "endpoint": "",
        "auth_token": "",
        "headers": {},
        "keep_last_response": False,
        "folder_id": None,
        "any_folder": False,
        "relationship": "",
        **values,
    }


def update_rule(rules, pk, previous, **changes):
    """Revise an untouched default without resetting its usage statistics."""
    # Never use update_or_create for revisions. No match also means deletion.
    return rules.filter(pk=pk, **rule_fields(previous)).update(**changes)


def update_media_folder(folders, previous, **changes):
    # core.0069 used random IDs. Require the original path, position, creator
    # and full JSON so a user-created replacement or move stays independent.
    return folders.filter(
        parent__parent__isnull=True,
        parent__name__in=["🗂️ Media Types", "🗂️ Media Types (smart)"],
        created_by_id=None,
        **previous,
    ).update(**changes)


def create_media_folder(apps, schema_editor, fields):
    """Seed an installed viewer once without taking over a personal folder."""
    folders = apps.get_model("core", "Folder").objects.using(
        schema_editor.connection.alias,
    )
    for parent in folders.filter(
        parent__isnull=True,
        name__in=["🗂️ Media Types", "🗂️ Media Types (smart)"],
    ).order_by("name"):
        if (
            not isinstance(parent.rules, dict)
            or parent.rules.get("lookup") != "in_children"
        ):
            continue
        folders.get_or_create(parent=parent, name=fields["name"], defaults=fields)
        break


def migrate_rule(apps, schema_editor, *, pk, name, defaults, reverse=False):
    """Install an editable rule once, preserving local names and stable IDs."""
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    if reverse:
        # A rollback must preserve operator edits and delivery history.
        rules.filter(
            pk=pk,
            name=name,
            num_uses_succeeded=0,
            num_uses_failed=0,
            last_response="",
            last_success=None,
            last_failure=None,
            **rule_fields(defaults),
        ).delete()
    elif not rules.filter(pk=pk).exists() and not rules.filter(name=name).exists():
        # Several local rules can share a name, so get_or_create can raise.
        rules.create(pk=pk, name=name, **defaults)


def migrate_rule_actions(apps, schema_editor, *, pk, defaults, previous):
    """Update untouched defaults in collections that installed the original rule."""
    rules = apps.get_model("api", "Rule").objects.using(schema_editor.connection.alias)
    rules.filter(pk=pk, signal=defaults["signal"], **previous).update(
        ref=defaults["ref"],
        actions=defaults["actions"],
    )


def migrate_exclusions(apps, schema_editor, exclusions, *, reverse=False):
    """Use stable rule IDs to preserve renamed defaults and local edits."""
    for label, pattern in exclusions.items():
        name = f"🚫 Exclude-{label}"
        pk = rule_id(name)
        fields = rule_fields(
            dict(
                ref="archivebox.crawls.models.Crawl",
                signal="BEFORE_QUEUE",
                enabled=True,
                actions=[
                    {
                        "type": "config_overrides",
                        "append": True,
                        "config_overrides": {"DISCOVERED_URL_DENYLIST": pattern},
                    },
                ],
            ),
        )
        migrate_rule(
            apps,
            schema_editor,
            pk=pk,
            name=name,
            defaults=fields,
            reverse=reverse,
        )
