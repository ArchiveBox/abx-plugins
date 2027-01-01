from functools import partial

from django.conf import settings
from django.urls import path
from django.views.decorators.gzip import gzip_page

from .views import view

urlpatterns = [
    path(
        "admin/bandwidth/",
        partial(view, host=settings.ARCHIVEBOX_HOST),
        name="bandwidth-index",
    ),
    path(
        "admin/bandwidth/data/",
        gzip_page(partial(view, host=settings.ARCHIVEBOX_HOST, data=True)),
        name="bandwidth-data",
    ),
    path(
        "admin/bandwidth/assets/<str:asset>",
        partial(view, host=settings.ARCHIVEBOX_HOST),
        name="bandwidth-asset",
    ),
]
