from django.apps import AppConfig as DjangoAppConfig
from django.conf import settings


class AppConfig(DjangoAppConfig):
    name = "abx_plugins.plugins.favicon"
    label = "abx_favicon"

    def ready(self):
        # Public icons have no session or machine settings. Avoid loading both
        # on every cache hit, including on isolated replay origins.
        index = settings.MIDDLEWARE.index(
            "django.middleware.security.SecurityMiddleware",
        )
        settings.MIDDLEWARE.insert(
            index + 1,
            "abx_plugins.plugins.favicon.middleware.FaviconMiddleware",
        )
