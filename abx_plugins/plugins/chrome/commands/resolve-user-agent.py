#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Read the active user agent without launching a browser or loading its SDK."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

_AUTOMATIC_USER_AGENTS = {
    "",
    "Mozilla/5.0 (compatible; ArchiveBox/1.0)",
    "Mozilla/5.0 (compatible; abx-dl/1.0; +https://github.com/ArchiveBox/abx-dl)",
}


def is_automatic_user_agent(value: str) -> bool:
    return value in _AUTOMATIC_USER_AGENTS or bool(
        re.fullmatch(
            re.escape(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 ArchiveBox/",
            )
            + r"[0-9A-Za-z.+-]+"
            + re.escape(" (+https://github.com/ArchiveBox/ArchiveBox/)"),
            value,
        ),
    )


def _user_agent_metadata_paths(
    config: Mapping[str, Any],
    *,
    user_config: Mapping[str, str] | None,
    environ: Mapping[str, str],
) -> Iterator[Path]:
    for key in ("SNAP_DIR", "CRAWL_DIR"):
        if config.get(key):
            yield Path(str(config[key])).expanduser() / "chrome" / "browser.json"
    candidate = (
        environ.get("CHROME_BINARY")
        or (user_config or {}).get(
            "CHROME_BINARY",
        )
        or config.get("CHROME_BINARY")
    )
    if not candidate or not Path(str(candidate)).is_absolute():
        return
    # Saved metadata needs no config parsing or package imports.
    from abx_plugins.plugins.base.utils import (
        _load_schema,
        _resolve_schema_payload,
        _schema_properties,
    )

    keys = (
        "CHROME_BINARY",
        "CHROME_CDP_URL",
        "CHROME_IS_LOCAL",
        "CHROME_HEADLESS",
        "CHROME_ARGS",
        "CHROME_ARGS_EXTRA",
    )
    schema = _schema_properties(_load_schema(Path(__file__).parents[1] / "config.json"))
    chrome = _resolve_schema_payload(
        {key: schema[key] for key in keys},
        resolved_config=config,
        user_config=user_config,
        environ=environ,
    )
    # Environment booleans are still strings here, before Pydantic validation.
    # Match JS parsing (both of these Chrome settings default to true).
    false_values = {"false", "0", "no", "off"}
    binary_path = Path(chrome["CHROME_BINARY"])
    if (
        not binary_path.is_absolute()
        or chrome["CHROME_CDP_URL"].strip()
        or str(chrome["CHROME_IS_LOCAL"]).strip().lower() in false_values
    ):
        return
    try:
        binary = binary_path.resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        return
    # Match user_agent.js's ordered, compact UTF-8 JSON before hashing.
    identity = [
        str(binary),
        str(chrome["CHROME_HEADLESS"]).strip().lower() not in false_values,
        chrome["CHROME_ARGS"],
        chrome["CHROME_ARGS_EXTRA"],
    ]
    key = hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode(),
    ).hexdigest()
    # Match chromeRuntimeRoot in user_agent.js. Never trust another user's cache
    # or a symlink under a shared system temp directory.
    uid = os.getuid() if hasattr(os, "getuid") else "user"
    # The hook's HOME and TMPDIR can differ from the orchestrator's.
    tmp = str(
        config.get("TMP_DIR")
        or environ.get("TMPDIR")
        or environ.get("TMP")
        or environ.get("TEMP")
        or tempfile.gettempdir(),
    )
    if tmp == "~" or tmp.startswith("~/"):
        tmp = str(Path(environ.get("HOME") or Path.home()) / tmp[2:])
    root = Path(tmp) / f"abx-chrome-{uid}"
    try:
        if root.is_symlink() or (uid != "user" and root.stat().st_uid != uid):
            return
    except OSError:
        return
    yield root / f"chrome-user-agent-{key}.json"


def resolve_user_agent(
    config: Mapping[str, Any],
    *,
    result: dict[str, Any],
    user_config: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve HTTP identity from saved Chrome state, without launching it.

    Snapshot/crawl metadata retains the active persona identity; the shared cache
    contains only the matching local launch's native identity. A browserless
    install stays supported.
    """
    configured = str(config.get("USER_AGENT") or "")
    automatic = is_automatic_user_agent(configured)
    if not automatic and not re.search(r"(?:Headless)?Chrome/", configured):
        return configured
    for index, path in enumerate(
        _user_agent_metadata_paths(
            config,
            user_config=user_config,
            environ=config if environ is None else environ,
        ),
    ):
        try:
            # Only the primary file can be reused without masking newer
            # snapshot metadata. Record its version from the open handle.
            with path.open() as source:
                metadata = json.load(source)
                mtime = os.fstat(source.fileno()).st_mtime_ns
            if not isinstance(metadata, dict):
                continue
            identity = metadata.get("userAgentOverride", metadata)
            value = identity.get("userAgent") if isinstance(identity, dict) else None
            if (
                isinstance(value, str)
                and value.strip()
                and not any(char in value for char in "\r\n")
            ):
                version = re.search(r"(?:Headless)?Chrome/(\d+)\.", value)
                if (
                    index == 0
                    and path.name == "browser.json"
                    and (automatic or version)
                ):
                    result.update(source=str(path), mtime=str(mtime))
                if automatic:
                    return value
                if version:
                    # Match Chrome's reduced-version emulation, retaining the
                    # configured persona's platform and custom product tokens.
                    return re.sub(
                        r"(Chrome|HeadlessChrome)/(?:\{)?\d+\.\d+\.\d+(?:\.\d+)?(?:\})?",
                        rf"\g<1>/{version[1]}.0.0.0",
                        configured,
                    )
        except (OSError, ValueError):
            continue
    return "" if automatic else configured


if __name__ == "__main__":
    request = json.load(sys.stdin)
    fallbacks = request.pop("fallbacks")
    result: dict[str, Any] = {}
    agent = resolve_user_agent(**request, result=result)
    original = request["config"].get("USER_AGENT", "")
    values = {"USER_AGENT": agent}
    for key, value in fallbacks.items():
        if value == original or is_automatic_user_agent(value):
            values[key] = agent
    print(json.dumps({**result, "values": values}))
