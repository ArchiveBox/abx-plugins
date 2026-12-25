"""Loaded only by the protected provider-capture jobs in both repositories."""

import json
import os
import time
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from urllib.parse import urlsplit

import pytest


def provider(item):
    if item.path.stem == "test_authenticated_provider_replay":
        return item.callspec.params["plugin"]
    # New providers must opt in with their actual domain and export format.
    return {
        "test_figma_authenticated": "figma",
        "test_canva_authenticated": "canva",
        "test_miro_authenticated": "miro",
        "test_substack_authenticated": "substack",
    }[item.path.stem]


def has_profile(site):
    """Reject absent or expired inputs before browser setup. The export still tests access."""
    if site == "substack":
        path = os.environ.get("COOKIES_FILE")
        if not path or not Path(path).stat().st_size:
            return False
        jar = MozillaCookieJar(path)
        jar.load(ignore_discard=True)
        return any(
            c.domain.lstrip(".") == "substack.com" and not c.is_expired() for c in jar
        )

    path = os.environ.get("AUTH_STORAGE_FILE")
    if not path:
        return False
    state = json.loads(Path(path).read_text())
    domain = f"{site}.com"
    for cookie in state.get("cookies", []):
        host = cookie.get("domain") or urlsplit(cookie.get("url", "")).hostname or ""
        host = host.lower().lstrip(".")
        if host != domain and not host.endswith("." + domain):
            continue
        # Chrome and extension exports use different expiry keys. Session
        # cookies have no absolute expiry and cannot prove a login either way.
        expiry = cookie.get("expires", cookie.get("expirationDate"))
        if expiry in (None, -1) or float(expiry) > time.time():
            return True
    return False


def unavailable(item, reason):
    site = provider(item)
    message = f"{site} provider test unverified: {reason}"
    # A browser persona must actually export the fixture for a green check.
    # Substack uses the independent cookies.txt monitor.
    level = "warning" if site == "substack" else "error"
    # Pytest captures test output, so write annotations outside capture.
    with item.config.pluginmanager.getplugin(
        "capturemanager",
    ).global_and_fixture_disabled():
        print(f"\n::{level}::{message}", flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as stream:
            stream.write(f"- {message}\n")
    if level == "warning":
        pytest.skip(message)
    pytest.fail(message, pytrace=False)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    if not has_profile(provider(item)):
        unavailable(item, "profile missing or expired")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    # A profile can expire after setup. Only explicit provider responses
    # qualify. Timeouts, menu changes and export assertions must still fail.
    try:
        return (yield)
    except PermissionError as error:
        if str(error) == f"Persona must be logged in to {provider(item)}.com":
            unavailable(item, "sign-in required")
        raise
    except RuntimeError as error:
        first, _, metadata = str(error).partition("\nNavigation metadata: ")
        if (
            first.strip()
            == "Navigation failed: ERROR: HTTP 403: document request failed"
            and metadata
        ):
            navigation = json.loads(metadata)
            if (
                navigation.get("status") == 403
                and navigation.get("challenge_detected") is True
                and navigation.get("challenge_cleared") is False
            ):
                unavailable(item, "HTTP 403 with an unresolved browser challenge")
        raise
