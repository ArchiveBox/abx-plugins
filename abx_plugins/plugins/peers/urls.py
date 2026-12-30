from functools import partial

from django.conf import settings
from django.urls import path
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.cache import never_cache

from .views import admin

host = settings.ARCHIVEBOX_HOST
urlpatterns = [
    path(
        "admin/peers/",
        never_cache(csrf_protect(partial(admin, host=host))),
        name="peers-index",
    ),
]
