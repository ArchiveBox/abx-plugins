"""Optional Django app, routes, WebSockets, and CLI commands."""

from django.apps import AppConfig as DjangoAppConfig


class AppConfig(DjangoAppConfig):
    name = "abx_plugins.plugins.opencode"
    label = "abx_opencode"
    default_auto_field = "django.db.models.BigAutoField"
