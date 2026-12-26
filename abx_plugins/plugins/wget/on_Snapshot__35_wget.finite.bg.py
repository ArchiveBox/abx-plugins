#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
# ruff: noqa: E402
#
# Archive a URL using wget.
#
# Usage: on_Snapshot__35_wget.finite.bg.py --url=<url>
# Output: Downloads files to $PWD
#
# Environment variables:
#     WGET_ENABLED: Enable wget archiving (default: True)
#     WGET_WARC_ENABLED: Save WARC file (default: True)
#     WGET_BINARY: Path to wget binary (default: wget)
#     WGET_TIMEOUT: Timeout in seconds (x-fallback: TIMEOUT)
#     WGET_USER_AGENT: User agent string (x-fallback: USER_AGENT)
#     WGET_COOKIES_FILE: Path to cookies file (x-fallback: COOKIES_FILE)
#     WGET_CHECK_SSL_VALIDITY: Whether to check SSL certificates (x-fallback: CHECK_SSL_VALIDITY)
#     WGET_ARGS: Default wget arguments (JSON array)
#     WGET_ARGS_EXTRA: Extra arguments to append (JSON array)
#

import signal
import sys

# Snapshot cleanup sends SIGTERM to the whole hook process group as the polite
# shutdown signal before the hard SIGKILL deadline. This hook is a finite
# downloader, so treating SIGTERM as "stop now" corrupts the normal contract:
# an in-flight download becomes a failed ArchiveResult even though cleanup would
# have allowed it to finish within the hook timeout. Installing SIG_IGN before
# any heavy imports or subprocess creation also makes downloader children inherit
# the same disposition across exec, so the whole process group either finishes
# its work and exits normally or is stopped by the later SIGKILL deadline.
signal.signal(signal.SIGTERM, signal.SIG_IGN)

if any(arg == "--url" or arg.startswith("--url=") for arg in sys.argv[1:]):
    print("wget download started", flush=True)

import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    has_netscape_cookie_entries,
    has_staticfile_output,
    iri_to_uri,
    load_config,
)

import rich_click as click


# Extractor metadata
PLUGIN_NAME = "wget"
BIN_NAME = "wget"
PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = load_config()
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
os.chdir(OUTPUT_DIR)


def rel_output(path_str: str | None) -> str | None:
    if not path_str:
        return path_str
    path = Path(path_str)
    resolved = path.resolve()
    if not resolved.exists():
        return path_str
    try:
        return str(resolved.relative_to(SNAP_DIR.resolve()))
    except Exception:
        return path.name or path_str


def unescape_wget_filename(name: str) -> str:
    """Decode the octal byte escapes wget uses for filenames under LC_ALL=C.

    The hook runs wget in the C locale so its messages stay parseable English,
    but there it prints non-ASCII filename bytes as \\303\\274 instead of ü.
    """
    return re.sub(
        rb"\\([0-7]{3})",
        lambda match: bytes([int(match[1], 8)]),
        name.encode("utf-8", "surrogateescape"),
    ).decode("utf-8", "surrogateescape")


def document_filename(filename: str) -> str:
    """Keep the primary document's Unicode name alongside wget's converted links."""
    path = Path(filename)
    if "%" not in path.name:
        return filename

    # Only decode UTF-8 multibyte sequences. Wget's ASCII escapes for
    # separators, control characters and reserved names must stay literal.
    try:
        name = re.sub(
            r"(?:%[89A-Fa-f][0-9A-Fa-f])+",
            lambda match: unquote(match[0], errors="strict"),
            path.name,
        )
    except UnicodeDecodeError:
        # The byte limit can cut the final escape sequence short.
        return filename
    if (
        name == path.name
        or path.is_symlink()
        or not path.resolve().is_relative_to(OUTPUT_DIR)
    ):
        return filename
    # Wget already converted page and asset references to the escaped
    # path. Renaming would break them. Never replace a different file.
    native = path.with_name(name)
    try:
        native.hardlink_to(path)
    except FileExistsError:
        if native.is_symlink() or not native.samefile(path):
            return filename
    return str(native)


def has_response_trailers(url: str) -> bool:
    """Check the optional headers capture for this page before fetching requisites."""
    try:
        record = json.loads((SNAP_DIR / "headers" / "headers.json").read_bytes())
    except (OSError, ValueError):
        return False
    if not isinstance(record, dict) or record.get("url") != url:
        return False
    headers = record.get("response_headers", record.get("headers"))
    return isinstance(headers, dict) and any(
        name.lower() == "trailer" and isinstance(value, str) and value.strip()
        for name, value in headers.items()
    )


def document_used_cookies(warc_path: Path) -> bool | None:
    # Read just the first document request, before the response body or
    # any page requisites. Cookies set by the response don't count.
    from warcio.archiveiterator import ArchiveIterator
    from warcio.exceptions import ArchiveLoadFailed

    try:
        with warc_path.open("rb") as stream:
            for record in ArchiveIterator(stream):
                if record.rec_type == "request" and record.http_headers:
                    return bool(record.http_headers.get_header("Cookie"))
                if record.rec_type == "response":
                    break
    except (OSError, EOFError, ValueError, ArchiveLoadFailed):
        pass
    return None


def save_wget(url: str, binary: str, metadata: dict) -> tuple[bool, str | None, str]:
    """
    Archive URL using wget.

    Returns: (success, output_path, error_message)
    """
    # Load config from config.json (auto-resolves x-aliases and x-fallback from env)
    config = load_config()
    timeout = config.WGET_TIMEOUT
    user_agent = config.WGET_USER_AGENT
    check_ssl = config.WGET_CHECK_SSL_VALIDITY
    cookies_file = config.WGET_COOKIES_FILE
    wget_args = config.WGET_ARGS
    wget_args_extra = config.WGET_ARGS_EXTRA
    warc_enabled = config.WGET_WARC_ENABLED

    # --timeout resets the connection timeout too. Apply the shorter TCP
    # deadline afterwards so one unreachable asset cannot consume minutes of
    # the page budget before wget even tries the remaining requisites.
    cmd = [binary, f"--timeout={timeout}"]
    # GNU Wget 1.25 reads only one line after the final chunk. A trailer
    # leaves a CRLF on the socket, so Wget treats the next response as
    # HTTP/0.9 and waits for EOF even after the whole file has arrived.
    if has_response_trailers(url):
        cmd.append("--no-http-keep-alive")
    # Crawls pin their WGET_ARGS. Wget truncates long names by byte, so
    # a previously pinned Windows setting can split UTF-8 in both the log
    # and the file itself. Let wget escape bytes before it rewrites links.
    cmd.extend(
        "--restrict-file-names=windows,ascii"
        if arg == "--restrict-file-names=windows"
        else arg
        for arg in wget_args
    )

    if user_agent:
        cmd.append(f"--user-agent={user_agent}")

    warc_path = None
    if warc_enabled:
        warc_dir = Path("warc")
        warc_dir.mkdir(exist_ok=True)
        warc_path = warc_dir / str(int(datetime.now(timezone.utc).timestamp()))
        cmd.append(f"--warc-file={warc_path}")
    else:
        cmd.append("--timestamping")

    if has_netscape_cookie_entries(cookies_file):
        cmd.extend(["--load-cookies", cookies_file])

    if not check_ssl:
        cmd.extend(["--no-check-certificate", "--no-hsts"])

    if wget_args_extra:
        cmd.extend(wget_args_extra)

    # Wget reports the requested document before its page requisites. Use its
    # actual filename, including redirects and --adjust-extension, rather than
    # guessing from directory traversal order (which can pick an ad iframe).
    # Give wget an ASCII URI (IDNA host, UTF-8 percent-encoded path): under
    # LC_ALL=C it cannot know the charset of a Unicode URL. Userinfo stays in
    # the URL; wget answers the server's Basic challenge with it.
    cmd.extend(["--no-quiet", "--verbose", iri_to_uri(url)])

    # Run wget
    try:
        print("saving page with wget...", file=sys.stderr)
        error = ""
        result = None
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                env={**os.environ, "LC_ALL": "C"},
                # Background hooks own their lifetime: WGET_TIMEOUT is the budget,
                # and consumers waiting on wget's files plan around it.
                timeout=timeout,
            )
            log = result.stderr
            if result.returncode != 0:
                error = f"wget failed (exit={result.returncode})"
        except subprocess.TimeoutExpired as timed_out:
            # wget's --timeout is per read, so a trickling page requisite can
            # outlive the budget after the requested page was already saved.
            # TimeoutExpired always carries raw bytes, even with text=True.
            log = (timed_out.stderr or b"").decode("utf-8", "replace")
            error = f"Timed out after {timeout} seconds"
        print(log, file=sys.stderr, end="")

        if warc_path is not None:
            sent = document_used_cookies(warc_path.with_suffix(".warc.gz"))
            if sent is not None:
                metadata["cookies_used"] = sent

        # A nonzero exit or timeout alone is not a failed capture: exit 8 means
        # *any* fetched URL got an HTTP error, including a 404 favicon or
        # stylesheet. Only the requested document decides. wget reports it
        # first and never prints "saved" for an HTTP error response.
        for line in log.splitlines():
            saved = re.search(r"'(.+)' saved \[", line)
            unchanged = re.match(r"File '(.+)' not modified on server\.", line)
            match = saved or unchanged
            filename = unescape_wget_filename(match[1]) if match else ""
            if filename and Path(filename).is_file():
                if error:
                    print(
                        f"WARNING: {error}; keeping the saved page {filename}",
                        file=sys.stderr,
                    )
                return True, document_filename(filename), ""

        if error:
            # Nothing was saved, so wget never reached any page requisites and
            # its HTTP error belongs to the requested document (e.g. a bot
            # wall's 403). Name it instead of leaving only the exit code.
            http_errors = re.findall(r"^\S+ \S+ (ERROR \d+: .+?)\.?$", log, re.M)
            if http_errors:
                error = f"{error}: {http_errors[-1]}"
                if result is not None and result.returncode == 8:
                    print(f"WARNING: {error}", file=sys.stderr)
                    return True, "No files downloaded", ""
            return False, None, error
        return True, "No files downloaded", ""

    except Exception as e:
        return False, None, f"{type(e).__name__}: {e}"


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True, help="URL to archive")
def main(url: str):
    """Archive a URL using wget."""

    output = None
    error = ""

    try:
        config = load_config()

        # Check if wget is enabled
        if not config.WGET_ENABLED:
            print("Skipping wget (WGET_ENABLED=False)", file=sys.stderr)
            emit_archive_result_record("skipped", "WGET_ENABLED=False")
            sys.exit(0)

        # Check if staticfile extractor already handled this (permanent skip)
        if has_staticfile_output():
            print(
                "Skipping wget - staticfile extractor already downloaded this",
                file=sys.stderr,
            )
            emit_archive_result_record("noresults", "staticfile already handled")
            sys.exit(0)

        # Get binary from environment
        binary = config.WGET_BINARY

        # Run extraction
        metadata = {}
        success, output, error = save_wget(url, binary, metadata)

        if success:
            status = "noresults" if output == "No files downloaded" else "succeeded"
            # Success - emit ArchiveResult
            emit_archive_result_record(
                status, rel_output(output) or "", output_json=metadata
            )
            sys.exit(0)
        else:
            print(f"ERROR: {error}", file=sys.stderr)
            emit_archive_result_record("failed", error or "", output_json=metadata)
            sys.exit(1)

    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        print(f"ERROR: {error}", file=sys.stderr)
        emit_archive_result_record("failed", error)
        sys.exit(1)


if __name__ == "__main__":
    main()
