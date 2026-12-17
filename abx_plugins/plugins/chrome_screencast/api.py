"""ArchiveBox routes for the screencast plugin's transient preview frames."""

import os
from hashlib import sha256
from pathlib import Path


from django.conf import settings

from django.http import HttpRequest
from ninja import Router

router = Router(tags=["Live previews"])


@router.get(
    "/snapshot/{snapshot_id}/screencast.jpg",
    auth=None,
    url_name="snapshot_screencast",
)
def snapshot_screencast(request: HttpRequest, snapshot_id: str):
    return _snapshot_response(
        request,
        settings.ARCHIVEBOX_HOST.capture_context(request, snapshot_id=snapshot_id),
    )


crawl_router = Router(tags=["Live previews"])


@crawl_router.get(
    "/crawl/{crawl_id}/files/chrome_screencast/latest.jpg",
    auth=None,
    url_name="crawl_screencast",
)
def crawl_screencast(request: HttpRequest, crawl_id: str):
    return _crawl_response(
        request,
        settings.ARCHIVEBOX_HOST.capture_context(request, crawl_id=crawl_id),
    )


routers = (("/core/", router), ("/crawls/", crawl_router))


def _response(request, file, started_at=None):
    from django.http import FileResponse
    from ninja.errors import HttpError
    from abx_plugins.plugins.base.django import (
        RangedFileReader,
        _is_asgi_request,
        _stream_ranged_file_async,
    )

    if started_at is not None and os.fstat(file.fileno()).st_mtime < started_at:
        file.close()
        raise HttpError(404, "No frame for this capture yet")
    response = FileResponse(
        file,
        content_type="image/jpeg",
        headers={
            "Cache-Control": "no-store, no-cache, max-age=0, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
            "X-Content-Type-Options": "nosniff",
        },
    )
    if _is_asgi_request(request):
        response.streaming_content = _stream_ranged_file_async(RangedFileReader(file))
    return response


def _started_at(request):
    from ninja.errors import HttpError

    try:
        return float(request.GET["after"]) if request.GET.get("after") else None
    except ValueError:
        raise HttpError(400, "Invalid screencast start time")


def _snapshot_response(request, context):
    from ninja.errors import HttpError

    started_at = _started_at(request)
    candidates = context["output_dirs"]
    live_root = Path(context["tmp_dir"]) / "chrome_screencast"
    for directory in candidates:
        try:
            frame = (
                live_root
                / sha256(os.path.abspath(directory).encode()).hexdigest()
                / "latest.jpg"
            ).open("rb")
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            continue
        if started_at is not None and os.fstat(frame.fileno()).st_mtime < started_at:
            frame.close()
            continue
        return _response(request, frame)
    raise HttpError(404, "No frame for this capture yet")


def _crawl_response(request, context):
    from ninja.errors import HttpError

    path = "chrome_screencast/latest.jpg"
    started_at = _started_at(request)
    live_root = Path(context["tmp_dir"]) / "chrome_screencast"
    for directory in context["output_dirs"]:
        try:
            file = (
                live_root
                / sha256(os.path.abspath(directory).encode()).hexdigest()
                / "latest.jpg"
            ).open("rb")
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            continue
        return _response(request, file, started_at)
    directories = [Path(path) for path in context["output_dirs"]]
    root = next(
        (directory for directory in directories if directory.exists()),
        directories[0],
    ).resolve()
    archived = (root / path).resolve()
    if not archived.is_relative_to(root):
        raise HttpError(404, "Crawl file not found")
    try:
        file = archived.open("rb")
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        raise HttpError(404, "Crawl file not found")
    return _response(request, file, started_at)
