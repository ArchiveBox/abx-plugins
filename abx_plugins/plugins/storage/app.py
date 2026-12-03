"""Plugin-owned administration routes for dfdu storage inspection."""

from functools import partial
from pathlib import Path

from . import scan

ROOT = Path(__file__).parent


def get_urlpatterns(host):
    from django.urls import path

    return [
        path("admin/storage/", partial(view, host=host), name="storage-index"),
        path(
            "admin/storage/data/",
            partial(view, host=host, data=True),
            name="storage-data",
        ),
        path(
            "admin/storage/assets/<str:asset>",
            partial(view, host=host),
            name="storage-asset",
        ),
    ]


def view(request, *, host, data=False, asset=None):
    from django.contrib.auth.views import redirect_to_login
    from django.http import (
        Http404,
        HttpResponse,
        HttpResponseForbidden,
        HttpResponseNotAllowed,
        JsonResponse,
    )
    from django.template import engines
    from django.views.static import serve

    user = host.authenticate(request)
    if not user or not user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if not user.is_active or not user.is_superuser:
        return HttpResponseForbidden()
    config = host.request_config(request)
    if not config.get("STORAGE_ENABLED", True):
        raise Http404
    if request.method not in (["GET", "POST"] if data else ["GET"]):
        return HttpResponseNotAllowed(["GET", "POST"] if data else ["GET"])
    if asset is not None:
        if asset not in {"storage.mjs", "storage.css"}:
            raise Http404
        return serve(request, asset, document_root=str(ROOT / "static"))
    headers = {"Cache-Control": "private, no-store"}
    if data:
        if request.method == "POST":
            # Use the host's normal CSRF middleware for this state-changing
            # request, just like the other admin forms.
            action = request.POST.get("action", "rescan")
            if action == "cancel":
                scan.cancel(config)
            elif action == "rescan":
                scan.start(config, refresh=True)
            else:
                return JsonResponse(
                    {"error": "Invalid storage action"},
                    status=400,
                    headers=headers,
                )
            return JsonResponse(scan.status(config), status=202, headers=headers)
        try:
            path = request.GET.get("path", "")
            mode = request.GET.get("view", "files")
            metric = request.GET.get("metric", "disk")
            query = request.GET.get("q", "")
            offset = int(request.GET.get("offset", "0"))
            if (
                mode not in {"files", "map", "largest"}
                or metric not in {"disk", "apparent"}
                or not 0 <= offset <= 10000000
                or len(path) > 4096
                or len(query) > 256
            ):
                raise ValueError("Invalid storage query")
            result = scan.browse(
                config,
                path=path,
                view=mode,
                metric=metric,
                query=query,
                offset=offset,
                hidden=request.GET.get("hidden", "1") == "1",
            )
        except ValueError as error:
            return JsonResponse({"error": str(error)}, status=400, headers=headers)
        return JsonResponse(result, headers=headers)
    context = {
        **host.admin_context(request),
        "admin_url": host.route_urls(request)["admin"] + "/",
    }
    return HttpResponse(
        engines["django"]
        .from_string((ROOT / "templates/index.html").read_text())
        .render(context, request),
        headers=headers,
    )
