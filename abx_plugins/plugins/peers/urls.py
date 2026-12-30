from django.urls import path

from .views import admin, torrent

urlpatterns = [
    path("admin/peers/<uuid:key>/<str:digest>/", torrent, name="peers-torrent"),
    path("admin/peers/", admin, name="peers-index"),
]
