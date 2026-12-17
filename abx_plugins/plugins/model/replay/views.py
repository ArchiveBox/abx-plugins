from django.http import Http404, HttpResponse

from .assets import serve_replay_asset_response


def asset(request, filename):
    response = serve_replay_asset_response(
        f"replay/model-viewer/{filename}",
        request.archivebox_config,
        HttpResponse,
    )
    if response is None:
        raise Http404
    return response
