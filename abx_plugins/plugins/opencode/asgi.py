from functools import partial

from django.conf import settings

from .archivebox.views import websocket_view

application = partial(websocket_view, host=settings.ARCHIVEBOX_HOST)
