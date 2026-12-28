from functools import partial

from django.conf import settings
from django.urls import path
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.cache import never_cache

from .views import admin, endpoint

host = settings.ARCHIVEBOX_HOST
urlpatterns = [
    path(
        "admin/peers/",
        never_cache(csrf_protect(partial(admin, host=host))),
        name="peers-index",
    ),
    # Server messages authenticate with peer keys and ignore login cookies.
    path(
        "peers/v1/",
        csrf_exempt(never_cache(partial(endpoint, host=host))),
        name="peers-endpoint",
    ),
]
