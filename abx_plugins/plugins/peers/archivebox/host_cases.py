"""Peer permissions and connection visibility in the host's Django test database."""

from secrets import token_hex
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from archivebox.tests.conftest import ADMIN_TEST_HOST, API_TEST_HOST
from archivebox.tests.test_member_permissions import capture

from abx_plugins.plugins.peers.api import snapshot_token_queryset
from abx_plugins.plugins.peers.app import (
    adapters,
    archivebox,
    bittorrent,
    browsertrix,
    instapaper,
    kiwix,
    raindrop,
)
from abx_plugins.plugins.peers.app.models import APIToken, Peer
from abx_plugins.plugins.peers.app.publish import capability, public_only
from abx_plugins.plugins.peers.app.state import VERSION


class PeerPermissions(TestCase):
    """Exercise the installed host's users, restricted keys and peer status view."""

    @classmethod
    def setUpTestData(cls):
        # Collection initialization normally registers the machine. A fresh
        # Django test database has only migrations, and status is read-only.
        apps.get_model("machine.Machine").current()
        cls.path = reverse("peers-index")
        users = get_user_model().objects
        cls.admin = users.create_user(uuid4().hex, is_superuser=True, is_staff=True)
        cls.staff = users.create_user(uuid4().hex, is_staff=True)
        cls.member = users.create_user(uuid4().hex)
        cls.public = capture(cls.admin, "https://docs.python.org/3/", "public")
        cls.unlisted = capture(
            cls.admin, "https://docs.python.org/3/library/", "unlisted"
        )
        cls.private = capture(
            cls.admin, "https://docs.python.org/3/tutorial/", "private"
        )
        cls.outside = capture(cls.admin, "https://www.djangoproject.com/", "public")
        cls.local_key = token_hex(16)
        cls.server = archivebox.connect(
            dict(
                id="archivebox.io",
                version=VERSION,
                key=uuid4().hex,
                token=token_hex(16),
            ),
            "connected",
            cls.local_key,
            ["https://archivebox.io"],
        )
        # Use the actual catalog presets and tracker registry. Reading status
        # exercises the same serialization as the dialog without polling peers.
        for peer in (
            browsertrix.default_peer(),
            *kiwix.default_peers(),
            *bittorrent.tracker_peers(bittorrent.tracker_plugins({})).values(),
        ):
            peer.save()
        for adapter, url in {
            "karakeep": "https://cloud.karakeep.app",
            "linkwarden": "https://cloud.linkwarden.app",
            "raindrop": raindrop.ORIGIN,
            "instapaper": instapaper.ORIGIN,
        }.items():
            Peer.objects.create(
                pk=uuid5(NAMESPACE_URL, adapter + ":" + url),
                adapter=adapter,
                name=urlsplit(url).hostname,
                addresses=[url],
                status="connected",
                api_key=token_hex(16),
            )
        Peer.objects.exclude(adapter="archivebox").update(status="connected")
        Peer.objects.filter(adapter="browsertrix").update(api_key=token_hex(16))

    def setUp(self):
        self.client = Client(HTTP_HOST=ADMIN_TEST_HOST)
        self.trackers = bittorrent.tracker_plugins({})

    def test_snapshot_api_follows_current_grant(self):
        client = Client(
            HTTP_HOST=API_TEST_HOST, HTTP_AUTHORIZATION=f"Bearer {self.local_key}"
        )
        # A connected peer can read explicitly shared private rows. Narrowing
        # or removing the grant must take effect with that same key immediately.
        for query, allowed in (
            ("domain:docs.python.org", [self.public, self.unlisted, self.private]),
            (archivebox.QUERIES["public"], [self.public, self.outside]),
            (archivebox.QUERIES["none"], []),
        ):
            with self.subTest(query=query):
                self.server.grant(query, self.admin)
                response = client.get("/api/v1/core/snapshots")
                self.assertEqual(response.status_code, 200)
                page = response.json()
                self.assertEqual(page["total_items"], len(allowed))
                self.assertCountEqual(
                    [row["id"] for row in page["items"]], [s.pk.hex for s in allowed]
                )
                for snapshot in (
                    self.public,
                    self.unlisted,
                    self.private,
                    self.outside,
                ):
                    detail = client.get(f"/api/v1/core/snapshot/{snapshot.pk.hex}")
                    self.assertEqual(
                        detail.status_code, 200 if snapshot in allowed else 404
                    )
                    if snapshot in allowed:
                        self.assertEqual(detail.json()["url"], snapshot.url)

    def test_public_destinations_filter_the_grant(self):
        # Give every public destination a selection that includes private and
        # unlisted rows, so the adapter must enforce its own visibility limit.
        for peer in Peer.objects.filter(
            adapter__in=["kiwix", "bittorrent", *self.trackers]
        ):
            with self.subTest(adapter=peer.adapter, name=peer.name):
                peer.grant("domain:docs.python.org", self.admin)
                self.assertEqual(list(peer.selection()[1]), [self.public])

    def test_revocation_is_specific_to_one_connection(self):
        other = archivebox.connect(
            dict(
                id="web.archivebox.io",
                version=VERSION,
                key=uuid4().hex,
                token=token_hex(16),
            ),
            "connected",
            token_hex(16),
            ["https://web.archivebox.io"],
        )
        user_id = self.server.user_id
        self.assertNotEqual(user_id, other.user_id)
        self.server.revoke()
        self.assertFalse(Peer.objects.filter(pk=self.server.pk).exists())
        self.assertFalse(APIToken.objects.filter(created_by_id=user_id).exists())
        self.assertTrue(
            APIToken.objects.filter(created_by=other.user, restricted=True).exists()
        )

    def test_connection_access(self):
        peers = list(Peer.objects.all())
        self.assertEqual(
            {p.adapter for p in peers}, set(adapters()) | set(self.trackers)
        )
        self.assertIn("webtorrent", self.trackers)
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(self.path, {"status": 1}).status_code, 403)
        self.client.force_login(self.staff)
        for peer in peers:
            with self.subTest(adapter=peer.adapter, name=peer.name):
                response = self.client.post(
                    self.path, {"action": "disable", "key": peer.pk.hex}
                )
                self.assertEqual(response.status_code, 403)
                peer.refresh_from_db()
                self.assertEqual(peer.status, "connected")
                self.assertEqual(peer.selection()[0], "")
                if peer.adapter == "archivebox":
                    self.assertFalse(peer.user.has_usable_password())
                    self.assertFalse(peer.user.is_staff or peer.user.is_superuser)
                    key = APIToken.objects.get(created_by=peer.user)
                    self.assertTrue(key.restricted)
                    self.assertEqual(
                        list(key.permissions.values_list("codename", flat=True)),
                        ["view_snapshot"],
                    )
                    self.assertEqual(snapshot_token_queryset(key).count(), 0)
                else:
                    self.assertIsNone(peer.user_id)

    def test_credentials_stay_on_server(self):
        for user in (self.admin, self.staff):
            self.client.force_login(user)
            response = self.client.get(self.path, {"status": 1})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(self.local_key.encode(), response.content)
            rows = {row["key"]: row for row in response.json()["peers"]}
            for peer in Peer.objects.all():
                with self.subTest(adapter=peer.adapter, admin=user.is_superuser):
                    row = rows[peer.pk.hex]
                    self.assertEqual(row["state"], "connected")
                    if peer.api_key:
                        self.assertNotIn(peer.api_key.encode(), response.content)
                    if not user.is_superuser:
                        self.assertTrue(
                            {
                                "url",
                                "host",
                                "hasToken",
                                "feed",
                                "revision",
                                "delivery",
                            }.isdisjoint(row)
                        )

    def test_publishing_roles(self):
        for peer in Peer.objects.exclude(adapter="archivebox"):
            with self.subTest(adapter=peer.adapter):
                public = peer.adapter in {"kiwix", "bittorrent", *self.trackers}
                authenticated = peer.adapter in {
                    "browsertrix",
                    "karakeep",
                    "linkwarden",
                    "raindrop",
                    "instapaper",
                }
                peer.api_key = ""
                self.assertEqual(bool(capability(peer, self.trackers)), public)
                peer.api_key = token_hex(16)
                self.assertEqual(
                    bool(capability(peer, self.trackers)), public or authenticated
                )
                self.assertEqual(public_only(peer.adapter), not authenticated)
