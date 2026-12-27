from functools import partial

from django.conf import settings
from django.urls import path

from .views import view

urlpatterns = [
    path(
        "admin/citationgraph/<str:pk>/",
        partial(view, host=settings.ARCHIVEBOX_HOST),
        name="citationgraph-paper",
    ),
]
