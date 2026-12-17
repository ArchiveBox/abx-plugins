from django.urls import path

from .views import asset

urlpatterns = [path("model-viewer/<str:filename>", asset, name="model-viewer")]
