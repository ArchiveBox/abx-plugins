from functools import partial

from django.conf import settings
from django.urls import path
from django.views.decorators.gzip import gzip_page

from .views import view

page = partial(view, host=settings.ARCHIVEBOX_HOST)
data = gzip_page(partial(page, data=True))
urlpatterns = [
    path("admin/bandwidth/", page, name="bandwidth-index"),
    path("admin/bandwidth/data/", data, name="bandwidth-data"),
    path("admin/bandwidth/assets/<str:asset>", page, name="bandwidth-asset"),
]
