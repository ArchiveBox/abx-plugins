"""Opt-in Sentry initialization through the host's native Django app registry."""

from pathlib import Path

from django.apps import AppConfig as DjangoAppConfig
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from abx_plugins.plugins.base.utils import load_config


CONFIG_PATH = Path(__file__).with_name("config.json")


class AppConfig(DjangoAppConfig):
    name = "abx_plugins.plugins.sentry"
    label = "abx_sentry"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        host_config = getattr(settings, "CONFIG", None)
        config = load_config(
            CONFIG_PATH,
            global_config=host_config.model_dump(mode="json")
            if host_config is not None
            else {},
            environ={},
            hydrate_binaries=False,
            hydrate_user_agent=False,
        )
        if not config.SENTRY_ENABLED:
            return
        from .runtime import initialize, shutdown

        try:
            initialize(config)
            settings.MIDDLEWARE = [
                *settings.MIDDLEWARE,
                "abx_plugins.plugins.sentry.middleware.RequestAttributesMiddleware",
            ]
            self._shutdown = shutdown
        except (ValueError, RuntimeError) as error:
            raise ImproperlyConfigured(str(error)) from error

    def shutdown(self):
        close = getattr(self, "_shutdown", None)
        if close is not None:
            close()
