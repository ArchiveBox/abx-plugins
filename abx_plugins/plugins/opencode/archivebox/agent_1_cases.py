import shutil
from pathlib import Path
from urllib.parse import quote

import pytest
import requests

from archivebox.tests.conftest import (
    ADMIN_TEST_HOST,
    run_archivebox_cmd,
    _set_archivebox_config,
)
from archivebox.config.common import get_config


pytestmark = pytest.mark.django_db(transaction=True)


def test_opencode_disabled_via_cli_stays_disabled(
    admin_client,
    initialized_archive,
    api_headers,
):
    from archivebox.importers.catalog import get_importers

    _set_archivebox_config(initialized_archive, "OPENCODE_ENABLED=False")

    assert get_config().model_dump()["OPENCODE_ENABLED"] is False
    assert (
        admin_client.get(
            "/api/v1/agent/session",
            {"session_id": ""},
            **api_headers,
        ).status_code
        == 404
    )
    for url in ("/admin/agent/", "/admin/agent"):
        page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
        assert page.status_code == 200
        assert b"OpenCode is disabled" in page.content
        assert b"OPENCODE_ENABLED=True" in page.content
        assert b"archivebox install" not in page.content
        assert b"#id_plugin_config__opencode__OPENCODE_ENABLED" in page.content
        assert b"https://plugins.archivebox.io#opencode" in page.content
        assert b"abx_plugins/plugins/opencode/README.md" in page.content
        assert b"opencode-agent-frame" not in page.content
        assert b'<dialog id="providers"' in page.content
        assert b"Enable AI Features<small>(Powered by OpenCode)</small>" in page.content
        assert b"Enable OpenCode Agent" not in page.content
        assert b'frame.src = "/admin/agent/opencode/"' in page.content
        assert b"?providers=1" not in page.content
    feeds = get_importers()
    assert ("importers_browser", "google_sheet_rows") in feeds
    for plugin, feed in feeds:
        url = f"/admin/importers/new/{plugin}/{feed}/"
        page = admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST)
        assert page.status_code == 200
        browser = plugin == "importers_browser"
        assert (b"data-opencode-providers href=" in page.content) == browser
        assert (b'<dialog id="providers"' in page.content) == browser
    for url in ("/admin/agent/opencode/global/health", "/admin/agent/browser/list"):
        assert admin_client.get(url, HTTP_HOST=ADMIN_TEST_HOST).status_code == 404
    for path in ("/add/", "/admin/core/snapshot/"):
        response = admin_client.get(path, HTTP_HOST=ADMIN_TEST_HOST)
        assert response.status_code == 200
        assert b'href="/admin/agent' not in response.content


def test_opencode_proxy_blocks_cross_site_fetch_metadata(
    admin_client,
    db,
    live_opencode,
):
    response = admin_client.post(
        "/admin/agent/opencode/session",
        data=b"{}",
        content_type="application/json",
        HTTP_HOST=ADMIN_TEST_HOST,
        HTTP_SEC_FETCH_SITE="cross-site",
    )

    assert response.status_code == 403


def test_opencode_proxy_waits_for_owned_process_readiness(
    admin_client,
    live_opencode,
    api_headers,
):
    from abx_plugins.plugins.opencode import runtime

    process = runtime._PROCESS
    assert process is not None
    runtime._PROCESS_READY = None
    workdir = quote(str(live_opencode.config.data_dir.resolve()))

    response = admin_client.get(
        f"/admin/agent/opencode/path?directory={workdir}",
        HTTP_HOST=ADMIN_TEST_HOST,
        HTTP_SEC_FETCH_SITE="same-origin",
    )

    assert response.status_code == 200
    assert runtime._PROCESS is process
    assert runtime._PROCESS_READY is process

    endpoint = "/api/v1/agent/session"
    started = admin_client.post(
        endpoint,
        {"prompt": "How many snapshots are in my archive?"},
        content_type="application/json",
        **api_headers,
    )
    assert started.status_code == 200, started.content
    session_id = started.json()["session_id"]
    assert started.json()["session_url"].endswith(f"/admin/agent/?session={session_id}")
    page = admin_client.get(
        "/admin/agent/",
        {"session": session_id},
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert page.context["proxy_url"].endswith("/" + session_id)
    progress = admin_client.get(endpoint, {"session_id": session_id}, **api_headers)
    assert progress.status_code == 200 and progress.json()["session_id"] == session_id
    assert "messages" in progress.json()
    followup = admin_client.post(
        f"{endpoint}?session_id={session_id}",
        {"prompt": "Which was saved most recently?"},
        content_type="application/json",
        **api_headers,
    )
    assert followup.status_code == 200 and followup.json()["session_id"] == session_id


def test_opencode_proxy_preserves_protocol_headers(admin_client, live_opencode):
    from abx_plugins.plugins.opencode import runtime

    headers = {"HTTP_HOST": ADMIN_TEST_HOST, "HTTP_SEC_FETCH_SITE": "same-origin"}
    settings = live_opencode.settings
    upstream = requests.get(
        settings["origin"] + "/",
        auth=runtime._server_auth(settings),
        timeout=settings["timeout"],
    )
    assert upstream.status_code == 200
    native_policy = upstream.headers["Content-Security-Policy"]
    document = admin_client.get("/admin/agent/opencode/", **headers)
    assert document.status_code == 200
    assert document.headers["Content-Security-Policy"] == (
        native_policy + ", frame-ancestors 'self'"
    )
    assert document.headers["X-Frame-Options"] == "SAMEORIGIN"

    created = admin_client.post(
        "/admin/agent/opencode/pty",
        data={"command": "/bin/sh", "args": []},
        content_type="application/json",
        **headers,
    )
    assert created.status_code == 200
    path = f"/admin/agent/opencode/pty/{created.json()['id']}"
    try:
        response = admin_client.post(
            path + "/connect-token",
            HTTP_X_OPENCODE_TICKET="1",
            **headers,
        )
        assert response.status_code == 200, response.content
        assert response.json()["ticket"]
    finally:
        deleted = admin_client.delete(path, **headers)
    assert deleted.status_code == 200, deleted.content


def test_opencode_starts_with_isolated_state(admin_client, live_opencode):
    from abx_plugins.plugins.opencode import runtime

    workdir = str(live_opencode.config.data_dir.resolve())
    state_dir = live_opencode.config.state_dir

    assert not (Path(workdir) / ".git").exists()
    agent = admin_client.get("/admin/agent", HTTP_HOST=ADMIN_TEST_HOST)
    assert agent.status_code == 200

    frame = admin_client.get(
        agent.context["proxy_url"],
        HTTP_HOST=ADMIN_TEST_HOST,
    )
    assert frame.status_code == 302
    assert not (Path(workdir) / ".git").exists()

    project = requests.get(
        f"{live_opencode.settings['origin']}/project/current",
        params={"directory": workdir},
        auth=runtime._server_auth(live_opencode.settings),
        timeout=live_opencode.settings["timeout"],
    )
    project.raise_for_status()

    config = requests.get(
        f"{live_opencode.settings['origin']}/global/config",
        auth=runtime._server_auth(live_opencode.settings),
        timeout=live_opencode.settings["timeout"],
    )
    config.raise_for_status()

    assert Path(live_opencode.settings["workdir"]).resolve() == Path(workdir)
    assert project.json()["id"] == "global"
    assert not project.json().get("vcs")
    assert not config.json().get("model")
    assert config.json()["snapshot"] is False
    effective_config = requests.get(
        f"{live_opencode.settings['origin']}/config",
        params={"directory": workdir},
        auth=runtime._server_auth(live_opencode.settings),
        timeout=live_opencode.settings["timeout"],
    )
    effective_config.raise_for_status()
    assert "instructions" in effective_config.json(), effective_config.json()
    instructions = effective_config.json()["instructions"]
    assert str(state_dir / "SKILL.md") in instructions
    context_file = state_dir / "server_context.md"
    assert str(context_file) in instructions
    assert "plugin opencode context" in context_file.read_text()
    assert live_opencode.process.poll() is None
    path = requests.get(
        f"{live_opencode.settings['origin']}/path",
        params={"directory": workdir},
        auth=runtime._server_auth(live_opencode.settings),
        timeout=live_opencode.settings["timeout"],
    )
    path.raise_for_status()
    assert Path(path.json()["directory"]).resolve() == Path(workdir)

    diff = requests.get(
        f"{live_opencode.settings['origin']}/vcs/diff",
        params={"directory": workdir, "mode": "git"},
        auth=runtime._server_auth(live_opencode.settings),
        timeout=5,
    )
    diff.raise_for_status()
    assert diff.json() == []
    assert (state_dir / "data" / "opencode" / "opencode.db").is_file()
    assert (state_dir / "SKILL.md").is_file()
    assert (
        state_dir / "config" / "opencode" / "skills" / "archivebox" / "SKILL.md"
    ).resolve() == state_dir / "SKILL.md"


@pytest.mark.parametrize(
    ("damaged_file", "missing"),
    [
        ("runtime.py", True),
        ("templates/agent.html", True),
        ("templates/agent.html", False),
        ("templates/navigation.html", False),
        ("templates/add.html", False),
    ],
)
def test_opencode_incomplete_install_does_not_break_archivebox(
    installed_opencode,
    tmp_path,
    damaged_file,
    missing,
):
    import abx_plugins

    # Exercise a genuinely incomplete installation in a separate process;
    # never alter the shared package or intercept Python imports.
    site = tmp_path / "site"
    installed = site / "abx_plugins"
    shutil.copytree(
        Path(abx_plugins.__file__).parent,
        installed,
        ignore=shutil.ignore_patterns("__pycache__", "tests"),
    )
    damaged_path = installed / "plugins" / "opencode" / damaged_file
    if missing:
        damaged_path.unlink()
    else:
        damaged_path.write_text("{% invalid_template_tag %}")
    expected_status = (
        200
        if damaged_file in {"templates/navigation.html", "templates/add.html"}
        else 503
    )
    script = f"""
import sys
from pathlib import Path
import abx_plugins
from django.test import Client
from django.contrib.auth import get_user_model
assert Path(abx_plugins.__file__).is_relative_to({str(site)!r})
user = get_user_model().objects.create_superuser(username='optional-service-test')
client = Client(HTTP_HOST={ADMIN_TEST_HOST!r})
client.force_login(user)
for path in ('/health/', '/add/', '/admin/core/snapshot/'):
    assert client.get(path).status_code == 200, path
assert 'abx_plugins.plugins.opencode.runtime' not in sys.modules
response = client.get('/admin/agent')
assert response.status_code == {expected_status}, response.status_code
if response.status_code == 503:
    assert b'OpenCode is unavailable' in response.content
    assert b'ArchiveBox server logs' in response.content
    assert b'archivebox install' not in response.content
    assert b'#id_plugin_config__opencode__OPENCODE_ENABLED' in response.content
    assert b'Traceback' not in response.content
if {damaged_file != "runtime.py"!r}:
    from abx_plugins.plugins.opencode import runtime
    assert runtime._PROCESS is None
for path in ('/health/', '/add/', '/admin/core/snapshot/'):
    assert client.get(path).status_code == 200, path
print('OPTIONAL_SERVICE_FAILURE_ISOLATED')
"""
    result = run_archivebox_cmd(
        ["shell", "-c", script],
        cwd=installed_opencode.config.data_dir,
        env={**installed_opencode.config.env, "PYTHONPATH": str(site)},
        timeout=90,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert isinstance(result.stdout, str)
    assert "OPTIONAL_SERVICE_FAILURE_ISOLATED" in result.stdout
