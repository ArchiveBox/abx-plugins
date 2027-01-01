from __future__ import annotations

import asyncio
import atexit
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import signal
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

import psutil

if TYPE_CHECKING:
    import httpx

from abx_plugins.plugins.base.agents import agent_skills

_PROCESS: subprocess.Popen | None = None
_PROCESS_READY: subprocess.Popen | None = None
_PROCESS_SETTINGS: bytes | None = None
_PROVIDER_KEYS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_COMPATIBLE_API_KEY")
_PROCESS_LOCK = threading.Lock()
_SESSION_LOCK = threading.Lock()
_ASSETS: dict[tuple[str, str, bytes], tuple[bytes, str]] = {}
_SERVER_PASSWORDS: dict[str, str] = {}
_SERVER_USERNAME = "opencode"
_LOGGER = logging.getLogger(__name__)
_PROXY_PREFIX = "/admin/agent/opencode"
_CONFIG_PATH = Path(__file__).with_name("config.json")
_ServerState = Literal["down", "ready", "unavailable", "unsecured"]
_ReadinessKey = tuple[str, str, tuple[str, str]]
_INFLIGHT_READINESS: WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    dict[_ReadinessKey, asyncio.Task[_ServerState]],
] = WeakKeyDictionary()
# Collections can be huge: never create checkpoint repos. Let OpenCode choose
# an available model instead of pinning a provider model that can be retired.
_DEFAULT_CONFIG = """{
  "$schema": "https://opencode.ai/config.json",
  "snapshot": false
}
"""
_COLLECTION_IGNORE = (
    "# ArchiveBox: do not recursively index collection payloads or agent state.\n*\n"
)

_TEXT_CONTENT_TYPES = (
    "text/html",
    "text/css",
    "text/javascript",
    "application/javascript",
    "application/x-javascript",
)
_HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}
_ARCHIVEBOX_SKILL = """---
name: archivebox
description: Use ArchiveBox's CLI and local REST API from an ArchiveBox collection.
---

You are running inside an ArchiveBox collection directory.

- ArchiveBox collection directory: {archivebox_data_dir}
- ArchiveBox BASE_URL: {archivebox_base_url}
- ArchiveBox Admin URL: {archivebox_admin_url}
- ArchiveBox REST API URL: {archivebox_api_url}
- Prefer the `archivebox` CLI for authenticated changes, e.g. `archivebox add`, `archivebox schedule`, `archivebox update`, and `archivebox shell`.
- Run ArchiveBox CLI commands from the ArchiveBox collection directory above.
- Keep scripts in the webhook's Python/shell action field when practical so admins can edit them in the UI; avoid ad-hoc script files.
1. Inspect config, the plugin catalog and UI/API for existing or near matches: OCR, media/subtitles/transcripts, 3D/CAD, PDFs/papers, Git/forums. Prefer an existing extension, library or CLI over custom internals.
2. Compose native features or Rules Engine webhooks/hooks/Python/shell before writing custom code; stay within authorized scope.
3. Write custom code last, or when directly requested: copy a comparable built-in into `custom_plugins/<name>/`, use existing discovery/config registration, `config.json`, templates, helpers, tests and browser access. Preserve signal handling, stdout JSONL/stderr diagnostics and hook naming. Explain WHY complex code is needed. Declare dependencies with the existing `#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3` header.
- When present, read the managed `opencode/server_context.md` instructions for current Importers, Domains, Rules Engine, and settings workflows; keep this editable skill for collection-specific guidance.
- You can add custom plugins in `{archivebox_data_dir}/custom_plugins/<name>/` for new extraction, preparation, or cleanup steps during archiving.
- Follow existing plugin conventions, test on one snapshot, and restart the ArchiveBox server via Supervisor to load the changes.
- This collection can contain millions of snapshots and OpenCode's own state. Never recursively scan, glob, grep, index, or run Git over the collection or its subdirectories. Use the ArchiveBox database/CLI/API to find snapshot IDs and paths, then read only the specific files needed.
- Get command help with `archivebox list --help`, `archivebox add --help`, `archivebox schedule --help`, etc. Do not use `archivebox help <command>`.
- Use `--depth=0` by default. Only use recursive crawling when the user explicitly asks for it; use `--depth=1` when you need pages one hop out.
- Before any recursive crawl, constrain scope with ArchiveBox config such as `CRAWL_MAX_URLS`, `CRAWL_MAX_SIZE`, `SNAPSHOT_MAX_*`, `URL_ALLOWLIST`, `URL_DENYLIST`, and related limits.
- Respect the configured `archivebox config --get ONLY_NEW` behavior unless the user explicitly says otherwise. Remind users that expected crawl URLs can be skipped when the collection already contains snapshots with the same URL.
- Always audit newly discovered crawl URLs before letting a crawl run broadly. Treat junk URLs such as privacy policies, legal pages, tag archives, sitemap files, feeds, login/logout URLs, and other low-value boilerplate as unwanted unless the user explicitly asked to archive them.
- Always watch crawl output and logs as the crawl progresses, and correct errors early instead of waiting until the crawl finishes.
- If a crawl contains bad URLs, pause it, edit the crawl's `urls` field to remove them, delete any unneeded snapshots already created under that crawl, then resume the crawl.
- Use `archivebox shell -c '...'` or `archivebox shell <<'PY' ... PY` for Django ORM work. Shell Plus prints an import banner first; keep stderr visible while debugging.
- Use full ArchiveBox module paths in shell code: `from archivebox.crawls.models import Crawl, CrawlSchedule` and `from archivebox.core.models import Snapshot, ArchiveResult`.
- If a model/field/relation is unclear, inspect `_meta.fields` before guessing, e.g. `archivebox shell -c "from archivebox.crawls.models import Crawl; print([f.name for f in Crawl._meta.fields])"`.
- Use `archivebox config --get BASE_URL` only to verify the configured base URL; prefer the seeded URLs above for API/admin requests.
- Use `$ARCHIVEBOX_API_URL` for REST API inspection when helpful. Do not assume admin session cookies authenticate API subdomain requests; prefer CLI/shell for authenticated mutations unless the admin provides or asks you to create an API token.
- Discover REST endpoints from `${{ARCHIVEBOX_API_URL}}v1/openapi.json`; crawl endpoints live under `/api/v1/crawls/`, snapshots under `/api/v1/core/`.
- Do not bypass ArchiveBox auth, expose API keys, or modify config unless the admin explicitly asks.
- After creating crawls or snapshots, report the crawl/snapshot IDs and the exact command or API request used.
"""


def _signal_owned_process(process: subprocess.Popen, sig: signal.Signals) -> None:
    try:
        os.killpg(process.pid, sig)
    except OSError:
        try:
            process.send_signal(sig)
        except ProcessLookupError:
            pass


def _owned_process_group_running(process: subprocess.Popen) -> bool:
    for member in psutil.process_iter(["pid", "status"]):
        try:
            if os.getpgid(member.pid) != process.pid:
                continue
            if member.info["status"] != psutil.STATUS_ZOMBIE:
                return True
            # On Linux the thread-group leader can exit before the other
            # threads release shared descriptors, including the listener.
            if sys.platform == "linux" and member.num_threads() > 1:
                return True
        except (OSError, psutil.Error):
            continue
    return False


def _stop_owned_process(process: subprocess.Popen | None = None) -> None:
    global _PROCESS, _PROCESS_READY
    owned_process = process or _PROCESS
    if owned_process is None:
        return
    if _owned_process_group_running(owned_process):
        _signal_owned_process(owned_process, signal.SIGCONT)
        _signal_owned_process(owned_process, signal.SIGTERM)
        deadline = time.monotonic() + 5
        while (
            _owned_process_group_running(owned_process) and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        if _owned_process_group_running(owned_process):
            _signal_owned_process(owned_process, signal.SIGKILL)
            kill_deadline = time.monotonic() + 1
            while (
                _owned_process_group_running(owned_process)
                and time.monotonic() < kill_deadline
            ):
                time.sleep(0.05)
    elif owned_process.poll() is None:
        # A caller may supply a process without its own process group.  In that
        # case there is no group to signal, but the process still needs to be
        # resumed before SIGTERM can take effect if it was stopped.
        owned_process.send_signal(signal.SIGCONT)
        owned_process.terminate()
    owned_process.wait(timeout=1)
    if _PROCESS is owned_process:
        _PROCESS = None
    if _PROCESS_READY is owned_process:
        _PROCESS_READY = None


def _config_value(config: dict, key: str, default):
    value = config.get(key, default)
    if value in (None, ""):
        return default
    return value


def _origin_allowed(method: str, expected_host: str, headers) -> bool:
    """Called by the host's authenticated adapter before invoking proxy()."""
    if method in {"GET", "HEAD", "OPTIONS", "TRACE"}:
        return True

    origin = headers.get("Origin")
    if origin:
        return _same_host(origin, expected_host)

    referer = headers.get("Referer")
    if referer:
        return _same_host(referer, expected_host)

    fetch_site = headers.get("Sec-Fetch-Site")
    if fetch_site:
        return fetch_site in {"same-origin", "same-site", "none"}

    return False


def _same_host(value: str, expected_host: str) -> bool:
    parsed = urlsplit(value)
    return parsed.scheme in {"http", "https"} and parsed.netloc == expected_host


def _settings(config: dict, data_dir: Path | None = None) -> dict:
    host = str(_config_value(config, "OPENCODE_HOST", "127.0.0.1"))
    port = int(_config_value(config, "OPENCODE_PORT", 4096))
    default_data_dir = Path(
        data_dir or config.get("DATA_DIR") or os.environ.get("DATA_DIR") or ".",
    ).resolve()
    opencode_dir = Path(
        str(_config_value(config, "OPENCODE_STATE_DIR", default_data_dir / "opencode")),
    ).expanduser()
    workdir = Path(
        str(_config_value(config, "OPENCODE_WORKDIR", default_data_dir)),
    ).expanduser()
    binary = str(_config_value(config, "OPENCODE_BINARY", "opencode"))
    timeout = int(_config_value(config, "OPENCODE_TIMEOUT", 120))
    return {
        "host": host,
        "port": port,
        "origin": f"http://{host}:{port}",
        "archivebox_data_dir": default_data_dir,
        "workdir": workdir,
        "opencode_dir": opencode_dir,
        "config_home": opencode_dir / "config",
        "data_home": opencode_dir / "data",
        "state_home": opencode_dir / "state",
        "cache_home": opencode_dir / "cache",
        "home": opencode_dir / "home",
        "binary": binary,
        "config": config,
        "timeout": timeout,
    }


def _resolve_binary(binary: str, config: dict) -> tuple[Any, dict[str, str]]:
    from abxpkg.exceptions import BinaryLoadError

    try:
        from abxpkg import BinProvider
        from abx_plugins.plugins.base.utils import load_required_binary_from_config

        binary_environ = os.environ.copy()
        lib_dir = config.get("ABXPKG_LIB_DIR")
        if lib_dir:
            binary_environ["ABXPKG_LIB_DIR"] = str(lib_dir)
        loaded_dependencies = [
            load_required_binary_from_config(
                required_binary,
                _CONFIG_PATH,
                global_config=config,
                environ=binary_environ,
                install=False,
            )
            for required_binary in (
                str(config.get("NODE_BINARY") or "node"),
                str(config.get("GIT_BINARY") or "git"),
                binary,
            )
        ]
    except BinaryLoadError:
        # Preserve a missing or incompatible dependency as a distinct failure.
        # The Agent can offer installation help without parsing provider logs.
        raise
    except Exception as err:
        raise RuntimeError(
            f"OpenCode dependency is not installed from required_binaries: {err}",
        ) from err

    if any(not loaded.loaded_abspath for loaded in loaded_dependencies):
        raise RuntimeError(
            "OpenCode dependency is not installed from required_binaries.",
        )

    providers = [
        loaded.loaded_binprovider
        for loaded in loaded_dependencies
        if loaded.loaded_binprovider is not None
    ]
    binary_env = BinProvider.build_exec_env(
        providers=providers,
        base_env=binary_environ,
    )
    # OpenCode runs the host CLI as well as browser clients. Python clients use
    # their own venv shebangs; projecting their packages into every child mixes
    # incompatible libraries (e.g. papers-dl cryptography with ArchiveBox).
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
        binary_env.pop(key, None)
        if key in binary_environ:
            binary_env[key] = binary_environ[key]
    return loaded_dependencies[-1], binary_env


def _session_route(settings: dict) -> str:
    admin_url = urlsplit(settings["archivebox_admin_url"])
    server_url = f"{admin_url.scheme}://{admin_url.netloc}{_PROXY_PREFIX}"
    server_key = base64.urlsafe_b64encode(server_url.encode()).decode().rstrip("=")
    return f"{_PROXY_PREFIX}/server/{server_key}/session"


def _ensure_project_files(settings: dict) -> None:
    workdir = settings["workdir"].resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    # With FFF disabled, OpenCode still starts a background `rg --files` index.
    # Prune every child at the root, including unknown future payload directories.
    # Preserve administrator rules; the final rule must take precedence.
    ignore_path = workdir / ".ignore"
    existing_ignore = ignore_path.read_text() if ignore_path.exists() else ""
    if not existing_ignore.endswith(_COLLECTION_IGNORE):
        ignore_path.write_text(existing_ignore.rstrip("\n") + "\n" + _COLLECTION_IGNORE)
    editable_skill_path = settings["opencode_dir"] / "SKILL.md"
    editable_skill_path.parent.mkdir(parents=True, exist_ok=True)
    if not editable_skill_path.exists():
        editable_skill_path.write_text(
            _ARCHIVEBOX_SKILL.format(
                archivebox_data_dir=settings["archivebox_data_dir"],
                archivebox_base_url=settings.get("archivebox_base_url", ""),
                archivebox_admin_url=settings.get("archivebox_admin_url", ""),
                archivebox_api_url=settings.get("archivebox_api_url", ""),
            ),
        )

    opencode_skill_path = (
        settings["config_home"] / "opencode" / "skills" / "archivebox" / "SKILL.md"
    )
    opencode_skill_path.parent.mkdir(parents=True, exist_ok=True)
    if opencode_skill_path.resolve() != editable_skill_path.resolve():
        if opencode_skill_path.exists() or opencode_skill_path.is_symlink():
            opencode_skill_path.unlink()
        opencode_skill_path.symlink_to(editable_skill_path)

    opencode_config_path = settings["config_home"] / "opencode" / "opencode.jsonc"
    if not opencode_config_path.exists():
        opencode_config_path.write_text(_DEFAULT_CONFIG)

    # OpenCode installs @opencode-ai/plugin on its server thread. npm's
    # automatic audit can monopolize that thread and stall every request.
    # Scope this to the managed install so terminal commands keep their own
    # npm policy and existing administrator settings always win.
    try:
        with opencode_config_path.with_name(".npmrc").open("x") as npmrc:
            npmrc.write("audit=false\n")
    except FileExistsError:
        pass

    if settings.get("browser_command"):
        browser_skill = (
            settings["config_home"] / "opencode/skills/archivebox-browser/SKILL.md"
        )
        browser_skill.parent.mkdir(parents=True, exist_ok=True)
        browser_skill.write_text(
            Path(__file__)
            .with_name("browser_skill.md")
            .read_text()
            .replace("{agent_browser_skills}", agent_skills("browser", "browser"))
            .replace("{agent_screenshot_skills}", agent_skills("browser", "screenshot"))
            .replace("{browser_command}", shlex.join(settings["browser_command"]))
            .replace("{python}", shlex.quote(sys.executable)),
        )
    _ensure_server_context(settings)


def _ensure_server_context(settings: dict) -> None:
    if not settings.get("context_command"):
        return
    catalog_provider = settings.get("plugin_catalog")
    catalog = (
        cast("Callable[[], Iterable[str]]", catalog_provider)()
        if callable(catalog_provider)
        else ()
    )
    # Names are catalog data, not prompt text or executable plugin contents.
    names = sorted(
        {name for name in catalog if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name)},
    )
    context = (
        Path(__file__)
        .with_name("server_context.md")
        .read_text()
        .replace("{context_command}", shlex.join(settings["context_command"]))
        .replace(
            "{available_plugins}\n",
            "Available plugins (not necessarily enabled for this crawl): "
            + ", ".join(names)
            + "\nReuse these plugins before building substitutes; inspect configuration before use.\n"
            if names
            else "",
        )
    )
    path = settings["opencode_dir"] / "server_context.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.read_text() != context:
        # Concurrent Agent landings must never expose a truncated prompt.
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
        try:
            with temporary.open("x") as output:
                output.write(context)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def _ensure_default_session(settings: dict) -> str:
    import requests

    workdir = settings["workdir"].resolve()
    params = {"directory": str(workdir)}
    timeout = settings["timeout"]
    sessions = requests.get(
        f"{settings['origin']}/session",
        params={**params, "roots": "true", "limit": 55},
        auth=_server_auth(settings),
        timeout=timeout,
    )
    sessions.raise_for_status()
    session_data = sessions.json()
    if not isinstance(session_data, list):
        raise RuntimeError("OpenCode returned an invalid project session list.")
    for session_data_item in session_data:
        if not isinstance(session_data_item, dict):
            continue
        session_id = str(session_data_item.get("id") or "")
        session_directory = session_data_item.get("directory")
        if (
            session_id
            and session_directory
            and Path(str(session_directory)).resolve() == workdir
        ):
            return session_id

    return _create_session(settings)


def _create_session(settings: dict, title: str = "") -> str:
    import requests

    workdir = settings["workdir"].resolve()
    session = requests.post(
        f"{settings['origin']}/session",
        params={"directory": str(workdir)},
        json={"title": title} if title else {},
        auth=_server_auth(settings),
        timeout=settings["timeout"],
    )
    session.raise_for_status()
    session_data = session.json()
    session_id = str(session_data.get("id") or "")
    session_directory = session_data.get("directory")
    if (
        not session_id
        or not session_directory
        or Path(str(session_directory)).resolve() != workdir
    ):
        raise RuntimeError(
            "OpenCode did not create a session for the requested worktree.",
        )
    return session_id


def _session(settings: dict, session_id: str, title: str = "") -> str:
    import requests

    if session_id and not re.fullmatch(r"ses_[A-Za-z0-9]+", session_id):
        raise ValueError("Invalid session ID.")
    _ensure_server_context(settings)
    ok, error = _ensure_opencode(settings)
    if not ok:
        raise RuntimeError(error)
    if not session_id:
        return _create_session(settings, title)
    # The same OpenCode service can host other projects. Its directory query
    # selects a workspace but does not scope lookup of a session by ID.
    workdir = settings["workdir"].resolve()
    session = requests.get(
        f"{settings['origin']}/session/{session_id}",
        params={"directory": str(workdir)},
        auth=_server_auth(settings),
        timeout=settings["timeout"],
    )
    session.raise_for_status()
    if session.json().get("directory") != str(workdir):
        raise ValueError("Session belongs to another directory.")
    return session_id


def start_session(
    settings: dict,
    *,
    title: str,
    prompt: str,
    session_id: str = "",
) -> str:
    """Submit a prompt to a new or existing Agent chat."""
    import requests

    session_id = _session(settings, session_id, title)
    response = requests.post(
        f"{settings['origin']}/session/{session_id}/prompt_async",
        params={"directory": str(settings["workdir"].resolve())},
        json={"parts": [{"type": "text", "text": prompt}]},
        auth=_server_auth(settings),
        timeout=settings["timeout"],
    )
    response.raise_for_status()
    return session_id


def session_progress(settings: dict, session_id: str) -> dict:
    """Read current messages, including text still being written by the agent."""
    import requests

    if not session_id:
        raise ValueError("Provide a session ID.")
    _session(settings, session_id)
    directory = str(settings["workdir"].resolve())

    def read(path, **params):
        response = requests.get(
            f"{settings['origin']}/session/{path}",
            params={"directory": directory, **params},
            auth=_server_auth(settings),
            timeout=settings["timeout"],
        )
        response.raise_for_status()
        return response.json()

    status = read("status").get(session_id, {"type": "idle"})
    # Read the same live transcript as the admin page. Returning only visible
    # text and tool states keeps reasoning, tool inputs and raw logs out of chat.
    messages = []
    for item in read(f"{session_id}/message", limit=8):
        info = item["info"]
        message = {"id": info["id"], "role": info["role"], "parts": []}
        if info.get("error"):
            message["error"] = info["error"]["name"]
        for part in item["parts"]:
            if (
                part["type"] == "text"
                and not part.get("synthetic")
                and not part.get("ignored")
            ):
                message["parts"].append({"text": part["text"]})
            elif part["type"] == "tool":
                message["parts"].append(
                    {"tool": part["tool"], "status": part["state"]["status"]},
                )
        messages.append(message)
    return {"status": status["type"], "messages": messages}


def _owned_process_running() -> bool:
    process = _PROCESS
    return process is not None and process.poll() is None


def _process_digest(settings: dict) -> bytes:
    # A healthy process only serves its original listener and collection.
    # Compare startup settings so unrelated edits leave Agent terminals running.
    config = settings["config"]
    keys = (*_PROVIDER_KEYS, "OPENCODE_MODEL", "OPENAI_COMPATIBLE_BASE_URL")
    startup = [
        str(settings[key])
        for key in ("host", "port", "binary", "workdir", "opencode_dir")
    ]
    startup.extend(config.get(key) or "" for key in keys)
    return hashlib.sha256(json.dumps(startup).encode()).digest()


def _owned_process_ready(settings: dict | None = None) -> bool:
    process = _PROCESS_READY
    if settings and _PROCESS_SETTINGS != _process_digest(settings):
        return False
    return process is not None and process is _PROCESS and process.poll() is None


def _server_auth(settings: dict) -> tuple[str, str]:
    """Basic-auth credentials shared by every process using this state dir.

    WHY: OpenCode's CORS allows any http://localhost:* origin, which is where
    one-domain ArchiveBox modes replay archived JavaScript. Without a password
    such a page could drive the shell-capable agent API directly; with one, only
    the authenticated ArchiveBox proxy can. The file lives beside OpenCode's own
    private state so separate ArchiveBox processes reuse one running server.
    """
    path = Path(settings["opencode_dir"]) / "server_password"
    key = str(path)
    if key not in _SERVER_PASSWORDS:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            # Publish a complete 0600 file atomically; concurrent first callers
            # in other processes keep whichever password was linked first.
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as file:
                file.write(secrets.token_urlsafe(32))
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass
            finally:
                tmp.unlink()
        password = path.read_text().strip()
        if not password:
            raise RuntimeError(f"Empty OpenCode server password file: {path}")
        _SERVER_PASSWORDS[key] = password
    return _SERVER_USERNAME, _SERVER_PASSWORDS[key]


def _auth_header(settings: dict) -> str:
    username, password = _server_auth(settings)
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


def _server_state(
    settings: dict,
    timeout: float = 2,
    *,
    auth: tuple[str, str] | None = None,
    probe: str = "global/health",
) -> _ServerState:
    """Distinguish a refused connection from an occupied endpoint we cannot verify."""
    import requests

    started = time.monotonic()

    def observed(
        state: _ServerState,
        stage: str,
        detail: int | str | None = None,
    ) -> _ServerState:
        if os.environ.get("ARCHIVEBOX_OPENCODE_READINESS_TRACE") == "1":
            _LOGGER.warning(
                "OpenCode readiness state=%s stage=%s detail=%s elapsed_ms=%d owned=%s",
                state,
                stage,
                detail,
                round((time.monotonic() - started) * 1000),
                _owned_process_running(),
            )
        return state

    try:
        response = requests.get(
            f"{settings['origin']}/{probe}",
            auth=_server_auth(settings) if auth is None else auth,
            timeout=timeout,
        )
    except requests.ConnectionError as error:
        # A slow or unrelated listener is not a free port. requests/urllib3
        # wrap the socket refusal; only that failure permits a new server.
        cause = error.__cause__ or error.__context__
        while cause is not None:
            if isinstance(cause, ConnectionRefusedError):
                return "down"
            cause = cause.__cause__ or cause.__context__
        return observed("unavailable", "authenticated", type(error).__name__)
    except requests.RequestException as error:
        return observed("unavailable", "authenticated", type(error).__name__)
    if response.status_code != 200:
        return observed("unavailable", "authenticated", response.status_code)
    try:
        anonymous = requests.get(f"{settings['origin']}/session", timeout=timeout)
    except requests.RequestException as error:
        return observed("unavailable", "anonymous", type(error).__name__)
    if anonymous.status_code == 401:
        return "ready"
    return observed("unsecured", "anonymous", anonymous.status_code)


def _health(settings: dict, timeout: float = 2) -> bool:
    # The listener answers global/health before the collection is initialized.
    # Probe the owned server's working directory so the first /event subscriber
    # doesn't pay the project's cold start inside its streaming deadline.
    return _server_state(settings, timeout, probe="path") == "ready"


def _unsecured_error(settings: dict) -> str:
    return (
        f"An OpenCode server without a password is already listening on "
        f"{settings['host']}:{settings['port']}. Stop it so ArchiveBox can start "
        "its password-protected Agent server."
    )


def configure_task_model(content, config, model):
    """Apply the selected model to this OpenCode process only."""
    provider, separator, model_id = model.partition("/")
    if not separator or not provider or not model_id:
        raise ValueError("Model must use provider/model format.")
    content["model"] = model
    url = config.get("OPENAI_COMPATIBLE_BASE_URL")
    if provider == "openai-compatible" and url:
        # OpenCode otherwise uses the collection's small model for titles,
        # which can send part of a self-hosted task to a cloud provider.
        content["small_model"] = model
        # Register only the selected model for this request. Overriding OpenAI's
        # own endpoint could send a saved cloud credential to a local server.
        options = {"baseURL": url.rstrip("/")}
        if config.get("OPENAI_COMPATIBLE_API_KEY"):
            options["apiKey"] = "{env:OPENAI_COMPATIBLE_API_KEY}"
        content.setdefault("provider", {})[provider] = {
            "npm": "@ai-sdk/openai-compatible",
            "options": options,
            "models": {model_id: {"name": model_id}},
        }


def process_environment(settings: dict, binary_env: dict[str, str]) -> dict[str, str]:
    """Shared environment for the Agent server and background OpenCode CLI tasks."""
    workdir = settings["workdir"].resolve()
    env = {
        **os.environ,
        **binary_env,
        "ARCHIVEBOX_BASE_URL": str(settings.get("archivebox_base_url", "")),
        "ARCHIVEBOX_ADMIN_URL": str(settings.get("archivebox_admin_url", "")),
        "ARCHIVEBOX_API_URL": str(settings.get("archivebox_api_url", "")),
        "BROWSER": "false",
        "GIT_CEILING_DIRECTORIES": str(workdir),
        # OpenCode searches for .git itself, then invokes git from that
        # ancestor. A ceiling alone cannot stop discovery there or in snapshots.
        "GIT_DIR": os.devnull,
        "HOME": str(settings["home"]),
        "OPENCODE_DISABLE_FFF": "true",
        "OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER": "true",
        "OPENCODE_DISABLE_PROJECT_CONFIG": "true",
        # Override even an existing user config that enables checkpoints.
        "OPENCODE_CONFIG_CONTENT": json.dumps(
            {
                **json.loads(_DEFAULT_CONFIG),
                # Attach conversation identity to each shell call, never to
                # the shared daemon process or a global "last active" file.
                **(
                    {
                        "plugin": [
                            Path(__file__)
                            .with_name("browser_session.mjs")
                            .resolve()
                            .as_uri(),
                        ],
                    }
                    if settings.get("browser_command")
                    else {}
                ),
                "instructions": [
                    str(settings["opencode_dir"] / "SKILL.md"),
                    *(
                        [str(settings["opencode_dir"] / "server_context.md")]
                        if settings.get("context_command")
                        else []
                    ),
                    *(
                        [
                            str(
                                settings["config_home"]
                                / "opencode/skills/archivebox-browser/SKILL.md",
                            ),
                        ]
                        if settings.get("browser_command")
                        else []
                    ),
                ],
            },
        ),
        "XDG_CONFIG_HOME": str(settings["config_home"]),
        "XDG_DATA_HOME": str(settings["data_home"]),
        "XDG_STATE_HOME": str(settings["state_home"]),
        "XDG_CACHE_HOME": str(settings["cache_home"]),
    }
    # Bedrock auto-detects the runner's AWS credentials even for session titles.
    if env.get("GITHUB_ACTIONS") == "true":
        env.pop("AWS_ACCESS_KEY_ID", None)
        env.pop("AWS_SECRET_ACCESS_KEY", None)
    # The Docker image sets this placeholder for Chrome. OpenCode treats
    # any nonempty value as a connected Google provider and hides setup.
    if env.get("GOOGLE_API_KEY") == "no":
        del env["GOOGLE_API_KEY"]
    return env


def _await_owned_startup(settings: dict) -> bool:
    # Only a process we launched may have an in-progress startup to join.
    if not _owned_process_running():
        return False
    with _PROCESS_LOCK:
        # Stop only our own stale server before probing the port. A successful
        # health check alone cannot tell whether a saved key has changed.
        if _owned_process_ready() and not _owned_process_ready(settings):
            _stop_owned_process()
        return _owned_process_ready(settings)


async def _inflight_server_state(settings: dict, auth: tuple[str, str]) -> _ServerState:
    loop = asyncio.get_running_loop()
    pending = _INFLIGHT_READINESS.setdefault(loop, {})
    key = (settings["origin"], os.fspath(settings["opencode_dir"]), auth)
    task = pending.get(key)
    # A finished check says nothing about the listener on the next request.
    if task is None or task.done():
        task = loop.create_task(asyncio.to_thread(_server_state, settings, auth=auth))
        pending[key] = task

        def discard(done: asyncio.Task[_ServerState]) -> None:
            if pending.get(key) is done:
                pending.pop(key)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(discard)
    # A disappearing browser must not leave other requests without validation.
    return await asyncio.shield(task)


def _ensure_opencode(settings: dict) -> tuple[bool, str]:
    if _owned_process_ready(settings) or _await_owned_startup(settings):
        return True, ""
    process = _PROCESS
    return _finish_opencode_check(settings, process, _server_state(settings))


async def _ensure_opencode_async(settings: dict) -> tuple[bool, str]:
    if _owned_process_ready(settings):
        return True, ""
    if _owned_process_running() and await asyncio.to_thread(
        _await_owned_startup,
        settings,
    ):
        return True, ""
    process = _PROCESS
    auth = await asyncio.to_thread(_server_auth, settings)
    state = await _inflight_server_state(settings, auth)
    if state == "ready":
        return _finish_opencode_check(settings, process, state)
    return await asyncio.to_thread(_finish_opencode_check, settings, process, state)


def _finish_opencode_check(
    settings: dict,
    process: subprocess.Popen | None,
    state: _ServerState,
) -> tuple[bool, str]:
    global _PROCESS, _PROCESS_READY, _PROCESS_SETTINGS
    if state == "ready":
        if process is not None and process is _PROCESS and process.poll() is None:
            _PROCESS_READY = process
        return True, ""
    if state == "unsecured":
        return False, _unsecured_error(settings)
    if state == "unavailable":
        # A local starter may have claimed the port during this probe. Join
        # only that owned startup; an external listener still fails closed.
        if _PROCESS is not process and _await_owned_startup(settings):
            return True, ""
        return (
            False,
            "The OpenCode listener did not pass the authenticated readiness check.",
        )

    workdir = settings["workdir"].resolve()
    with _PROCESS_LOCK:
        if _owned_process_ready(settings):
            return True, ""
        if _owned_process_running():
            _stop_owned_process(_PROCESS)

        try:
            binary, binary_env = _resolve_binary(
                settings["binary"],
                settings["config"],
            )
        except RuntimeError as err:
            return False, str(err)

        env = process_environment(settings, binary_env)
        # Use Machine settings for the shared Agent. A Persona's credentials
        # belong to its individual jobs and must never enter the auth store.
        config = settings["config"]
        for key in _PROVIDER_KEYS:
            if config.get(key):
                env[key] = config[key]
        if model := config.get("OPENCODE_MODEL"):
            content = json.loads(env["OPENCODE_CONFIG_CONTENT"])
            configure_task_model(content, config, model)
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps(content)
        # Server-only: `opencode run` CLI tasks share process_environment but
        # start their own in-process server and must not inherit this login.
        env["OPENCODE_SERVER_USERNAME"], env["OPENCODE_SERVER_PASSWORD"] = _server_auth(
            settings,
        )

        settings["workdir"].mkdir(parents=True, exist_ok=True)
        settings["config_home"].mkdir(parents=True, exist_ok=True)
        settings["data_home"].mkdir(parents=True, exist_ok=True)
        settings["state_home"].mkdir(parents=True, exist_ok=True)
        settings["cache_home"].mkdir(parents=True, exist_ok=True)
        settings["home"].mkdir(parents=True, exist_ok=True)
        _ensure_project_files(settings)

        state = _server_state(settings)
        if state == "ready":
            return True, ""
        if state == "unsecured":
            return False, _unsecured_error(settings)
        if state == "unavailable":
            return (
                False,
                "The OpenCode listener did not pass the authenticated readiness check.",
            )

        binary_abspath = binary.loaded_abspath
        if binary.loaded_binprovider is not None:
            binary_abspath = binary.loaded_binprovider._exec_bin_abspath(
                Path(binary.loaded_abspath),
            )
        cmd = [
            str(binary_abspath),
            "serve",
            "--hostname",
            settings["host"],
            "--port",
            str(settings["port"]),
        ]
        try:
            _PROCESS = subprocess.Popen(
                cmd,
                cwd=workdir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                start_new_session=True,
            )
            _PROCESS_SETTINGS = _process_digest(settings)
            _PROCESS_READY = None
            started_process = _PROCESS
        except FileNotFoundError:
            return False, f"OpenCode binary not found: {settings['binary']}"

        deadline = time.monotonic() + settings["timeout"]
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if _health(settings, timeout=min(2, remaining)):
                if time.monotonic() <= deadline:
                    _PROCESS_READY = started_process
                    return True, ""
                break
            if started_process and started_process.poll() is not None:
                if _PROCESS is started_process:
                    _PROCESS = None
                if _PROCESS_READY is started_process:
                    _PROCESS_READY = None
                return False, "OpenCode exited before the web server became ready."
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.25, remaining))

        _stop_owned_process(started_process)
        return False, "Timed out waiting for OpenCode to start."


def _proxy_url(settings: dict, path: str | None) -> str:
    return settings["origin"] + "/" + (path or "").lstrip("/")


def _rewrite_text(body: bytes, origin: str) -> bytes:
    text = body.decode("utf-8", errors="replace")
    text = text.replace(origin, _PROXY_PREFIX)
    # Configure the native router, not browser history or pathname. Minifier
    # identifiers change between builds; the public router prop does not.
    text = re.sub(
        r"(get component\(\)\{return [$\w]+\.router\?\?[$\w]+\},)",
        rf'\1base:"{_PROXY_PREFIX}",',
        text,
    )
    # New-layout titlebar tabs render plain anchors instead of router links.
    # Prefix only their rendered href; navigation still receives native routes.
    text = re.sub(
        r"(get href\(\)\{return )([$\w]+\([$\w]+\.tab\))(\})",
        rf'\1"{_PROXY_PREFIX}"+\2\3',
        text,
    )
    # The native router keeps the mount in useLocation().pathname. OpenCode's
    # draft promotion, tab closing, SDK scope checks, and layout
    # route classifier (pathname, search) expect app-relative paths. Normalize
    # only those reads, never browser/router state. Otherwise Home stays selected
    # on every mounted session and its button cannot navigate back to Home.
    text = re.sub(
        r'([$\w]+)\.pathname(?===="/new-session"|!=="/"|\.startsWith\("/api/"\)|,\1\.search\))',
        lambda match: (
            f'({match[0]}.replace(/^{_PROXY_PREFIX.replace("/", r"\/")}(?=\\/|$)/,"")||"/")'
        ),
        text,
    )
    # Only the web entrypoint's default server needs the mount prefix. Changing
    # location.origin globally breaks the router's same-origin link interception.
    text = text.replace(
        '?"http://localhost:4096":location.origin',
        f'?"http://localhost:4096":location.origin+"{_PROXY_PREFIX}"',
    )
    # The newer SDK and protocol probe use URL(path, server). A leading slash
    # discards the server's mount path, making the probe misidentify a v1 server
    # as v2. Resolve relative endpoints against a directory base instead.
    text = re.sub(
        r"new URL\(([$\w]+\.path),([$\w]+\.baseUrl)\)",
        r'new URL(\1.replace(/^\//,""),\2.replace(/\/?$/,"/"))',
        text,
    )
    text = re.sub(
        r"new URL\(([$\w]+),([$\w]+\.url)\)",
        r'new URL(\1.replace(/^\//,""),\2.replace(/\/?$/,"/"))',
        text,
    )
    # Prefer device login in the embedded ChatGPT picker: browser login returns
    # to localhost:1455 on the user's machine, not this server. Sort only after
    # OpenCode assigns method IDs, retaining every option and its original ID.
    # This is cosmetic and best-effort: unknown UI builds simply do not match.
    text = re.sub(
        r"(id:([$\w]+)\.integrationID,name:\2\.integrationID,methods:)([$\w]+)(,connections:\[\])",
        r'\1\2.integrationID==="openai"?\3.slice().sort((a,b)=>'
        r'Number(b.label==="ChatGPT Pro/Plus (headless)")-'
        r'Number(a.label==="ChatGPT Pro/Plus (headless)")):\3\4',
        text,
    )
    text = text.replace('"/assets/', f'"{_PROXY_PREFIX}/assets/')
    text = text.replace("'/assets/", f"'{_PROXY_PREFIX}/assets/")
    text = re.sub(
        r'("modulepreload",[$\w]+=function\(([$\w]+)\)\{return")/("\+\2\})',
        rf"\1{_PROXY_PREFIX}/\3",
        text,
    )
    # One pass for root-relative HTML, JS, and CSS references. Already-mounted
    # URLs must stay untouched because earlier rewrites can produce them.
    text = re.sub(
        r"""(?P<prefix>\b(?:(?:href|src|action)=["']|(?:fetch|EventSource)\(["']|url\(["']?))/"""
        rf"(?!{_PROXY_PREFIX.lstrip('/')}(?:/|$))",
        rf"\g<prefix>{_PROXY_PREFIX}/",
        text,
    )
    return text.encode("utf-8")


def _response_headers(upstream: httpx.Response, settings: dict) -> dict[str, str]:
    headers = {}
    for key, value in upstream.headers.items():
        lower = key.lower()
        if lower in _HOP_BY_HOP_HEADERS or lower in {
            "content-length",
            "content-encoding",
            "x-frame-options",
            # Never surface a Basic-auth prompt for the server-only password.
            "www-authenticate",
            "etag",
            "cache-control",
        }:
            continue
        if lower == "location":
            if value.startswith(settings["origin"]):
                value = value.replace(settings["origin"], _PROXY_PREFIX, 1)
            elif value.startswith("/"):
                value = f"{_PROXY_PREFIX}{value}"
        headers[key.title()] = value
    return headers


atexit.register(_stop_owned_process)


def agent_context(
    settings: dict,
    session_id: str = "",
    *,
    workdir: Path | None = None,
) -> dict:
    if session_id and not re.fullmatch(r"ses_[A-Za-z0-9]+", session_id):
        raise ValueError("Invalid agent session ID")
    _ensure_server_context(settings)
    return {
        "title": "Agent",
        # The authenticated iframe request resolves the default session. Do not
        # hold the wrapper response open while OpenCode starts on a cold visit.
        "proxy_url": _session_route(settings)
        + (f"/{session_id}" if session_id else ""),
        "proxy_prefix": _PROXY_PREFIX,
        "workdir": str((workdir or settings["workdir"]).resolve()),
        "recent_session_id": session_id,
    }


async def _event_chunks(settings, path, method, params, headers):
    import httpx

    # Stream failures happen after the host returns response headers.
    try:
        if not _owned_process_ready(settings):
            ok, error = await asyncio.to_thread(_ensure_opencode, settings)
            if not ok:
                raise RuntimeError(error)
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(settings["timeout"], read=None),
            follow_redirects=False,
        ) as client:
            async with client.stream(
                method,
                _proxy_url(settings, path),
                params=params,
                headers={**headers, "Authorization": _auth_header(settings)},
            ) as upstream:
                upstream.raise_for_status()
                async for chunk in upstream.aiter_raw():
                    yield chunk
    except Exception:
        _LOGGER.exception("OpenCode event stream failed")
        yield b'event: error\ndata: {"error":"OpenCode unavailable"}\n\n'


async def websocket_proxy(settings, path, query, protocols, receive, send):
    """Forward an authenticated WebSocket; the host consumes the connect event."""
    from websockets.asyncio.client import connect

    tasks = []
    try:
        ok, error = await asyncio.to_thread(_ensure_opencode, settings)
        if not ok:
            raise RuntimeError(error)
        url = _proxy_url(settings, path).replace("http", "ws", 1)
        if query:
            url += "?" + query.decode("ascii")
        async with connect(
            url,
            subprotocols=protocols or None,
            additional_headers={"Authorization": _auth_header(settings)},
            proxy=None,
            open_timeout=settings["timeout"],
        ) as upstream:
            await send(
                {"type": "websocket.accept", "subprotocol": upstream.subprotocol},
            )

            async def from_browser():
                while True:
                    event = await receive()
                    if event["type"] == "websocket.disconnect":
                        return
                    if event["type"] == "websocket.receive":
                        payload = event.get("bytes")
                        await upstream.send(
                            payload if payload is not None else event["text"],
                        )

            async def from_upstream():
                async for payload in upstream:
                    kind = "bytes" if isinstance(payload, bytes) else "text"
                    await send({"type": "websocket.send", kind: payload})
                await send({"type": "websocket.close", "code": 1000})

            tasks = [
                asyncio.create_task(from_browser()),
                asyncio.create_task(from_upstream()),
            ]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
    except Exception:
        _LOGGER.exception("OpenCode WebSocket failed")
        await send({"type": "websocket.close", "code": 1011})
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


_PROXY_CHUNK = 64 * 1024
_MAX_REWRITE_BYTES = 16 * 1024 * 1024
_MAX_ASSET_CACHE_BYTES = 32 * 1024 * 1024
_ASSETS_LOCK = threading.Lock()


class ProxyBody:
    """Raw upstream stream explicitly owned by the downstream response."""

    def __init__(self, chunks, upstream, client):
        self.chunks = chunks
        self.upstream = upstream
        self.client = client
        self.closed = False

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                self.upstream.close()
            finally:
                self.client.close()

    def __iter__(self):
        try:
            yield from self.chunks
        finally:
            self.close()


def _bounded_proxy_body(chunks, max_bytes):
    content = bytearray()
    for chunk in chunks:
        if len(content) + len(chunk) > max_bytes:
            raise RuntimeError("OpenCode response exceeded the buffering limit")
        content.extend(chunk)
    return bytes(content)


def _remember_asset(key, cached):
    if len(cached[0]) > _MAX_ASSET_CACHE_BYTES:
        return
    # Count and byte bounds are shared by all concurrent requests.
    with _ASSETS_LOCK:
        while _ASSETS and (
            len(_ASSETS) >= 8
            or sum(len(asset[0]) for asset in _ASSETS.values()) + len(cached[0])
            > _MAX_ASSET_CACHE_BYTES
        ):
            _ASSETS.pop(next(iter(_ASSETS)), None)
        _ASSETS[key] = cached


def _proxy_route(
    settings,
    method,
    path,
) -> tuple[Literal["event", "session", "upstream"], str]:
    if method == "GET" and (path == "event" or path.endswith("/event")):
        return "event", ""
    entry = _session_route(settings).removeprefix(_PROXY_PREFIX + "/")
    return ("session" if method == "GET" and path == entry else "upstream"), entry


def _proxy_needs_readiness(settings, route, path):
    return route != "event" and (
        route == "session"
        or path == "global/health"
        or not _owned_process_ready(settings)
    )


def _prepare_proxy(settings, method, path, params, headers, *, route, session_entry):
    forwarded = {
        key: value
        for key, value in headers.items()
        if key.lower()
        in {"accept", "accept-language", "content-type", "range", "user-agent"}
        or key.lower().startswith("x-opencode-")
    }
    if route == "event":
        return (
            200,
            {
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
            _event_chunks(settings, path, method, params, forwarded),
        ), forwarded

    # This entry route belongs to the wrapper iframe. Resolve its collection
    # session here so the welcome panel and admin navigation load immediately.
    if route == "session":
        with _SESSION_LOCK:
            session_id = _ensure_default_session(settings)
        return (
            302,
            {
                "Location": f"{_PROXY_PREFIX}/{session_entry}/{session_id}",
                "Cache-Control": "no-store",
            },
            b"",
        ), forwarded

    return None, {
        **forwarded,
        "Authorization": _auth_header(settings),
        "Accept-Encoding": "identity",
    }


def _proxy_request(settings, method, path, params, forwarded, body):
    import httpx

    # OpenCode owns an OAuth user interaction and its expiry. Keep the old
    # unbounded *read* wait there, but don't change the connection deadline.
    human_login = method == "POST" and re.fullmatch(
        r"provider/[^/]+/oauth/callback",
        path,
    )
    timeout = httpx.Timeout(settings["timeout"])
    if human_login:
        timeout.read = None
    return httpx.Request(
        method,
        _proxy_url(settings, path),
        params=params,
        content=body if method not in {"GET", "HEAD"} else None,
        headers=forwarded,
        extensions={"timeout": timeout.as_dict()},
    )


def _body_plan(upstream, settings, method, path):
    response_headers = _response_headers(upstream, settings)
    response_headers["Cache-Control"] = "no-store"
    content_type = upstream.headers.get("Content-Type", "")
    encoding = upstream.headers.get("Content-Encoding", "identity").lower()
    length = upstream.headers.get("Content-Length", "")
    small = length.isdigit() and int(length) <= _PROXY_CHUNK
    mime = content_type.split(";", 1)[0].lower()
    # OpenCode resolves environment credentials into these JSON responses.
    # The picker needs provider IDs and models, never the server-side keys.
    providers = mime == "application/json" and path.strip("/") in {
        "provider",
        "config",
        "config/providers",
        "global/config",
    }
    if providers and upstream.status_code == 206:
        raise RuntimeError("OpenCode returned a partial provider configuration")
    rewrite = providers or (upstream.status_code != 206 and mime in _TEXT_CONTENT_TYPES)
    cacheable = (
        method == "GET"
        and path.startswith("assets/")
        and upstream.status_code == 200
        and encoding == "identity"
        and (rewrite or small)
    )
    max_bytes = (
        _MAX_REWRITE_BYTES
        if rewrite
        else _PROXY_CHUNK
        if small and encoding == "identity"
        else None
    )
    if not rewrite:
        if length:
            response_headers["Content-Length"] = length
        if encoding != "identity":
            response_headers["Content-Encoding"] = upstream.headers["Content-Encoding"]
    elif method != "HEAD" and encoding != "identity":
        raise RuntimeError("OpenCode sent encoded text that requires rewriting")
    return response_headers, content_type, rewrite, cacheable, max_bytes


def _buffered_proxy_result(
    settings,
    headers,
    status,
    response_headers,
    content_type,
    rewrite,
    cacheable,
    content,
):
    key = (
        (settings["origin"], content_type, hashlib.sha256(content).digest())
        if cacheable
        else None
    )
    with _ASSETS_LOCK:
        cached = _ASSETS.get(key) if key is not None else None
    if cached is not None:
        content = cached[0]
    else:
        if rewrite and content_type.split(";", 1)[0].lower() == "application/json":
            data = json.loads(content)
            if isinstance(data, dict):
                for provider in (
                    *data.get("all", []),
                    *data.get("providers", []),
                    *data.get("provider", {}).values(),
                ):
                    provider.pop("key", None)
                    provider.get("options", {}).pop("apiKey", None)
                content = json.dumps(data, separators=(",", ":")).encode()
        elif rewrite:
            content = _rewrite_text(content, settings["origin"])
        if key is not None:
            cached = content, f'"{hashlib.sha256(content).hexdigest()}"'
            _remember_asset(key, cached)
    if cached is not None:
        response_headers["Cache-Control"] = "private, max-age=3600"
        response_headers["ETag"] = cached[1]
        validators = {
            tag.strip().removeprefix("W/")
            for tag in headers.get("If-None-Match", "").split(",")
        }
        if cached[1] in validators or "*" in validators:
            response_headers.pop("Content-Length", None)
            return 304, response_headers, b""
    return status, response_headers, content


def proxy(
    settings: dict,
    method: str,
    path: str,
    params,
    headers,
    body: bytes,
    *,
    allow_stream=True,
):
    """WSGI transport, or bounded fallback for older Core ASGI hosts."""
    import httpx

    route, entry = _proxy_route(settings, method, path)
    if _proxy_needs_readiness(settings, route, path):
        ok, error = _ensure_opencode(settings)
        if not ok:
            raise RuntimeError(error)
    immediate, forwarded = _prepare_proxy(
        settings,
        method,
        path,
        params,
        headers,
        route=route,
        session_entry=entry,
    )
    if immediate is not None:
        return immediate
    # Use the public transport to retain streaming without HTTPX Client's
    # request-URL INFO log. This is a configured OpenCode origin, no redirects.
    client = httpx.HTTPTransport()
    upstream = None
    transferred = False
    try:
        upstream = client.handle_request(
            _proxy_request(settings, method, path, params, forwarded, body),
        )
        response_headers, content_type, rewrite, cacheable, max_bytes = _body_plan(
            upstream,
            settings,
            method,
            path,
        )
        if method == "HEAD":
            return upstream.status_code, response_headers, b""
        chunks = upstream.iter_raw(chunk_size=_PROXY_CHUNK)
        if max_bytes is None and allow_stream:
            transferred = True
            return (
                upstream.status_code,
                response_headers,
                ProxyBody(chunks, upstream, client),
            )
        content = _bounded_proxy_body(chunks, max_bytes or _MAX_REWRITE_BYTES)
        return _buffered_proxy_result(
            settings,
            headers,
            upstream.status_code,
            response_headers,
            content_type,
            rewrite,
            cacheable,
            content,
        )
    finally:
        if not transferred:
            try:
                if upstream is not None:
                    upstream.close()
            finally:
                client.close()


async def proxy_async(settings, method, path, params, headers, body, *, own):
    """Native ASGI transport; Core owns the connection through the last send."""
    import httpx

    route, entry = _proxy_route(settings, method, path)
    if _proxy_needs_readiness(settings, route, path):
        ok, error = await _ensure_opencode_async(settings)
        if not ok:
            raise RuntimeError(error)
    immediate, forwarded = await asyncio.to_thread(
        _prepare_proxy,
        settings,
        method,
        path,
        params,
        headers,
        route=route,
        session_entry=entry,
    )
    if immediate is not None:
        return immediate
    client = httpx.AsyncHTTPTransport()

    upstream = None
    closed = False

    async def close():
        nonlocal closed
        if not closed:
            closed = True
            try:
                if upstream is not None:
                    await upstream.aclose()
            finally:
                await client.aclose()

    # Register before starting any I/O, so a pre-header disconnect has the
    # same cleanup path as a never-iterated or partially sent response.
    own(close)
    upstream = await client.handle_async_request(
        _proxy_request(settings, method, path, params, forwarded, body),
    )
    response_headers, content_type, rewrite, cacheable, max_bytes = _body_plan(
        upstream,
        settings,
        method,
        path,
    )
    if method == "HEAD":
        return upstream.status_code, response_headers, b""
    if max_bytes is None:
        return (
            upstream.status_code,
            response_headers,
            upstream.aiter_raw(chunk_size=_PROXY_CHUNK),
        )
    content = bytearray()
    async for chunk in upstream.aiter_raw(chunk_size=_PROXY_CHUNK):
        if len(content) + len(chunk) > max_bytes:
            raise RuntimeError("OpenCode response exceeded the buffering limit")
        content.extend(chunk)
    return await asyncio.to_thread(
        _buffered_proxy_result,
        settings,
        headers,
        upstream.status_code,
        response_headers,
        content_type,
        rewrite,
        cacheable,
        bytes(content),
    )
