from django.apps import AppConfig as DjangoAppConfig


class AppConfig(DjangoAppConfig):
    name = "abx_plugins.plugins.vidgrid.app"
    label = "abx_vidgrid"
