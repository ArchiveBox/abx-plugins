"""Share archived site icons across captures without slowing list rendering."""

import re
from functools import lru_cache, partial
from inspect import iscoroutinefunction

from asgiref.sync import sync_to_async
from django.apps import AppConfig as DjangoAppConfig
from django.conf import settings
from django.http import Http404, HttpResponse
from django.urls import path, resolve, reverse
from django.utils.decorators import sync_and_async_middleware


class AppConfig(DjangoAppConfig):
    name = "abx_plugins.plugins.favicon"
    label = "abx_favicon"

    def ready(self):
        # Public icons have no session or machine settings. Avoid loading both
        # on every cache hit, including on isolated replay origins.
        index = settings.MIDDLEWARE.index(
            "django.middleware.security.SecurityMiddleware",
        )
        settings.MIDDLEWARE.insert(index + 1, f"{__name__}.FaviconMiddleware")


@sync_and_async_middleware
def FaviconMiddleware(get_response):
    def matches(request):
        return request.path_info.startswith("/favicons/") and request.method in {
            "GET",
            "HEAD",
        }

    def serve(request):
        match = resolve(request.path_info)
        if match.url_name == "domain-favicon":
            return match.func(request, **match.kwargs)
        raise Http404

    if iscoroutinefunction(get_response):

        async def async_middleware(request):
            if matches(request):
                return await sync_to_async(serve)(request)
            return await get_response(request)

        return async_middleware

    def middleware(request):
        if matches(request):
            return serve(request)
        return get_response(request)

    return middleware


@lru_cache(maxsize=2048)
def domain_favicon_url(domain):
    return reverse("domain-favicon", args=[domain])


def favicon(request, domain, *, host):
    if not re.fullmatch(r"[a-zA-Z0-9._:\[\]-]{1,260}", domain):
        return HttpResponse(status=204)
    # This route runs before authentication. Only the host can check that a
    # cached icon's source is still public. Older hosts cannot make that check.
    public_icon = getattr(host, "public_domain_favicon", None)
    icon = public_icon(domain.lower()) if public_icon else None
    if not icon:
        return HttpResponse(status=204, headers={"Cache-Control": "public, max-age=30"})
    data, content_type = icon
    # Icons can be SVG. Keep standalone navigation inert on every host.
    return HttpResponse(
        data,
        content_type=content_type,
        headers={
            "Cache-Control": "public, max-age=0, must-revalidate",
            "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
            "X-Content-Type-Options": "nosniff",
        },
    )


def get_urlpatterns(host):
    return [
        path(
            "favicons/<str:domain>",
            partial(favicon, host=host),
            name="domain-favicon",
        ),
    ]
