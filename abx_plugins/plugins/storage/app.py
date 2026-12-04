"""Plugin-owned administration routes for dfdu storage inspection."""

from functools import partial
from pathlib import Path
import json
import asyncio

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
        StreamingHttpResponse,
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
            # The POST stream is the page's lifetime, not a durable background
            # job. Django cancels the iterator on disconnect, closing the pipe.
            action = request.POST.get("action", "scan")
            if action == "cancel":
                scan.cancel(config)
                return JsonResponse(scan.status(config), status=202, headers=headers)
            if action not in {"scan", "rescan"}:
                return JsonResponse(
                    {"error": "Invalid storage action"},
                    status=400,
                    headers=headers,
                )

            async def watch():
                scan.cancel(config)
                starting = asyncio.create_task(
                    asyncio.to_thread(scan.start, config, refresh=action == "rescan"),
                )
                try:
                    process = await asyncio.shield(starting)
                    if process is None:
                        return
                    while process.poll() is None:
                        yield b".\n"
                        await asyncio.sleep(0.5)
                finally:
                    # Even a disconnect during startup must close the new pipe.
                    process = await starting
                    if process is not None:
                        assert process.stdin is not None
                        process.stdin.close()
                        await asyncio.to_thread(process.wait)

            return StreamingHttpResponse(
                watch(),
                content_type="text/plain",
                headers={**headers, "X-Accel-Buffering": "no"},
            )
        try:
            path = request.GET.get("path", "")
            mode = request.GET.get("view", "files")
            metric = request.GET.get("metric", "disk")
            query = request.GET.get("q", "")
            offset = int(request.GET.get("offset", "0"))
            collection_bytes = int(request.GET.get("collection_bytes", "0"))
            group = request.GET.get("group", "")
            group_path = request.GET.get("group_path", "[]")
            if len(group_path) > 4096:
                raise ValueError("Invalid storage grouping")
            values = json.loads(group_path)
            if (
                not isinstance(values, list)
                or len(values) > 5
                or any(not isinstance(value, str) for value in values)
            ):
                raise ValueError("Invalid storage grouping")
            if (
                mode not in {"files", "map", "largest"}
                or metric not in {"disk", "apparent"}
                or not 0 <= collection_bytes <= 2**63 - 1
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
                group=group.split(",") if group else (),
                group_path=values,
                collection_bytes=collection_bytes,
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
