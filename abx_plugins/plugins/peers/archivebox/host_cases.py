"""Peer permissions and connection visibility in the host's Django test database."""

from secrets import token_hex
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from django.apps import apps
from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse
from archivebox.tests.conftest import (
    ADMIN_TEST_HOST,
    API_TEST_HOST,
    set_persona_cookies,
)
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
from abx_plugins.plugins.peers.app.models import APIToken, Peer, Snapshot
from abx_plugins.plugins.peers.app.publish import capability, public_only, records
from abx_plugins.plugins.peers.app.state import VERSION
from abx_plugins.plugins.webtorrent import tracker


class PeerPermissions(TestCase):
    """Exercise the installed host's users, restricted keys and peer status view."""

    @classmethod
    def setUpTestData(cls):
        # Collection initialization normally registers the machine. A fresh
        # Django test database has only migrations, and status is read-only.
        apps.get_model("machine.Machine").current()
        cls.path = reverse("peers-index")
        users = User.objects
        cls.admin = users.create_user(uuid4().hex, is_superuser=True, is_staff=True)
        cls.staff = users.create_user(uuid4().hex, is_staff=True)
        cls.member = users.create_user(uuid4().hex)
        cls.public = capture(cls.admin, "https://docs.python.org/3/", "public")
        cls.unlisted = capture(
            cls.admin,
            "https://docs.python.org/3/library/",
            "unlisted",
        )
        cls.private = capture(
            cls.admin,
            "https://docs.python.org/3/tutorial/",
            "private",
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
            [],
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

    def share(self, peer, query):
        # Use the admin endpoint so a test grant has exactly the same signed
        # scope, visibility and Persona checks as a saved connection.
        self.client.force_login(self.admin)
        options = dict(share="specific" if query else "none", query=query)
        response = save(self.client, peer, **options)
        self.assertEqual(response.status_code, 200)
        if prompt := response.json().get("remote"):
            self.assertIn("review", prompt)
            response = save(
                self.client,
                peer,
                **options,
                share_action="confirmed",
                confirmation=prompt["confirmation"],
            )
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("remote", response.json())
        peer.refresh_from_db()

    def test_snapshot_api_follows_current_grant(self):
        client = Client(
            HTTP_HOST=API_TEST_HOST,
            HTTP_AUTHORIZATION=f"Bearer {self.local_key}",
        )
        # A connected peer can read explicitly shared private rows. Narrowing
        # or removing the grant must take effect with that same key immediately.
        for query, allowed in (
            ("domain:docs.python.org", [self.public, self.unlisted, self.private]),
            (archivebox.QUERIES["public"], [self.public, self.outside]),
            (archivebox.QUERIES["none"], []),
        ):
            with self.subTest(query=query):
                self.share(self.server, query)
                response = client.get("/api/v1/core/snapshots")
                self.assertEqual(response.status_code, 200)
                page = response.json()
                self.assertEqual(page["total_items"], len(allowed))
                self.assertCountEqual(
                    [row["id"] for row in page["items"]],
                    [s.pk.hex for s in allowed],
                )
                for snapshot in (
                    self.public,
                    self.unlisted,
                    self.private,
                    self.outside,
                ):
                    detail = client.get(f"/api/v1/core/snapshot/{snapshot.pk.hex}")
                    self.assertEqual(
                        detail.status_code,
                        200 if snapshot in allowed else 404,
                    )
                    if snapshot in allowed:
                        self.assertEqual(detail.json()["url"], snapshot.url)

    def test_public_destinations_filter_the_grant(self):
        # Give every public destination a selection that includes private and
        # unlisted rows, so the adapter must enforce its own visibility limit.
        for peer in Peer.objects.filter(
            adapter__in=["kiwix", "bittorrent", *self.trackers],
        ):
            with self.subTest(adapter=peer.adapter, name=peer.name):
                self.share(peer, "domain:docs.python.org")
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
            APIToken.objects.filter(created_by=other.user, restricted=True).exists(),
        )

    def test_connection_access(self):
        peers = list(Peer.objects.all())
        self.assertEqual(
            {p.adapter for p in peers},
            set(adapters()) | set(self.trackers),
        )
        self.assertIn("webtorrent", self.trackers)
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(self.path, {"status": 1}).status_code, 403)
        self.client.force_login(self.staff)
        for peer in peers:
            with self.subTest(adapter=peer.adapter, name=peer.name):
                response = self.client.post(
                    self.path,
                    {"action": "disable", "key": peer.pk.hex},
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
                    allowed = snapshot_token_queryset(key)
                    assert allowed is not None
                    self.assertEqual(allowed.count(), 0)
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
                            }.isdisjoint(row),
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
                    bool(capability(peer, self.trackers)),
                    public or authenticated,
                )
                self.assertEqual(public_only(peer.adapter), not authenticated)


def save(client, peer, **args):
    return client.post(
        "/admin/peers/",
        {"action": "save", "key": peer.pk.hex, **args},
        HTTP_HOST=ADMIN_TEST_HOST,
    )


def share_options(peer, files, private):
    draft = dict(
        share="specific",
        query="permissions:public AND tags:^instapaper$"
        if peer.adapter == "instapaper"
        else "tags:instapaper",
    )
    if files and not private:
        draft["include_files"] = "true"
    return draft


def selection(peer):
    peer.refresh_from_db()
    return {row.pk for row in peer.selection()[1]}


class TestSharing:
    # Each row says what the recipient can receive, independently of discovery
    # and credentials. The tests never send a request to a third-party account.
    @pytest.fixture(
        params=[
            ("archivebox", "", True, True),
            ("browsertrix", "https://app.browsertrix.com", True, True),
            ("kiwix", "https://kiwix.archivebox.io", True, False),
            ("bittorrent", "http://bt1.archive.org:6969/announce", True, False),
            ("webtorrent", tracker.urls[0], True, False),
            ("linkwarden", "https://cloud.linkwarden.app", False, True),
            ("karakeep", "https://cloud.karakeep.app", False, True),
            ("raindrop", "https://raindrop.io", False, True),
            ("instapaper", "https://www.instapaper.com", False, False),
        ],
        ids=lambda row: row[0],
    )
    def connection(self, request):
        adapter, url, files, private = request.param
        # Start at the connected state. New credentials belong only to this test
        # database. An offline ArchiveBox must still enforce local revocation.
        peer = Peer(
            pk=uuid4(),
            status="connected",
            adapter=adapter,
            addresses=[url] if url else [],
            api_key=token_hex(16),
        )
        if adapter == "webtorrent":
            peer.pk = uuid5(NAMESPACE_URL, url)
        peer.rename(adapter)
        peer.save()
        return peer, files, private

    @pytest.fixture
    def captures(self, admin_user):
        Persona = apps.get_model("personas.Persona")
        Crawl = apps.get_model("crawls.Crawl")
        persona, _ = Persona.objects.get_or_create(
            name="Anonymous",
            defaults={"created_by": admin_user},
        )
        crawl = Crawl.objects.create(
            urls="https://www.loc.gov/",
            persona=persona,
            created_by=admin_user,
        )
        signed = Crawl.objects.create(
            urls="https://www.nasa.gov/",
            created_by=admin_user,
        )
        set_persona_cookies(signed, "www.nasa.gov")
        tag = apps.get_model("core.Tag").objects.create(name="instapaper")
        rows = []
        for owner, url, visibility in [
            (crawl, "https://www.loc.gov/", "public"),
            (signed, "https://www.nasa.gov/", "public"),
            (crawl, "https://catalog.loc.gov/", "unlisted"),
            (crawl, "https://www.archives.gov/", "private"),
        ]:
            row = Snapshot.objects.create(
                crawl=owner,
                url=url,
                config={"PERMISSIONS": visibility},
            )
            row.tags.add(tag)
            rows.append(row)
        return rows

    def test_share_permissions(
        self,
        connection,
        captures,
        admin_client,
        django_user_model,
    ):
        peer, files, private = connection
        public, login, unlisted, personal = captures
        draft = share_options(peer, files, private)
        client = Client()
        staff = django_user_model.objects.create_user(username="reader", is_staff=True)
        assert save(client, peer, **draft).status_code == 302
        member = django_user_model.objects.create_user(username="member")
        client.force_login(member)
        assert save(client, peer, **draft).status_code == 403
        client.force_login(staff)
        assert (
            client.get(
                "/admin/peers/",
                {"count": "public"},
                HTTP_HOST=ADMIN_TEST_HOST,
            ).status_code
            == 403
        )
        assert save(client, peer, **draft).status_code == 403
        assert not selection(peer)
        response = save(admin_client, peer, **draft)
        assert response.status_code == 200, response.content
        if files or private:
            prompt = response.json()["remote"]
            review = prompt["review"]
            assert ("1 logged-in snapshot" in review) == files
            assert ("data-anonymize" in review) == files
            assert ("Private" in review) == private
            assert ("Unlisted" in review) == private
            assert "reader" not in review and "member" not in review
            assert not selection(peer)
            # A bare confirmation, a different filter, or a staff request with
            # a copied challenge must not authorize a grant.
            confirmed = dict(
                share_action="confirmed",
                confirmation=prompt["confirmation"],
            )
            assert save(client, peer, **draft, **confirmed).status_code == 403
            assert (
                "review"
                in save(admin_client, peer, **draft, share_action="confirmed").json()[
                    "remote"
                ]
            )
            assert (
                "review"
                in save(
                    admin_client,
                    peer,
                    **dict(draft, query="tags:^instapaper$"),
                    **confirmed,
                ).json()["remote"]
            )
            assert not selection(peer)
            response = save(admin_client, peer, **draft, **confirmed)
            assert response.status_code == 200, response.content
        expected = {public.pk, login.pk}
        if private:
            expected.update([unlisted.pk, personal.pk])
        assert selection(peer) == expected
        assert peer.folder.permissions == "private"
        # Snapshot counts open a user-bound view. A copied URL must not let
        # another staff member enumerate the administrator's selected records.
        params = {"shared": peer.pk.hex}
        assert (
            client.get("/admin/peers/", params, HTTP_HOST=ADMIN_TEST_HOST).status_code
            == 404
        )
        link = admin_client.get("/admin/peers/", params, HTTP_HOST=ADMIN_TEST_HOST)
        assert link.status_code == 302
        assert client.get(link.url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 403
        page = admin_client.get(link.url, HTTP_HOST=ADMIN_TEST_HOST)
        assert {row.pk for row in page.context["cl"].result_list} == expected
        for _, record in records(peer.selection()[1]):
            assert set(record) == {"type", "url", "title", "tags", "bookmarked_at"}
            assert record["tags"] == ["instapaper"]
        # A manual edit to the saved query cannot retain approval to disclose
        # credentials, private data or a broader set of public URLs.
        folder = peer.folder
        folder.rules = dict(
            folder.rules,
            query="permissions:public OR permissions:private",
        )
        folder.save()
        assert not selection(peer)
        assert save(admin_client, peer, share="none").status_code == 200
        assert not selection(peer)

    def test_recurring_shares(self, connection, captures, admin_client, admin_user):
        peer, files, private = connection
        public, login, unlisted, personal = captures
        set_persona_cookies(login.crawl)
        draft = share_options(peer, files, private)
        if not files:
            assert (
                save(admin_client, peer, **draft, include_files="true").status_code
                == 400
            )
        # Only public captures match at the start. A later change in visibility
        # must not be covered by the old public grant.
        unlisted.tags.clear()
        personal.tags.clear()
        result = save(admin_client, peer, **draft)
        assert result.status_code == 200, result.content
        assert selection(peer) == {public.pk, login.pk}
        tag = login.tags.get()
        unlisted.tags.add(tag)
        personal.tags.add(tag)
        set_persona_cookies(login.crawl, "www.nasa.gov")
        assert selection(peer) == ({public.pk} if files else {public.pk, login.pk})
        if files:
            prior = save(admin_client, peer, **draft).json()["remote"]
            assert "www.nasa.gov" in prior["review"]
            consent = dict(share_action="confirmed", confirmation=prior["confirmation"])
            # A second capture by the reviewed Persona arrives before clicking
            # Share anyway. It must not make this review stale.
            added = Snapshot.objects.create(
                crawl=login.crawl,
                url="https://www.nasa.gov/missions/",
                config={"PERMISSIONS": "public"},
            )
            added.tags.add(tag)
            result = save(admin_client, peer, **draft, **consent)
            assert result.status_code == 200 and "remote" not in result.json()
            assert {login.pk, added.pk} <= selection(peer)
            # Same Persona, new login domain. Replaying the first approval must
            # leave this capture pending, while the first domain keeps working.
            second = Snapshot.objects.create(
                crawl=login.crawl,
                url="https://science.nasa.gov/",
                config={"PERMISSIONS": "public"},
            )
            second.tags.add(tag)
            set_persona_cookies(login.crawl, "www.nasa.gov", "science.nasa.gov")
            new = save(admin_client, peer, **draft, **consent).json()["remote"]
            assert "science.nasa.gov" in new["review"]
            assert new["confirmation"] != prior["confirmation"]
            assert second.pk not in selection(peer) and login.pk in selection(peer)
            consent["confirmation"] = new["confirmation"]
            # A different Persona on an already approved domain also needs
            # review, even if both Personas belong to the same administrator.
            persona = apps.get_model("personas.Persona").objects.create(
                name="NASA",
                created_by=admin_user,
            )
            crawl = apps.get_model("crawls.Crawl").objects.create(
                urls=login.url,
                persona=persona,
                created_by=admin_user,
            )
            set_persona_cookies(crawl, "www.nasa.gov")
            another = Snapshot.objects.create(
                crawl=crawl,
                url="https://www.nasa.gov/news/",
                config={"PERMISSIONS": "public"},
            )
            another.tags.add(tag)
            assert another.pk not in selection(peer)
            refreshed = save(admin_client, peer, **draft, **consent).json()["remote"]
            assert "NASA" in refreshed["review"]
            assert {another.pk, second.pk}.isdisjoint(selection(peer))
            consent["confirmation"] = refreshed["confirmation"]
            assert save(admin_client, peer, **draft, **consent).status_code == 200
            assert {another.pk, second.pk} <= selection(peer)
        admin_user.is_superuser = False
        admin_user.save(update_fields=["is_superuser"])
        assert not selection(peer)
        admin_user.is_superuser = True
        admin_user.save(update_fields=["is_superuser"])
        folder = peer.folder
        folder.editors.add(admin_user)
        assert not selection(peer)
        folder.editors.clear()
        assert public.pk in selection(peer)
        if peer.adapter != "archivebox":
            addresses = peer.addresses
            peer.addresses = ["https://archivebox.io"]
            peer.save()
            assert not selection(peer)
            peer.addresses = addresses
            peer.api_key = token_hex(16)
            peer.save()
            assert not selection(peer)
            for action in ("disable", "enable"):
                assert (
                    admin_client.post(
                        "/admin/peers/",
                        dict(action=action, key=peer.pk.hex),
                        HTTP_HOST=ADMIN_TEST_HOST,
                    ).status_code
                    == 200
                )
                assert not selection(peer)
                assert not peer.folder_id
        else:
            peer.status = "sent"
            peer.save()
            assert not selection(peer)

    @pytest.mark.parametrize(
        "adapter",
        ["archiveorg", "archivetoday", "arquivo", "ghostarchive"],
    )
    def test_search_only_rejects_sharing(self, adapter, admin_client):
        apps.get_model("machine.Machine").current()
        peer = Peer.objects.create(
            pk=uuid4(),
            adapter=adapter,
            status="connected",
            name=adapter,
        )
        assert save(admin_client, peer, share="public").status_code == 400
        assert not selection(peer)
