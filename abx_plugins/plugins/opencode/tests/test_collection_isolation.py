import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
import json
import os
import socket
import subprocess
from threading import current_thread
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests
from requests.structures import CaseInsensitiveDict
import pytest

from abx_plugins.plugins.base.testing import (
    get_hydrated_required_binaries,
    install_required_binary_from_config,
)


@pytest.fixture(scope="module")
def opencode_env(tmp_path_factory):
    plugin_dir = Path(__file__).parents[1]
    env = {
        **os.environ,
        "ABXPKG_LIB_DIR": str(tmp_path_factory.mktemp("opencode-lib")),
    }
    for required in get_hydrated_required_binaries(plugin_dir, env=env):
        name = required["name"]
        binary = install_required_binary_from_config(plugin_dir, name, env=env)
        assert binary.abspath and binary.version, f"Failed to install {name}"
    return env


@pytest.fixture(scope="module")
def rg_binary(opencode_env):
    # The Ubuntu test runner does not always have rg on PATH.
    plugin_dir = Path(__file__).parents[2] / "search_backend_ripgrep"
    binary = install_required_binary_from_config(plugin_dir, "rg", env=opencode_env)
    assert binary.abspath and binary.version, "Failed to install rg"
    return str(binary.abspath)


def test_agent_child_python_uses_host_packages(tmp_path, opencode_env):
    """Browser dependencies must not replace the host CLI's Python libraries."""
    from abx_plugins.plugins.opencode import runtime

    settings = runtime._settings(
        {"ABXPKG_LIB_DIR": opencode_env["ABXPKG_LIB_DIR"]},
        tmp_path,
    )
    _, binary_env = runtime._resolve_binary("opencode", settings["config"])
    probe = [
        "uv",
        "run",
        "--no-project",
        "python",
        "-c",
        "import sys, pydantic; print(sys.prefix); print(pydantic.__file__)",
    ]
    host = subprocess.run(probe, capture_output=True, text=True, check=True)
    child = subprocess.run(
        probe,
        env=runtime.process_environment(settings, binary_env),
        capture_output=True,
        text=True,
        check=True,
    )
    assert child.stdout == host.stdout


def test_cold_agent_wrapper_defers_startup_until_its_frame_request(
    tmp_path,
    opencode_env,
):
    """The wrapper loads before the real server, while its frame gets a session."""
    from abx_plugins.plugins.opencode import runtime

    collection = tmp_path / "collection"
    collection.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = runtime._settings(
        {
            "DATA_DIR": str(collection),
            "OPENCODE_PORT": port,
            "ABXPKG_LIB_DIR": opencode_env["ABXPKG_LIB_DIR"],
        },
    )
    settings["archivebox_admin_url"] = "http://archivebox.localhost:5797/admin"
    server_key = (
        base64.urlsafe_b64encode(
            b"http://archivebox.localhost:5797/admin/agent/opencode",
        )
        .decode()
        .rstrip("=")
    )
    frame_url = f"{runtime._PROXY_PREFIX}/server/{server_key}/session"
    try:
        started = time.monotonic()
        context = runtime.agent_context(settings)
        assert time.monotonic() - started < 1
        assert context["proxy_url"] == frame_url
        assert not runtime._owned_process_running()

        path = frame_url.removeprefix(runtime._PROXY_PREFIX + "/")
        status, headers, body = runtime.proxy(settings, "GET", path, (), {}, b"")
        assert status == 302
        assert headers["Location"].startswith(frame_url + "/ses_")
        assert body == b""
        session_id = headers["Location"].rsplit("/", 1)[-1]
        sessions = requests.get(
            settings["origin"] + "/session",
            params={"directory": str(collection), "roots": "true", "limit": 55},
            auth=runtime._server_auth(settings),
            timeout=settings["timeout"],
        )
        sessions.raise_for_status()
        assert any(
            item["id"] == session_id and item["directory"] == str(collection)
            for item in sessions.json()
        )
        again_status, again_headers, _ = runtime.proxy(
            settings,
            "GET",
            path,
            (),
            {},
            b"",
        )
        assert again_status == 302
        assert again_headers["Location"] == headers["Location"]
        status, _, html = runtime.proxy(
            settings,
            "GET",
            headers["Location"].removeprefix(runtime._PROXY_PREFIX + "/"),
            (),
            {},
            b"",
        )
        assert status == 200
        assert isinstance(html, bytes)
        assert b"<html" in html.lower()
        prompt = "- Help me create a custom importer.\n- First ask which site and items to collect; do not edit files yet."
        custom_session = runtime.start_session(
            settings,
            title="Create a custom importer",
            prompt=prompt,
        )
        assert custom_session != session_id
        custom_context = runtime.agent_context(settings, session_id=custom_session)
        assert custom_context["proxy_url"] == frame_url + "/" + custom_session
        assert custom_context["recent_session_id"] == custom_session
        deadline = time.monotonic() + 10
        while True:
            messages = requests.get(
                settings["origin"] + f"/session/{custom_session}/message",
                params={"directory": str(collection)},
                auth=runtime._server_auth(settings),
                timeout=10,
            )
            messages.raise_for_status()
            if any(
                part.get("text") == prompt
                for message in messages.json()
                for part in message["parts"]
            ):
                break
            assert time.monotonic() < deadline, messages.text
            time.sleep(0.1)
        progress = runtime.session_progress(settings, custom_session)
        assert {"text": prompt} in progress["messages"][0]["parts"]
        assert progress["messages"][0]["role"] == "user"
        with pytest.raises(ValueError):
            runtime.session_progress(settings, "")
    finally:
        runtime._stop_owned_process()


@pytest.mark.parametrize("collection_is_repo", [False, True])
def test_collection_is_not_a_git_project_or_file_index(
    tmp_path,
    collection_is_repo,
    opencode_env,
    rg_binary,
):
    """Exercise the real pinned OpenCode server, including its background indexer."""
    from abx_plugins.plugins.opencode import runtime

    collection = tmp_path / "collection"
    collection.mkdir()
    repo = collection if collection_is_repo else tmp_path
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "Collection isolation regression",
        ],
        check=True,
        capture_output=True,
    )
    payload = collection / "archive" / "snapshot" / "unique-snapshot-payload.txt"
    payload.parent.mkdir(parents=True)
    payload.write_text("archived content remains readable")
    subprocess.run(
        ["git", "init", str(payload.parent)],
        check=True,
        capture_output=True,
    )
    ignore = collection / ".ignore"
    ignore.write_text("# Administrator rules\n*.tmp\n")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = runtime._settings(
        {
            "DATA_DIR": str(collection),
            "OPENCODE_PORT": port,
            "ABXPKG_LIB_DIR": opencode_env["ABXPKG_LIB_DIR"],
        },
    )
    config = settings["config_home"] / "opencode" / "opencode.jsonc"
    config.parent.mkdir(parents=True)
    config.write_text('{"snapshot":true,"username":"collection-test"}\n')
    state_payload = settings["opencode_dir"] / "unique-state-payload.txt"
    state_payload.write_text("session state")
    try:
        ok, error = runtime._ensure_opencode(settings)
        assert ok, error

        def get(endpoint, directory=collection, **params):
            response = requests.get(
                settings["origin"] + endpoint,
                params={"directory": str(directory), **params},
                auth=runtime._server_auth(settings),
                timeout=30,
            )
            response.raise_for_status()
            return response.json()

        for directory in (collection, payload.parent, settings["opencode_dir"]):
            project = get("/project/current", directory)
            assert project["id"] == "global", project
            assert not project.get("vcs"), project
        effective = get("/config")
        assert effective["snapshot"] is False
        assert effective["username"] == "collection-test"
        browser_skill = (
            settings["config_home"] / "opencode/skills/archivebox-browser/SKILL.md"
        )
        assert str(browser_skill) not in effective["instructions"]
        assert not browser_skill.exists()
        # Verify the actual fallback indexer's traversal independently of its
        # asynchronous cache, which could otherwise be empty before indexing ends.
        indexed = subprocess.run(
            [rg_binary, "--no-config", "--files", "--glob=!**/.git/**", "."],
            cwd=collection,
            capture_output=True,
            text=True,
        )
        assert indexed.returncode == 1, indexed.stderr
        assert indexed.stdout == ""
        assert get("/find/file", query="unique-", limit=100) == []
        assert get("/file/status") == []
        content = get("/file/content", path=str(payload.relative_to(collection)))
        assert content["content"] == payload.read_text()
        assert json.loads(config.read_text())["snapshot"] is True
        assert ignore.read_text().startswith("# Administrator rules\n*.tmp\n")
        assert not (repo / ".git" / "opencode").exists()
        assert not (settings["data_home"] / "opencode" / "snapshot").exists()
    finally:
        runtime._stop_owned_process()


@pytest.fixture
def live_opencode(tmp_path, opencode_env):
    """A real plugin server without ArchiveBox collection or Django setup."""
    from abx_plugins.plugins.opencode import runtime

    collection = tmp_path / "collection"
    collection.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = runtime._settings(
        {
            "DATA_DIR": str(collection),
            "OPENCODE_PORT": port,
            "ABXPKG_LIB_DIR": opencode_env["ABXPKG_LIB_DIR"],
        },
    )
    settings["archivebox_admin_url"] = "http://archivebox.localhost:5797/admin"
    try:
        ok, error = runtime._ensure_opencode(settings)
        assert ok, error
        yield settings
    finally:
        runtime._stop_owned_process()


def test_agent_reloads_machine_providers(live_opencode):
    from abx_plugins.plugins.opencode import runtime

    def read(path):
        status, _, body = runtime.proxy(live_opencode, "GET", path, (), {}, b"")
        assert status == 200
        assert isinstance(body, (bytes, runtime.ProxyBody))
        payload = body if isinstance(body, bytes) else b"".join(body)
        assert b"machine-provider-marker" not in payload
        return json.loads(payload)

    original = runtime._PROCESS
    config = live_opencode["config"]
    config.update(
        OPENAI_API_KEY="machine-provider-marker-openai",
        ANTHROPIC_API_KEY="machine-provider-marker-anthropic",
        OPENCODE_MODEL="openai-compatible/Qwen3-8B",
        OPENAI_COMPATIBLE_BASE_URL="http://localhost:8080/v1",
        OPENAI_COMPATIBLE_API_KEY="machine-provider-marker-local",
    )
    providers = read("provider")
    assert {"openai", "anthropic", "openai-compatible"} <= set(providers["connected"])
    assert original is not None and original.poll() is not None
    updated = runtime._PROCESS
    assert read("config")["model"] == config["OPENCODE_MODEL"]
    assert "openai" in {p["id"] for p in read("config/providers")["providers"]}
    assert runtime._PROCESS is updated
    config.update(OPENCODE_MODEL="openai/gpt-5.4", OPENAI_COMPATIBLE_BASE_URL="")
    assert read("config")["model"] == "openai/gpt-5.4"
    assert "openai-compatible" not in read("provider")["connected"]


def test_opencode_oauth_callback_waits_for_user_and_preserves_cancellation(
    live_opencode,
):
    from abx_plugins.plugins.opencode import runtime

    # The dialog discovers methods before authorizing. Its first request
    # initializes the collection, independently of the callback's read deadline.
    status, _, body = runtime.proxy(live_opencode, "GET", "provider/auth", (), {}, b"")
    assert status == 200
    assert isinstance(body, bytes)
    assert json.loads(body)["openai"][0]["type"] == "oauth"

    settings: dict = {**live_opencode, "timeout": 1}
    headers = {"Content-Type": "application/json"}
    status, _, body = runtime.proxy(
        settings,
        "POST",
        "provider/openai/oauth/authorize",
        (),
        headers,
        b'{"method":0}',
    )
    assert status == 200
    assert isinstance(body, bytes)
    authorization = json.loads(body)
    assert urlsplit(authorization["url"]).hostname == "auth.openai.com"
    redirect = parse_qs(urlsplit(authorization["url"]).query)["redirect_uri"][0]
    callback_origin = urlsplit(redirect)
    assert callback_origin.hostname == "localhost"

    with ThreadPoolExecutor(max_workers=1) as executor:
        callback = executor.submit(
            runtime.proxy,
            settings,
            "POST",
            "provider/openai/oauth/callback",
            (),
            headers,
            b'{"method":0}',
        )
        try:
            # A real pending authorization must outlive the ordinary API read
            # timeout. No tokens or substituted provider responses are used.
            with pytest.raises(FutureTimeoutError):
                callback.result(timeout=2)
        finally:
            cancelled = requests.get(
                f"{callback_origin.scheme}://{callback_origin.netloc}/cancel",
                timeout=5,
            )
            assert cancelled.status_code == 200
            assert cancelled.text == "Login cancelled"
        status, response_headers, body = callback.result(timeout=5)
    assert status == 500
    assert CaseInsensitiveDict(response_headers)["Content-Type"].startswith(
        "application/json",
    )
    assert isinstance(body, bytes)
    error = json.loads(body)
    assert error["name"] == "UnknownError"
    assert error["data"]["ref"].startswith("err_")
    runtime._stop_owned_process()
    # The pnpm launcher can exit before its server child. Stopping the owned
    # process must release both listeners so another collection can authorize.
    with pytest.raises(requests.ConnectionError):
        requests.get(settings["origin"] + "/global/health", timeout=2)
    with pytest.raises(requests.ConnectionError):
        requests.get(
            f"{callback_origin.scheme}://{callback_origin.netloc}/cancel",
            timeout=2,
        )


def test_concurrent_opencode_startup_waits_until_server_is_ready(
    live_opencode,
    monkeypatch,
):
    from abx_plugins.plugins.opencode import runtime

    runtime._stop_owned_process()
    requests_get = requests.get
    first_probes = []
    last_probes = deque(maxlen=8)
    probe_names = {
        live_opencode["origin"] + "/global/health": "authenticated health",
        live_opencode["origin"] + "/session": "anonymous session",
    }

    def record_probe(url, *args, **kwargs):
        probe = probe_names.get(url)
        if probe is None:
            return requests_get(url, *args, **kwargs)
        started = time.monotonic()
        outcome = None
        try:
            response = requests_get(url, *args, **kwargs)
            outcome = response.status_code
            return response
        except requests.RequestException as error:
            # The exception text can include request details; the chain's types
            # and numeric errno distinguish refusal from a failed HTTP exchange.
            causes = []
            cause = error
            while cause is not None and len(causes) < 6:
                errno = getattr(cause, "errno", None)
                causes.append(
                    (type(cause).__name__, errno if isinstance(errno, int) else None),
                )
                cause = cause.__cause__ or cause.__context__
            outcome = causes
            raise
        finally:
            event = (
                current_thread().name,
                probe,
                round(time.monotonic() - started, 3),
                outcome,
            )
            if len(first_probes) < 8:
                first_probes.append(event)
            else:
                last_probes.append(event)

    monkeypatch.setattr(requests, "get", record_probe)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(runtime._ensure_opencode, [live_opencode] * 2))

    assert results == [(True, ""), (True, "")], first_probes + list(last_probes)
    assert runtime._health(live_opencode), first_probes + list(last_probes)


def test_opencode_reuses_a_ready_owned_process_until_port_changes(live_opencode):
    from abx_plugins.plugins.opencode import runtime

    process = runtime._PROCESS
    assert process is not None
    ok, error = runtime._ensure_opencode(live_opencode)
    assert ok, error
    assert runtime._PROCESS is process
    assert process.poll() is None

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = runtime._settings({**live_opencode["config"], "OPENCODE_PORT": port})
    ok, error = runtime._ensure_opencode(settings)
    assert ok, error
    assert runtime._PROCESS is not process
    assert process.poll() is not None
    assert runtime._health(settings)


def test_opencode_server_rejects_unauthenticated_local_pages(live_opencode):
    from abx_plugins.plugins.opencode import runtime

    # OpenCode's CORS allows any http://localhost:* origin, which is where
    # one-domain ArchiveBox modes replay archived JavaScript. Only the
    # authenticated ArchiveBox proxy may reach the shell-capable agent API.
    for method in ("GET", "POST"):
        response = requests.request(
            method,
            f"{live_opencode['origin']}/session",
            params={"directory": str(live_opencode["workdir"])},
            headers={"Origin": "http://localhost:8000"},
            json={} if method == "POST" else None,
            timeout=10,
        )
        assert response.status_code == 401, (method, response.status_code)

    status, _headers, body = runtime.proxy(
        live_opencode,
        "GET",
        "session",
        (("directory", str(live_opencode["workdir"])),),
        {"Accept": "application/json"},
        b"",
    )
    assert isinstance(body, bytes)
    assert status == 200, body[:200]
    assert isinstance(json.loads(body), list)
    password_file = live_opencode["opencode_dir"] / "server_password"
    assert password_file.stat().st_mode & 0o777 == 0o600


def test_large_ordinary_proxy_response_keeps_backpressure(live_opencode, httpserver):
    """Exercise the real socket transport alongside the real stock local server."""
    import asyncio
    import hashlib
    import threading
    import tracemalloc
    from collections.abc import AsyncIterator

    from werkzeug.wrappers import Response

    from abx_plugins.plugins.opencode import runtime

    block = b"data from a normal OpenCode response\n" * 1500
    copies = 512
    expected_size = len(block) * copies
    completed = threading.Event()
    returned = threading.Event()
    writer_closed = threading.Event()
    active = 0

    def download(_request):
        def chunks():
            try:
                for index in range(copies):
                    # Don't send most of the body until the caller is already
                    # consuming it; an eager proxy can't return this response.
                    if index == 4 and not returned.wait(10):
                        raise AssertionError(
                            "proxy did not expose the response before consuming its body",
                        )
                    yield block
                completed.set()
            finally:
                writer_closed.set()

        return Response(
            chunks(),
            content_type="application/octet-stream",
            headers={"Content-Length": str(expected_size)},
        )

    httpserver.expect_request("/file/content").respond_with_handler(download)
    local = {
        **live_opencode,
        "origin": httpserver.url_for("/").rstrip("/"),
        "timeout": 5,
    }

    async def exercise():
        nonlocal active
        release = []
        tracemalloc.start()
        try:
            status, headers, body = await runtime.proxy_async(
                local,
                "GET",
                "file/content",
                (),
                {},
                b"",
                own=release.append,
            )
            assert status == 200 and len(release) == 1
            assert headers["Content-Length"] == str(expected_size)
            assert not completed.is_set()
            before_body, header_peak = tracemalloc.get_traced_memory()
            assert header_peak < expected_size // 2, header_peak
            tracemalloc.reset_peak()
            returned.set()
            digest = hashlib.sha256()
            assert isinstance(body, AsyncIterator)
            async for chunk in body:
                assert len(chunk) <= 64 * 1024
                digest.update(chunk)
                active += len(chunk)
            _, peak = tracemalloc.get_traced_memory()
            assert peak - before_body < expected_size // 2, (peak, before_body)
            print(
                f"proxy fixture: {expected_size=} {header_peak=} body_allocation={peak - before_body}",
            )
            expected_digest = hashlib.sha256()
            for _ in range(copies):
                expected_digest.update(block)
            assert (
                digest.digest() == expected_digest.digest() and active == expected_size
            )
        finally:
            returned.set()
            tracemalloc.stop()
            if release:
                await release[0]()

    asyncio.run(exercise())
    assert completed.wait(2) and writer_closed.wait(2)


def test_proxy_preserves_range_and_packed_wire_body(live_opencode, httpserver):
    import gzip

    from abx_plugins.plugins.opencode import runtime

    packed = gzip.compress(b"archivebox synthetic data\n")
    httpserver.expect_request(
        "/file",
        headers={"Range": "bytes=2-13"},
    ).respond_with_data(
        packed[2:14],
        status=206,
        headers={
            "Content-Type": "application/octet-stream",
            "Content-Encoding": "gzip",
            "Content-Range": f"bytes 2-13/{len(packed)}",
        },
    )
    local = {**live_opencode, "origin": httpserver.url_for("/").rstrip("/")}
    status, headers, body = runtime.proxy(
        local,
        "GET",
        "file",
        (),
        {"Range": "bytes=2-13"},
        b"",
    )
    assert status == 206
    assert headers["Content-Range"] == f"bytes 2-13/{len(packed)}"
    assert headers["Content-Encoding"] == "gzip"
    assert headers["Content-Length"] == "12"
    assert isinstance(body, runtime.ProxyBody)
    assert b"".join(body) == packed[2:14]
    assert body.closed


def test_proxy_redirect_does_not_follow_or_log_query(live_opencode, httpserver, caplog):
    import asyncio
    import logging

    from abx_plugins.plugins.opencode import runtime

    httpserver.expect_request(
        "/redirect",
        query_string={"q": "private-proxy-marker"},
    ).respond_with_data(
        b"",
        status=302,
        headers={"Location": "/target"},
    )
    local = {**live_opencode, "origin": httpserver.url_for("/").rstrip("/")}
    args = (local, "GET", "redirect", (("q", "private-proxy-marker"),), {}, b"")

    async def exchange():
        release = []
        try:
            return await runtime.proxy_async(*args, own=release.append)
        finally:
            assert len(release) == 1
            await release[0]()

    # The fixture server logs its own access line; the host must not.
    with (
        caplog.at_level(logging.INFO, logger="httpx"),
        caplog.at_level(logging.WARNING, logger="werkzeug"),
    ):
        for result in (
            runtime.proxy(*args, allow_stream=False),
            asyncio.run(exchange()),
        ):
            status, headers, body = result
            assert status == 302 and body == b""
            assert headers["Location"] == "/admin/agent/opencode/target"
    assert "private-proxy-marker" not in caplog.text


def test_old_asgi_host_caps_upstream_buffer(live_opencode, httpserver):
    from werkzeug.wrappers import Response

    from abx_plugins.plugins.opencode import runtime

    block = b"ordinary data block" * 2048
    complete = []

    def download(_request):
        def content():
            for _ in range(1024):
                yield block
            complete.append(True)

        return Response(content(), content_type="application/octet-stream")

    httpserver.expect_request("/download").respond_with_handler(download)
    local = {**live_opencode, "origin": httpserver.url_for("/").rstrip("/")}
    with pytest.raises(RuntimeError, match="exceeded the buffering limit"):
        runtime.proxy(local, "GET", "download", (), {}, b"", allow_stream=False)
    assert not complete
