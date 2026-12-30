from django.apps import AppConfig as DjangoAppConfig


class AppConfig(DjangoAppConfig):
    name = "abx_plugins.plugins.twocaptcha.app"
    label = "abx_twocaptcha"
