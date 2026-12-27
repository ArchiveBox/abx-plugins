"""Share archived site icons across captures without slowing list rendering."""

from inspect import iscoroutinefunction

from asgiref.sync import sync_to_async
from django.http import Http404
from django.urls import resolve
from django.utils.decorators import sync_and_async_middleware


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
