"""Authenticated access to the same sessions as /admin/agent/."""

from abxpkg.exceptions import BinaryLoadError
from django.conf import settings
from django.http import HttpRequest
from ninja import Router, Schema
from ninja.errors import HttpError
from pydantic import Field

from .views import _runtime_settings

router = Router(tags=["Agent"])
routers = (("/agent/", router),)


class AgentPrompt(Schema):
    prompt: str = Field(min_length=1, max_length=8000)


@router.post("/session")
def prompt_agent(
    request: HttpRequest,
    body: AgentPrompt,
    session_id: str | None = None,
):
    """Start an admin session or send a follow-up, returning immediately."""
    if not body.prompt.strip():
        raise HttpError(400, "Provide a prompt.")
    return _session(request, session_id, body.prompt)


@router.get("/session")
def get_agent_session(request: HttpRequest, session_id: str):
    """Poll for current status and the latest eight messages including partial output."""
    return _session(request, session_id)


def _session(request, session_id, prompt=None):
    host = settings.ARCHIVEBOX_HOST
    config = host.request_config(request)
    if not config.get("OPENCODE_ENABLED"):
        raise HttpError(404, "Enable OpenCode in server settings.")
    if session_id == "":
        raise HttpError(400, "Provide a session ID.")
    runtime, options = _runtime_settings(request, config, host=host)
    try:
        if prompt is None:
            result = runtime.session_progress(options, session_id)
        else:
            session_id = runtime.start_session(
                options,
                title=prompt.strip().splitlines()[0][:120],
                prompt=prompt,
                session_id=session_id or "",
            )
            result = {"status": "submitted"}
    except ValueError:
        raise HttpError(400, "Check the session ID.")
    except (OSError, RuntimeError, BinaryLoadError):
        raise HttpError(
            503,
            "Check this session and the Agent settings in /admin/agent/.",
        )
    return {
        "session_id": session_id,
        "session_url": f"{options['archivebox_admin_url']}/agent/?session={session_id}",
        **result,
    }
