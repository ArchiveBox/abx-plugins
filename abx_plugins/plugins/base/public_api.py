"""Bounded public API captures for URL-specific snapshot hooks."""

import argparse
import gzip
import json
import sys
import time
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import urlopen

from abx_plugins.plugins.base.utils import (
    build_request,
    emit_archive_result_record,
    load_config,
    matches_url,
    read_source_navigation,
    write_text_atomic,
)


class PublicAPI:
    def __init__(self, directory, timeout):
        self.directory = directory
        self.deadline = time.monotonic() + timeout
        self.remaining = 32 * 1024 * 1024

    def fetch(
        self,
        url,
        *,
        optional=False,
        accept="application/json",
        response_headers=None,
    ):
        # All pages and attachments share the hook's time and byte budgets.
        # Public APIs need an identifiable user agent, never browser cookies.
        try:
            timeout = self.deadline - time.monotonic()
            if timeout <= 0 or not self.remaining:
                raise TimeoutError("Capture limit reached")
            request = build_request(
                url,
                headers={
                    "User-Agent": "ArchiveBox/0.9 (+https://github.com/ArchiveBox/ArchiveBox)",
                    "Accept": accept,
                },
            )
            with urlopen(request, timeout=timeout) as response:
                if response_headers is not None:
                    response_headers.update(
                        (k.lower(), v) for k, v in response.headers.items()
                    )
                limit = min(self.remaining, 8 * 1024 * 1024)
                # Stack Exchange can gzip a response even without negotiation.
                stream = (
                    gzip.GzipFile(fileobj=response)
                    if response.headers.get("Content-Encoding") == "gzip"
                    else response
                )
                data = stream.read(limit + 1)
                self.remaining -= min(len(data), self.remaining)
                if len(data) > limit:
                    raise ValueError("Response exceeds capture limit")
                return json.loads(data) if accept == "application/json" else data
        except (OSError, ValueError, HTTPException, EOFError) as error:
            if not optional:
                raise
            print(f"Optional resource unavailable: {error}", file=sys.stderr)
            return None

    def save(self, name, value):
        self.directory.mkdir(exist_ok=True)
        if isinstance(value, bytes):
            (self.directory / name).write_bytes(value)
        else:
            write_text_atomic(
                self.directory / name,
                value
                if isinstance(value, str)
                else json.dumps(value, ensure_ascii=False, indent=2),
            )

    def image(self, url, stem):
        data = self.fetch(url, optional=True, accept="image/*")
        if not data:
            return None
        for prefix, suffix in [
            (b"\xff\xd8\xff", "jpg"),
            (b"\x89PNG", "png"),
            (b"RIFF", "webp"),
        ]:
            if data.startswith(prefix) and (suffix != "webp" or data[8:12] == b"WEBP"):
                filename = f"{stem}.{suffix}"
                self.save(filename, data)
                return filename
        return None


def capture(script, extract, *, filenames=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    args, _ = parser.parse_known_args()
    path = Path(script)
    name = path.parent.name
    config = path.with_name("config.json")
    manifest = json.loads(config.read_text())
    urls = manifest["urls"]
    filename = manifest["default_output_path"]
    options = load_config(config, hydrate_binaries=False, hydrate_user_agent=False)
    flag = name.upper() + "_ENABLED"
    if not getattr(options, flag):
        return emit_archive_result_record("skipped", flag + "=False")
    root = Path(options.SNAP_DIR or ".")
    navigation = read_source_navigation(args.url, root)
    parsed = urlsplit(navigation.get("finalUrl") or args.url)
    if not matches_url(parsed, urls):
        return emit_archive_result_record("skipped", f"No matching {name} URL")
    api = PublicAPI(root / name, getattr(options, name.upper() + "_TIMEOUT"))
    try:
        entry = extract(parsed, api)
        if not entry:
            return emit_archive_result_record("noresults", f"No matching {name} URL")
        # Retain the previous output until its replacement is on disk.
        primary = filename
        if filenames:
            filename = filenames.get(entry.get("@type"), primary)
        api.save(filename, {"@context": "https://schema.org", **entry})
        if filenames:
            for other in {primary, *filenames.values()} - {filename}:
                (api.directory / other).unlink(missing_ok=True)
    except (ValueError, OSError, HTTPException, EOFError, KeyError, TypeError) as error:
        if isinstance(error, HTTPError) and error.code in (404, 410):
            return emit_archive_result_record("noresults", str(error))
        emit_archive_result_record("failed", str(error))
        raise SystemExit(1) from error
    emit_archive_result_record("succeeded", f"{name}/{filename}")
