"""Durable requests and connections. Discovery never inserts rows."""

import json
from uuid import UUID

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.db import models, transaction
from django.core.signing import BadSignature, Signer
from django.db.models import CASCADE, SET_NULL, OneToOneField
from signal_webhooks.fields import TokenField

from .bookmarks import TITLES

APIToken = apps.get_model("api.APIToken", require_ready=False)
Folder = apps.get_model("core.Folder", require_ready=False)
Snapshot = apps.get_model("core.Snapshot", require_ready=False)


class Peer(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    name = models.CharField(max_length=253)
    version = models.CharField(max_length=48)
    adapter = models.CharField(max_length=32, default="archivebox")
    catalog_url = models.URLField(max_length=2048, blank=True)
    statuses = [
        ("available", "Available"),
        ("incoming", "Incoming"),
        ("sent", "Sent"),
        ("connected", "Connected"),
    ]
    status = models.CharField(max_length=10, choices=statuses)
    user_id: int | None
    user = OneToOneField(
        str(settings.AUTH_USER_MODEL),
        CASCADE,
        null=True,
        related_name="+",
    )
    folder_id: UUID | None
    folder = OneToOneField("core.Folder", SET_NULL, null=True, related_name="+")
    api_key = TokenField(max_length=256, blank=True, editable=False)
    addresses = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    modified_at = models.DateTimeField(auto_now=True)
    last_seen = models.DateTimeField(null=True)

    def rename(self, name):
        # UUIDs own the grant. A collision or rename must never attach an
        # existing account or a folder belonging to a different connection.
        self.name = name
        # External services receive selected data from the worker. They
        # never need an ArchiveBox account, API token or local read access.
        if self.adapter == "archivebox":
            username = f"peer-{name[:130]}-{self.pk.hex[-10:]}"
            if self.user_id and (user := self.user):
                user.username = username
                user.save(update_fields=["username"])
            else:
                self.user = User.objects.create_user(username=username)
        if folder := self.folder:
            label = name[:100]
            siblings = Folder.objects.filter(parent=folder.parent, name=label)
            if siblings.exclude(pk=folder.pk).exists():
                label = f"{name[:88]}-{folder.pk.hex[-10:]}"
            folder.name = label
            folder.save()

    @property
    def include_files(self):
        # File access belongs to this specific grant. Disabled connections
        # lose the grant, and older searches authorize metadata only.
        return bool(
            self.folder and (self.folder.rules or {}).get("include_files") is True,
        )

    @property
    def import_after(self):
        if self.adapter in TITLES and self.folder and self.folder.rules:
            return self.folder.rules.get("import_after")
        return None

    @property
    def import_wacz(self):
        return bool(
            self.adapter == "browsertrix"
            and self.folder
            and self.folder.rules
            and self.folder.rules.get("import_wacz") is True,
        )

    @property
    def sync_tags(self):
        return bool(
            self.adapter in (*TITLES, "browsertrix")
            and self.folder
            and self.folder.rules
            and self.folder.rules.get("sync_tags") is True,
        )

    def share_signer(self, owner, query, files):
        # Folder searches can be edited outside the connection dialog. Only
        # consent for this exact recipient, selection and payload is valid.
        # A native peer keeps its identity when its network address changes.
        account = (
            None
            if self.adapter == "archivebox"
            else [self.addresses, self.catalog_url, self.api_key]
        )
        return Signer(
            salt=json.dumps(
                ["peers", self.adapter, self.pk.hex, str(owner), files, query, account],
            ),
        )

    def approved(self, matches):
        files = self.adapter in ("archivebox", "browsertrix") or self.include_files
        if not self.folder:
            return matches.none()
        rules = self.folder.rules
        signer = self.share_signer(self.folder.owner_id, rules["query"], files)
        try:
            scope = signer.unsign_object(rules.get("approval") or "")
        except BadSignature:
            # Even public metadata must stay within the approved search.
            return matches.none()
        return settings.ARCHIVEBOX_HOST.approved_captures(matches, scope, files=files)

    def grant(
        self,
        query,
        owner,
        *,
        approval,
        include_files=False,
        import_after=None,
        import_wacz=False,
        sync_tags=False,
    ):
        if query or import_after is not None or import_wacz or sync_tags:
            from django_smart_folders.models import CHILDREN_RULES

            options = dict(permissions="private", owner=owner)
            parents = Folder.objects.filter(parent=None)
            parent, _ = parents.get_or_create(name="Shares", defaults=options)
            # Never repurpose someone else's folder or inherit existing access.
            if parent.permissions != "private" or parent.owner_id != owner.pk:
                raise ValueError("Shares must be a private folder you own.")
            if parent.shared_with.exists() or parent.editors.exists():
                raise ValueError("Shares must be private.")
            folder = self.folder or Folder(parent=parent, **options)
            if folder.owner_id != owner.pk or folder.permissions != "private":
                raise ValueError("Choose a private folder you own.")
            # Inbound-only connections still need a private owner and a
            # revocable grant. A childless folder selects nothing, and only
            # an explicit query ever authorizes publishing local data.
            rules: dict[str, object] = (
                {"query": query} if query else dict(CHILDREN_RULES)
            )
            if import_after is not None:
                rules["import_after"] = import_after
            if import_wacz:
                rules["import_wacz"] = True
            if sync_tags:
                rules["sync_tags"] = True
            if approval:
                rules["approval"] = approval
            if include_files:
                rules["include_files"] = True
            folder.rules = rules
            self.folder = folder
            self.rename(self.name)
            if self.user_id:
                folder.shared_with.add(self.user)
        elif self.adapter != "archivebox":
            self.folder = None
        elif folder := self.folder:
            folder.shared_with.remove(self.user)
            # The saved search can be reused, but revoking access must also
            # withdraw consent if the same search is later selected again.
            if folder.rules and folder.rules.pop("approval", None):
                folder.save(update_fields=["rules"])
        if self.adapter == "archivebox":
            self.save()
        else:
            # Do not overwrite the worker's claim with a stale form value.
            self.save(update_fields=["folder", "modified_at"])

    def selection(self):
        folder = self.folder
        if folder and folder.rules and folder.rules.get("query"):
            if self.adapter != "archivebox":
                # A folder made editable by a member cannot authorize an
                # external write, even after the original share was approved.
                if (
                    self.status == "connected"
                    and folder.permissions == "private"
                    and folder.owner
                    and folder.owner.is_active
                    and folder.owner.is_superuser
                    and not folder.editors.exists()
                    and not folder.shared_with.exists()
                ):
                    from .publish import public_only

                    matches = Snapshot.objects.in_folder(folder.pk)
                    if self.adapter == "instapaper":
                        # Instapaper requires a user action for each addition.
                        # Re-check the exact tag and visibility even if a saved
                        # search was subsequently edited outside the Peers UI.
                        matches = matches.filter(
                            permissions="public",
                            tags__name="instapaper",
                        )
                    if public_only(self.adapter):
                        matches = matches.filter(permissions="public")
                    return folder.rules["query"], self.approved(matches)
            elif (
                self.status == "connected"
                and not folder.editors.exists()
                and folder.owner
                and folder.owner.is_active
                and folder.owner.is_superuser
                and folder.permissions == "private"
                and folder.shared_with.filter(pk=self.user_id).exists()
            ):
                return folder.rules["query"], self.approved(
                    Snapshot.objects.in_folder(folder.pk),
                )
        return "", Snapshot.objects.none()

    @transaction.atomic
    def revoke(self):
        # This dedicated passwordless account owns only the restricted key.
        # Cascading from it removes both token and grant, freeing its name.
        user = self.user
        if not user or user.is_staff or user.is_superuser or user.has_usable_password():
            raise ValueError("Check the peer account before disconnecting.")
        user.delete()
