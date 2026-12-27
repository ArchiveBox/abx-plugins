"""Share archived site icons across captures without slowing list rendering."""

import re
from functools import lru_cache

from django.http import HttpResponse
from django.urls import reverse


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
