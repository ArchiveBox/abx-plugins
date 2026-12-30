"""Durable requests and connections. Discovery never inserts rows."""

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.db import models, transaction
from django.db.models import CASCADE, SET_NULL, OneToOneField
from signal_webhooks.fields import TokenField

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
        username = f"peer-{name[:130]}-{self.pk.hex[-10:]}"
        if self.user_id and (user := self.user):
            user.username = username
            user.save(update_fields=["username"])
        else:
            self.user = User.objects.create_user(username=username)
        if self.folder_id:
            folder = self.folder
            label = name[:100]
            siblings = Folder.objects.filter(parent=folder.parent, name=label)
            if siblings.exclude(pk=folder.pk).exists():
                label = f"{name[:88]}-{folder.pk.hex[-10:]}"
            folder.name = label
            folder.save()

    def grant(self, query, owner):
        if query:
            options = dict(permissions="private", owner=owner)
            parents = Folder.objects.filter(parent=None)
            parent, _ = parents.get_or_create(name="Shares", defaults=options)
            # Never repurpose someone else's folder or inherit existing access.
            if parent.permissions != "private" or parent.owner_id != owner.pk:
                raise ValueError("Shares must be a private folder you own.")
            if parent.shared_with.exists() or parent.editors.exists():
                raise ValueError("Shares must be private.")
            if not self.folder_id:
                self.folder = Folder(parent=parent, **options)
            self.folder.rules = {"query": query}
            self.folder_id = self.folder.pk
            self.rename(self.name)
            self.folder.shared_with.add(self.user)
        elif self.folder_id:
            self.folder.shared_with.remove(self.user)
            # Keep the private saved search for reuse if sharing resumes.
        self.save()

    def selection(self):
        folder = self.folder
        if folder and folder.rules and folder.rules.get("query"):
            if folder.shared_with.filter(pk=self.user_id).exists():
                return folder.rules["query"], Snapshot.objects.in_folder(folder.pk)
        return "", Snapshot.objects.none()

    @transaction.atomic
    def revoke(self):
        # This dedicated passwordless account owns only the restricted key.
        # Cascading from it removes both token and grant, freeing its name.
        user = self.user
        if not user or user.is_staff or user.is_superuser or user.has_usable_password():
            raise ValueError("Check the peer account before disconnecting.")
        user.delete()
