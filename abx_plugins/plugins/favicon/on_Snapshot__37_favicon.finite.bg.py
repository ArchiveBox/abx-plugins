#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
# ruff: noqa: E402
#
# Extract favicon from a URL and save it to the local filesystem.
# Supports multiple favicon sources including HTML link tags and a configurable fallback provider.
#
# Usage:
#     ./on_Snapshot__37_favicon.finite.bg.py --url=<url>

import signal
import sys
import time

# Snapshot cleanup sends SIGTERM to the whole hook process group as the polite
# shutdown signal before the hard SIGKILL deadline. This hook is finite work, so
# treating SIGTERM as "stop now" can turn normal cleanup into a failed
# ArchiveResult. Installing SIG_IGN before imports that may perform setup keeps
# cleanup from interrupting the result path; SIGKILL still enforces the hard
# timeout if the hook does not finish.
signal.signal(signal.SIGTERM, signal.SIG_IGN)
# The caller budgets the whole hook. Imports and config resolution can
# consume a meaningful part of that budget on cold or busy machines.
STARTED_AT = time.monotonic()

from abx_plugins.plugins.base.utils import emit_process_ready

if any(arg == "--url" or arg.startswith("--url=") for arg in sys.argv[1:]):
    emit_process_ready("favicon extraction started")

import hashlib
import json
import os
import re
import tempfile

from collections.abc import Iterator
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urldefrag, urljoin, urlparse
from urllib.request import HTTPHandler, HTTPSHandler, Request, build_opener

from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    build_request,
    has_binary_source_navigation,
    has_failed_source_navigation,
    get_config,
    iri_to_uri,
)
from abx_plugins.plugins.responses.documents import captured_document_path

import rich_click as click


# Extractor metadata
PLUGIN_NAME = "favicon"
PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = get_config()
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(OUTPUT_DIR)
OUTPUT_FILE = "favicon.ico"
SUCCESS_OUTPUT = f"{PLUGIN_DIR}/{OUTPUT_FILE}"


class HttpDeadlineExceeded(TimeoutError):
    pass


def open_request(request: Request, timeout: float):
    # urllib uses one socket timeout for both connection setup and reads.
    # Cap TCP/TLS setup for every candidate and redirect so a dead host
    # cannot spend minutes on each favicon path. Restore the remaining
    # read budget once connected, including for slow page downloads.
    class FaviconHTTPConnection(HTTPConnection):
        def connect(self) -> None:
            super().connect()
            if self.sock is not None:
                self.sock.settimeout(timeout)

    class FaviconHTTPSConnection(HTTPSConnection):
        def connect(self) -> None:
            super().connect()
            if self.sock is not None:
                self.sock.settimeout(timeout)

    class FaviconHandler(HTTPSHandler, HTTPHandler):
        def http_open(self, req):
            return self.do_open(FaviconHTTPConnection, req)

        def https_open(self, req):
            return self.do_open(FaviconHTTPSConnection, req)

    return build_opener(FaviconHandler).open(request, timeout=min(15, timeout))


def captured_icon(url: str) -> Iterator[bytes | None]:
    """Read newly completed Chrome responses while an icon request is in flight."""
    directory = SNAP_DIR / "responses"
    try:
        target = urldefrag(iri_to_uri(url))[0]
        with (directory / "index.jsonl").open("rb") as index:
            while True:
                position = index.tell()
                line = index.readline()
                # Chrome may publish the icon after this hook starts. Keep the
                # cursor at a partial line so we only read newly appended data.
                if not line.endswith(b"\n"):
                    index.seek(position)
                    yield None
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if (
                    isinstance(entry, dict)
                    and entry.get("url") == target
                    and entry.get("method") == "GET"
                    and entry.get("status") == 200
                    and str(entry.get("mimeType")).startswith("image/")
                    and isinstance(entry.get("path"), str)
                ):
                    path = (directory / entry["path"]).resolve()
                    if path.is_relative_to(directory / "all") and path.is_file():
                        body = path.read_bytes()
                        if body and hashlib.sha256(body).hexdigest() == entry.get(
                            "responseSha256",
                        ):
                            yield body
                            return
    except (OSError, ValueError):
        # Standalone captures and incomplete optional output use HTTP.
        return


def http_get(
    url: str,
    headers: dict[str, str],
    deadline: float,
    *,
    icon: bool = False,
) -> tuple[int, bytes]:
    # urllib's socket timeout does not bound total response time after a peer
    # accepts the connection. Fork the already-loaded hook process so the
    # parent can enforce a wall-clock deadline without paying for another
    # Python interpreter and full plugin import on every candidate URL.
    if time.monotonic() >= deadline:
        raise HttpDeadlineExceeded("Favicon deadline reached")
    captured = captured_icon(url) if icon else None
    if captured and (body := next(captured, None)):
        return 200, body
    with tempfile.TemporaryFile() as result_file:
        child_pid = os.fork()
        if child_pid == 0:
            # Page, <link rel=icon> hrefs, and provider URLs can all be IRIs
            # (/über, /ícono.png) or carry the page's URL credentials.
            request = build_request(url, headers=headers)
            status = 0
            body = b""
            returncode = 0
            try:
                try:
                    with open_request(request, deadline - time.monotonic()) as response:
                        status = int(response.getcode() or 0)
                        # Origins sometimes return their HTML landing page for a missing icon.
                        if not icon or response.headers.get_content_type() not in (
                            "text/html",
                            "application/xhtml+xml",
                        ):
                            body = response.read()
                except HTTPError as err:
                    status = int(err.code)
                    body = err.read()
                result_file.write(f"{status}\n".encode() + body)
            except BaseException as err:
                returncode = 1
                result_file.write(f"{type(err).__name__}: {err}".encode())
            finally:
                result_file.flush()
                os._exit(returncode)

        check_at = time.monotonic() + 0.25
        child_status = None
        while time.monotonic() < deadline:
            waited_pid, child_status = os.waitpid(child_pid, os.WNOHANG)
            if waited_pid == child_pid:
                break
            if captured and time.monotonic() >= check_at:
                check_at = time.monotonic() + 0.25
                if body := next(captured, None):
                    os.kill(child_pid, signal.SIGKILL)
                    os.waitpid(child_pid, 0)
                    return 200, body
            time.sleep(max(0, min(0.01, deadline - time.monotonic())))
        else:
            os.kill(child_pid, signal.SIGKILL)
            os.waitpid(child_pid, 0)
            raise HttpDeadlineExceeded("Favicon deadline reached")

        result_file.seek(0)
        payload = result_file.read()
        if not os.WIFEXITED(child_status) or os.WEXITSTATUS(child_status) != 0:
            raise RuntimeError(
                payload.decode(errors="replace") or "favicon fetch failed",
            )
        try:
            raw_status, body = payload.split(b"\n", 1)
            return int(raw_status), body
        except (ValueError, TypeError) as err:
            raise RuntimeError("invalid favicon fetch result") from err


def save_favicon(body: bytes) -> str:
    Path(OUTPUT_FILE).write_bytes(body)
    return OUTPUT_FILE


def build_provider_url(provider_template: str, domain: str) -> str:
    if not provider_template:
        return ""

    if "{domain}" in provider_template:
        return provider_template.format(domain=quote(domain, safe=""))

    if "{}" in provider_template:
        return provider_template.format(quote(domain, safe=""))

    return provider_template


def get_favicon(url: str) -> tuple[bool, str | None, str]:
    """
    Fetch favicon from URL.

    Returns: (success, output_path, error_message)
    """

    timeout = int(CONFIG.FAVICON_TIMEOUT)
    # FAVICON_TIMEOUT bounds the whole hook, not each request: with up to
    # five sequential fetches (page, link hrefs, defaults, provider) a
    # per-request budget let one snapshot's favicon run 242s against 120s.
    hook_deadline = STARTED_AT + timeout

    def remaining() -> float:
        return hook_deadline - time.monotonic()

    user_agent = CONFIG.USER_AGENT
    provider_template = (CONFIG.FAVICON_PROVIDER or "").strip()
    headers = {"User-Agent": user_agent}

    # Build list of possible favicon URLs
    parsed = urlparse(url)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    # Providers look domains up in DNS, so give them the IDNA name
    # (xn--mnchen-3ya.de), not a percent-encoded Unicode one.
    domain = urlparse(iri_to_uri(url)).hostname or parsed.netloc

    favicon_urls = [
        urljoin(base_url, "/favicon.ico"),
        urljoin(base_url, "/favicon.png"),
        urljoin(base_url, "/apple-touch-icon.png"),
    ]

    # Four more connections to a dead origin can consume the entire hook
    # budget before the independent favicon provider gets a chance.
    unreachable = has_failed_source_navigation(url, SNAP_DIR, connection_only=True)
    document_failed = has_failed_source_navigation(url, SNAP_DIR)
    # Try to extract favicon URL from HTML link tags
    try:
        document = captured_document_path(SNAP_DIR, url)
        if document:
            status_code, body = 200, document.read_bytes()
        elif document_failed or has_binary_source_navigation(url, SNAP_DIR):
            # The document already failed or has no HTML links. The origin
            # can still serve its own static icons unless it was unreachable.
            status_code, body = 0, b""
        else:
            status_code, body = http_get(url, headers=headers, deadline=hook_deadline)
        if 200 <= status_code < 300 and body:
            html = body.decode("utf-8", errors="replace")
            # Look for <link rel="icon" href="...">
            for match in re.finditer(
                r'<link[^>]+rel=["\'](?:shortcut )?icon["\'][^>]+href=["\']([^"\']+)["\']',
                html,
                re.I,
            ):
                favicon_urls.insert(0, urljoin(url, match.group(1)))

            # Also check reverse order: href before rel
            for match in re.finditer(
                r'<link[^>]+href=["\']([^"\']+)["\'][^>]+rel=["\'](?:shortcut )?icon["\']',
                html,
                re.I,
            ):
                favicon_urls.insert(0, urljoin(url, match.group(1)))
    except Exception:
        pass  # Continue with default favicon URLs

    # Try each URL until we find one that works
    for favicon_url in favicon_urls:
        if (unreachable and urlparse(favicon_url).netloc == parsed.netloc) or (
            document_failed and favicon_url == url
        ):
            if body := next(captured_icon(favicon_url), None):
                return True, save_favicon(body), ""
            continue
        if remaining() <= 0:
            break
        try:
            status_code, body = http_get(
                favicon_url,
                icon=True,
                headers=headers,
                deadline=hook_deadline,
            )
            if 200 <= status_code < 300 and body:
                return True, save_favicon(body), ""
        except HttpDeadlineExceeded:
            break
        except Exception:
            continue

    # Try configured provider as final fallback.
    provider_url = build_provider_url(provider_template, domain)
    if provider_url and remaining() > 0:
        try:
            status_code, body = http_get(
                provider_url,
                icon=True,
                headers=headers,
                deadline=hook_deadline,
            )
            if 200 <= status_code < 300 and body:
                return True, save_favicon(body), ""
        except Exception:
            pass

    return False, None, "No favicon found"


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True, help="URL to extract favicon from")
def main(url: str):
    """Extract favicon from a URL."""
    if not CONFIG.FAVICON_ENABLED:
        emit_archive_result_record("skipped", "FAVICON_ENABLED=False")
        return

    output = None
    status = "failed"
    error = ""
    output_path = OUTPUT_DIR / OUTPUT_FILE

    try:
        # Run extraction
        success, output, error = get_favicon(url)
        if success and output_path.exists() and output_path.stat().st_size > 0:
            status = "succeeded"
            output = OUTPUT_FILE
        else:
            status = "noresults"
            output = None
            error = error or "No favicon found"

    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        status = "failed"

    if error:
        print(f"ERROR: {error}", file=sys.stderr)

    emit_archive_result_record(
        status,
        SUCCESS_OUTPUT if output else (error or ""),
    )

    sys.exit(0 if status in ("succeeded", "noresults", "skipped") else 1)


if __name__ == "__main__":
    main()
