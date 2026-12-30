from django.apps import AppConfig as DjangoAppConfig


class AppConfig(DjangoAppConfig):
    name = "abx_plugins.plugins.github.app"
    label = "abx_github"
