from functools import partial

from django.conf import settings
from django.urls import path

from .views import view

urlpatterns = [
    path(
        "admin/storage/",
        partial(view, host=settings.ARCHIVEBOX_HOST),
        name="storage-index",
    ),
    path(
        "admin/storage/data/",
        partial(view, host=settings.ARCHIVEBOX_HOST, data=True),
        name="storage-data",
    ),
    path(
        "admin/storage/assets/<str:asset>",
        partial(view, host=settings.ARCHIVEBOX_HOST),
        name="storage-asset",
    ),
]
