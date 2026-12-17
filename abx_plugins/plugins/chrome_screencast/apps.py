"""ArchiveBox routes for the screencast plugin's transient preview frames."""

import re
import logging

from django.apps import AppConfig as DjangoAppConfig


class _PreviewRequests(logging.Filter):
    path = r"(?:/api/v1/core/snapshot/[^/]+/screencast\.jpg|/api/v1/crawls/crawl/[^/]+/files/chrome_screencast/latest\.jpg)(?:\?[^ ]*)?"
    request = re.compile(rf'"GET {path} HTTP/[^\"]+" (?:2\d\d|30\d|404) .+')
    not_found = re.compile(rf"Not Found: {path}")

    def filter(self, record):
        if (
            record.name == "uvicorn.access"
            and isinstance(record.args, tuple)
            and len(record.args) == 5
        ):
            _, method, path, version, status = record.args
            message = f'"{method} {path} HTTP/{version}" {status} 0'
        else:
            message = record.getMessage()
        return not (
            self.request.fullmatch(message) or self.not_found.fullmatch(message)
        )


_preview_requests = _PreviewRequests()


class AppConfig(DjangoAppConfig):
    name = "abx_plugins.plugins.chrome_screencast"
    label = "abx_chrome_screencast"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        for name in (
            "django.server",
            "django.request",
            "django.channels.server",
            "uvicorn.access",
            "daphne.access",
        ):
            logging.getLogger(name).addFilter(_preview_requests)
