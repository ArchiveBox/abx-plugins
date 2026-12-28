from django.apps import AppConfig as DjangoAppConfig


class AppConfig(DjangoAppConfig):
    name = "abx_plugins.plugins.pdfgrid.app"
    label = "abx_pdfgrid"
