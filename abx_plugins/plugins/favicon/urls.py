from functools import partial

from django.conf import settings
from django.urls import path

from .views import favicon

urlpatterns = [
    path(
        "favicons/<str:domain>",
        partial(favicon, host=settings.ARCHIVEBOX_HOST),
        name="domain-favicon",
    ),
]
