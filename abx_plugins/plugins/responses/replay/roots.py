import re
import json
import posixpath
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from abx_plugins.plugins.base.filesystem import resolve_contained_file


def replay_roots(snapshot_root: Path, url: str) -> tuple[str, ...]:
    """Locate this capture's original-host URL aliases."""
    host = urlsplit(url).hostname
    return (f"responses/{host.lower()}",) if host else ()


def replay_asset_path(snapshot_root: Path, rel_path: str) -> str | None:
    """Recover relative module imports from this capture's successful GETs."""
    path = PurePosixPath(rel_path)
    # Older replay documents can resolve ./all/ against the snapshot URL
    # instead of responses/. The capture filename already identifies the body.
    if path.parent == PurePosixPath("all") and re.match(
        r"^\d{8}T\d{6}__GET__[0-9a-fA-F-]{36}__",
        path.name,
    ):
        return f"responses/{path}"
    if path.suffix not in {".js", ".mjs"} or len(path.parts) < 3:
        return None
    # A mirrored script retains its original host and directory. Under all/,
    # the browser has lost both. Only accept an unambiguous fingerprinted
    # filename there, never an arbitrary main.js from a different origin.
    mirrored = path.parts[0] == "wget"
    if not mirrored and not (
        path.parent == PurePosixPath("responses/all")
        and re.search(r"[.-][0-9a-fA-F]{8,}\.m?js$", path.name)
    ):
        return None
    target = path.name.encode()
    match = None
    try:
        # The actual filename can be truncated. Match the original URL and
        # stream the index without materializing every response for one import.
        with (
            resolve_contained_file(snapshot_root, "responses/index.jsonl") as (
                source,
                _info,
            ),
            source.open("rb") as lines,
        ):
            for line in lines:
                if target not in line:
                    continue
                try:
                    record = json.loads(line)
                    if (
                        not isinstance(record, dict)
                        or record.get("method") != "GET"
                        or record.get("status") != 200
                    ):
                        continue
                    url = urlsplit(str(record.get("url", "")))
                except ValueError:
                    continue
                if (
                    url.scheme not in {"https", "http"}
                    or posixpath.basename(url.path) != path.name
                ):
                    continue
                if mirrored and f"wget/{url.netloc}{url.path}" != rel_path:
                    continue
                saved = PurePosixPath(str(record.get("path", "")))
                if saved.parent != PurePosixPath("all") or saved.suffix != path.suffix:
                    continue
                if match and match != saved:
                    return None
                match = saved
    except (OSError, ValueError, RuntimeError):
        return None
    return f"responses/{match}" if match else None
