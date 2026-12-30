from django.urls import path

from .views import admin

urlpatterns = [path("admin/peers/", admin, name="peers-index")]
