from pathlib import Path

from django.apps import AppConfig as DjangoAppConfig

from . import tracker


class AppConfig(DjangoAppConfig):
    name = "abx_plugins.plugins.webtorrent"
    label = "abx_webtorrent"
    # A custom plugin mount and the bundled copy share a namespace. Even
    # an empty mount point gives Django two paths, so use the loaded app's.
    path = str(Path(__file__).parent)
    peer_tracker = tracker
