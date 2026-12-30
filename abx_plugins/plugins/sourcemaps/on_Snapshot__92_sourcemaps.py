#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Save source maps for scripts captured by the responses plugin."""

import base64
import hashlib
import json
import os
import re
import signal
import sys
import tempfile
from pathlib import Path
from queue import SimpleQueue
from threading import Thread
from urllib.error import HTTPError, URLError
from urllib.parse import unquote_to_bytes, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen

import rich_click as click

from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    load_config,
    write_text_atomic,
)

CONFIG = load_config()
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT = SNAP_DIR / "sourcemaps"
MAX_BYTES = 32 * 1024 * 1024
# Each in-flight response can occupy MAX_BYTES until the main thread saves it.
MAX_IN_FLIGHT = 4
REFERENCE = re.compile(
    rb"(?:/\/[#@]\s*sourceMappingURL\s*=\s*([^\s]+)|/\*[#@]\s*sourceMappingURL\s*=\s*([^\s*]+)\s*\*/)",
)


def get_map(reference, script_url, timeout):
    if reference.startswith("data:"):
        header, data = reference.split(",", 1)
        raw = (
            base64.b64decode(data, validate=True)
            if ";base64" in header
            else unquote_to_bytes(data)
        )
        return raw, "inline"
    url = urljoin(script_url, reference)
    if urlsplit(url).scheme not in ("http", "https"):
        return None, url
    request = Request(url, headers={"User-Agent": str(CONFIG.USER_AGENT)})
    with urlopen(request, timeout=timeout) as response:
        raw = response.read(MAX_BYTES + 1)
    return raw, url


def candidates(script, url, timeout, headers):
    matches = list(REFERENCE.finditer(script))
    if matches:
        return [
            (matches[-1].group(1) or matches[-1].group(2)).decode("utf-8", "replace"),
        ]
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return []
    captured_headers = isinstance(headers, dict)
    headers = (
        {str(key).lower(): value for key, value in headers.items()}
        if isinstance(headers, dict)
        else {}
    )
    header = headers.get("sourcemap") or headers.get("x-sourcemap")
    if isinstance(header, str) and header.strip():
        return [header.strip()]
    if not captured_headers:
        # Older response indexes have no headers field. Only those need an
        # HTTP lookup to distinguish an absent header from an unknown one.
        try:
            request = Request(url, headers={"User-Agent": str(CONFIG.USER_AGENT)})
            with urlopen(request, timeout=timeout) as response:
                header = response.headers.get("SourceMap") or response.headers.get(
                    "X-SourceMap",
                )
            if header:
                return [header.strip()]
        except (HTTPError, URLError, TimeoutError) as error:
            print(f"Source map header unavailable: {url}: {error}", file=sys.stderr)
    if not parts.path.lower().endswith(".min.js"):
        return []
    # Some minified libraries omit the directive but publish conventional map names.
    return [
        urlunsplit((parts.scheme, parts.netloc, parts.path + ".map", parts.query, "")),
        urlunsplit(
            (parts.scheme, parts.netloc, parts.path[:-3] + ".map", parts.query, ""),
        ),
    ]


def scripts(index, response_dir, timeout):
    seen = set()
    with index.open("rb") as stream:
        for order, line in enumerate(stream):
            try:
                entry = json.loads(line)
                if not isinstance(entry, dict) or entry.get("resourceType") != "script":
                    continue
                script_url = entry.get("url")
                if not isinstance(script_url, str) or script_url in seen:
                    continue
                script_parts = urlsplit(script_url)
                if (
                    script_parts.scheme not in ("http", "https")
                    or not script_parts.hostname
                ):
                    continue
                source = (response_dir / entry["path"]).resolve()
                if (
                    not source.is_relative_to(response_dir.resolve())
                    or not source.is_file()
                ):
                    continue
                if not 0 < source.stat().st_size <= MAX_BYTES:
                    continue
                script = source.read_bytes()
            except (ValueError, TypeError, KeyError, OSError):
                # A corrupt index entry must not shadow a later saved copy.
                continue
            seen.add(script_url)
            references = candidates(script, script_url, timeout, entry.get("headers"))
            if references:
                yield order, script_url, references


def fetch_maps(index, response_dir, timeout):
    completed = SimpleQueue()

    def fetch(order, script_url, references):
        try:
            result = get_map(references[0], script_url, timeout)
        except Exception as error:
            result = error
        completed.put((order, script_url, references, result))

    pending = 0
    scripts_iter = scripts(index, response_dir, timeout)
    while True:
        while pending < MAX_IN_FLIGHT:
            script = next(scripts_iter, None)
            if script is None:
                break
            # A blocked DNS lookup must not delay exit after the hook deadline.
            # Workers never touch output files or stderr, so exit is safe.
            Thread(target=fetch, args=script, daemon=True).start()
            pending += 1
        if not pending:
            return
        order, script_url, references, result = completed.get()
        pending -= 1
        try:
            if isinstance(result, Exception):
                raise result
            raw, map_url = result
            if raw and len(raw) <= MAX_BYTES:
                parsed = json.loads(raw)
                if (
                    isinstance(parsed, dict)
                    and parsed.get("version") == 3
                    and isinstance(parsed.get("sources", []), list)
                    and ("mappings" in parsed or "sections" in parsed)
                ):
                    yield (
                        order,
                        script_url,
                        raw,
                        map_url,
                        len(parsed.get("sources", [])),
                    )
                    continue
        except (HTTPError, URLError, TimeoutError) as error:
            url = urljoin(script_url, references[0])
            print(f"Source map unavailable: {url}: {error}", file=sys.stderr)
        except (ValueError, UnicodeError, OSError) as error:
            print(f"Invalid source map for {script_url}: {error}", file=sys.stderr)
        # Guessed filenames for one script are alternatives. Only try the
        # next name if the preceding request did not produce a valid map.
        if len(references) > 1:
            Thread(
                target=fetch,
                args=(order, script_url, references[1:]),
                daemon=True,
            ).start()
            pending += 1


class CaptureDeadlineExceeded(BaseException):
    pass


def deadline_expired(signum, frame):
    raise CaptureDeadlineExceeded()


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True)
def main(url):
    if not CONFIG.SOURCEMAPS_ENABLED:
        emit_archive_result_record("skipped", "SOURCEMAPS_ENABLED=False")
        return
    # Keep an explicit total budget below the runner's hook timeout, including
    # DNS, response bodies and all requests, so it can report an honest failure.
    timeout = int(CONFIG.SOURCEMAPS_TIMEOUT)
    signal.signal(signal.SIGALRM, deadline_expired)
    signal.setitimer(signal.ITIMER_REAL, max(0.5, timeout * 0.8))
    try:
        OUTPUT.mkdir(parents=True, exist_ok=True)
        response_dir = SNAP_DIR / "responses"
        index = response_dir / "index.jsonl"
        if not index.is_file():
            raise FileNotFoundError("responses/index.jsonl is missing")
        records = {}
        with tempfile.TemporaryDirectory(dir=OUTPUT) as directory:
            stage = Path(directory)
            for order, script_url, raw, map_url, source_count in fetch_maps(
                index,
                response_dir,
                min(timeout, 5),
            ):
                filename = f"{hashlib.sha256(raw).hexdigest()}.map"
                (stage / filename).write_bytes(raw)
                records[order] = {
                    "script_url": script_url,
                    "map_url": map_url,
                    "path": filename,
                    "sources": source_count,
                }

            # Content-addressed maps permit publication before the index.
            # Remove old maps only after a completed scan switches the index.
            current = {row["path"] for row in records.values()}
            for filename in current:
                os.replace(stage / filename, OUTPUT / filename)
            if records:
                ordered = [records[key] for key in sorted(records)]
                write_text_atomic(
                    OUTPUT / "index.json",
                    json.dumps(ordered, indent=2) + "\n",
                )
            else:
                (OUTPUT / "index.json").unlink(missing_ok=True)
            for old in OUTPUT.glob("*.map"):
                if re.fullmatch("[0-9a-f]{64}", old.stem) and old.name not in current:
                    old.unlink()
        if not records:
            emit_archive_result_record("noresults", "No source maps found")
            return
        emit_archive_result_record("succeeded", "sourcemaps/index.json")
    except CaptureDeadlineExceeded:
        print("Source map capture exceeded its total time budget", file=sys.stderr)
        emit_archive_result_record(
            "failed",
            "Source map capture exceeded its time budget",
        )
        sys.exit(1)
    except Exception as error:
        print(
            f"Source map capture failed: {type(error).__name__}: {error}",
            file=sys.stderr,
        )
        emit_archive_result_record("failed", str(error))
        sys.exit(1)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


if __name__ == "__main__":
    main()
