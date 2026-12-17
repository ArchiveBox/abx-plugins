from functools import partial

from django.conf import settings
from django.urls import path

from .views import view

urlpatterns = [
    path(
        "admin/graph/",
        partial(view, host=settings.ARCHIVEBOX_HOST),
        name="networkgraph-index",
    ),
    path(
        "admin/graph/data/",
        partial(view, host=settings.ARCHIVEBOX_HOST, data=True),
        name="networkgraph-data",
    ),
    path(
        "admin/graph/assets/<path:asset>",
        partial(view, host=settings.ARCHIVEBOX_HOST),
        name="networkgraph-asset",
    ),
]
