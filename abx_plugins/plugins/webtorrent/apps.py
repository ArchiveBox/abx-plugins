from django.apps import AppConfig as DjangoAppConfig

from . import tracker


class AppConfig(DjangoAppConfig):
    name = "abx_plugins.plugins.webtorrent"
    label = "abx_webtorrent"
    peer_tracker = tracker
