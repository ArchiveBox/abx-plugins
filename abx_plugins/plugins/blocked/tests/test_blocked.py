"""Check the saved response and the records emitted by the standalone hook."""

import json
import os
from http import HTTPStatus
from pathlib import Path
from uuid import uuid4

import pytest

from abx_plugins.plugins.blocked.detect import detect
from abx_plugins.plugins.base.testing import parse_jsonl_records, run_hook

HOOK = Path(__file__).parents[1] / "on_Snapshot__84_blocked.py"


@pytest.mark.parametrize(
    "enabled, status",
    [("true", "noresults"), ("false", "skipped")],
)
def test_without_inputs(tmp_path, enabled, status):
    snapshot_id = str(uuid4())
    code, stdout, stderr = run_hook(
        HOOK,
        "https://news.ycombinator.com/",
        snapshot_id,
        cwd=tmp_path,
        env={
            **os.environ,
            "BLOCKED_ENABLED": enabled,
            "SNAP_DIR": str(tmp_path),
            "EXTRA_CONTEXT": json.dumps({"snapshot_id": snapshot_id}),
        },
    )
    assert code == 0, stderr
    (result,) = parse_jsonl_records(stdout)
    assert result["type"] == "ArchiveResult" and result["status"] == status
    assert result["snapshot_id"] == snapshot_id
    assert not (tmp_path / "blocked/blocked.json").exists()


@pytest.mark.usefixtures("ensure_chrome_test_prereqs")
def test_saved_main_document(tmp_path, httpserver):
    from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session
    from abx_plugins.plugins.chrome.tests.test_chrome_challenge import navigate

    url = httpserver.url_for("/article")
    snapshot_id = str(uuid4())
    with chrome_session(
        tmp_path,
        test_url=url,
        snapshot_id=snapshot_id,
        navigate=False,
    ) as (_, _, chrome_dir, env):
        root = chrome_dir.parent
        report = root / "blocked/blocked.json"
        for status in (403, 429, 200):
            httpserver.expect_oneshot_request("/article").respond_with_data(
                HTTPStatus(status).phrase,
                status=status,
                content_type="text/html",
            )
            process, _, navigation = navigate(url, chrome_dir, env)
            assert navigation["status"] == status, process.stderr
            code, stdout, stderr = run_hook(HOOK, url, snapshot_id, cwd=root, env=env)
            assert code == 0, stderr
            records = parse_jsonl_records(stdout)
            result = records[-1]
            if status == 200:
                assert result["status"] == "noresults"
                assert len(records) == 1 and not report.exists()
                continue
            tag, result = records
            assert tag["type"] == "Tag" and tag["name"] == "blocked"
            assert result["type"] == "ArchiveResult" and result["status"] == "succeeded"
            assert result["output_str"] == report.name
            data = json.loads(report.read_text())
            assert result["output_json"] == data
            assert (
                data["status"] == status and data["reason"] == HTTPStatus(status).phrase
            )
            assert ("retry_reason" in data) == (status == 429)


@pytest.mark.parametrize(
    "title, reason",
    [
        ("Just a moment...", "Security check"),
        ("Error: DOI Not Found", "Error page"),
        ("HTTP 403 Forbidden", "Error page"),
        ("Security Verification", "Security check"),
        ("Checking if the site connection is secure", "Security check"),
        ("Performing security verification", "Security check"),
        ("Please complete the security check", "Security check"),
        ("CAPTCHA required", "Security check"),
        ("CAPTCHA delivery", "Security check"),
        ("Please enable JS and disable any ad blocker", "Security check"),
        ("DataDome CAPTCHA", "Security check"),
        ("Attention Required! | Cloudflare", "Security check"),
        ("Error 404 (Not Found)!!1", "Error page"),
        ("Verifying your browser | OpenReview", "Security check"),
        ("Checking your browser - reCAPTCHA", "Security check"),
        ("Bloomberg - Are you a robot?", "Security check"),
        ("Login • Instagram", "Sign-in required"),
        ("Log in or sign up to view", "Sign-in required"),
        ("Sign in to CERN", "Sign-in required"),
        ("Page not found – Home | CERN", "Error page"),
        ("Access Denied", "Access denied"),
        ("Checking your browser before accessing | OpenReview", "Security check"),
        ("Vercel Security Checkpoint", "Security check"),
        ("Error 502: Bad Gateway", "Error page"),
        ("Error 503: Service Unavailable", "Error page"),
    ],
)
def test_interstitial_titles(title, reason):
    result = detect(
        "https://doi.org/10.1016/S1045-926X(05)80012-6",
        {"status": 200},
        {},
        title,
    )
    assert result == {"title": title, "reason": reason}


@pytest.mark.parametrize(
    "path",
    [
        "login",
        "log-in",
        "sign-in",
        "signin",
        "signing",
        "auth/realms/cern/login-actions/authenticate",
    ],
)
def test_sign_in_redirect(path):
    page = "https://home.cern/news"
    login = f"https://auth.cern.ch/{path}?next=/news"
    assert detect(page, {"finalUrl": login}, {}, "") == {
        "reason": "Redirected to sign in",
    }
    assert detect(login, {"finalUrl": login}, {}, "") is None


@pytest.mark.parametrize(
    "path",
    ["author", "articles/login-security", "search?q=/auth", "docs#examples/login"],
)
def test_regular_navigation(path):
    title = "Cloudflare is free of CAPTCHAs; Turnstile is free for everyone"
    assert (
        detect(
            "https://archivebox.io/",
            {"finalUrl": f"https://docs.archivebox.io/{path}"},
            {},
            title,
        )
        is None
    )


def test_terminal_response():
    url = "https://doi.org/10.1016/S1045-926X(05)80012-6"
    assert detect(url, {"challenge": "unsolved"}, {}, "") == {
        "reason": "Security check",
    }
    assert detect(url, {"challenge": "unsolved"}, {}, "ScienceDirect") is None
    assert detect(
        url,
        {"error": "Error: Current document did not settle during challenge"},
        {},
        "",
    ) == {"reason": "Security check"}
    assert detect(
        url,
        {"error": "Error: net::ERR_HTTP_RESPONSE_CODE_FAILURE"},
        {},
        "",
    ) == {"reason": "HTTP error"}
    for status in (400, 403, 429, 451, 499, 500, 503, 599):
        result = detect(url, {}, {"status": status}, "")
        assert result and result["status"] == status
    assert detect(url, {"status": 200}, {"status": 429}, "ScienceDirect") is None
    result = detect(url, {"status": 503, "retry_at": "2026-12-31T23:05:00Z"}, {}, "")
    assert result and result["retry_reason"] == "Service Unavailable"
    # A local wait without a Retry-After header must not schedule another crawl.
    result = detect(url, {"status": 503, "retry_after_ms": 60000}, {}, "")
    assert result and "retry_reason" not in result
