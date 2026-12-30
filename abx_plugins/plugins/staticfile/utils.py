"""Read saved file results without starting a capture."""

import json
import os
from pathlib import Path

from abx_plugins.plugins.base.utils import (
    TEXT_SOURCE_MIME_TYPES,
    build_request,
    has_binary_source_navigation,
    has_failed_source_navigation,
    read_file_url_text,
)


def has_staticfile_output(staticfile_dir: str = "../staticfile") -> bool:
    """Read portable completion metadata, or legacy logs from older captures."""
    sf_dir = Path(staticfile_dir)
    if not sf_dir.exists():
        return False
    result_path = sf_dir / "result.json"
    if result_path.exists():
        try:
            result = json.loads(result_path.read_text())
            if (
                not isinstance(result, dict)
                or result.get("type") != "ArchiveResult"
                or result.get("status") != "succeeded"
                or not isinstance(result.get("output_str"), str)
                or Path(result["output_str"]).is_absolute()
            ):
                return False
            snapshot = sf_dir.parent.resolve()
            output = (snapshot / result["output_str"]).resolve()
            return (
                output.is_relative_to(snapshot)
                and output.is_file()
                and output.stat().st_size > 0
            )
        except (ValueError, OSError):
            return False
    stdout_log = sf_dir / "stdout.log"
    if not stdout_log.exists():
        return False
    for line in stdout_log.read_text(errors="ignore").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            record.get("type") == "ArchiveResult"
            and record.get("status") == "succeeded"
        ):
            return True
    return False


def iter_staticfile_text_inputs(
    snap_dir: Path | str | None = None,
    url: str | None = None,
) -> tuple[Path, ...]:
    """Return imported text and the captured main document's raw text body."""
    base = Path(snap_dir or os.environ.get("SNAP_DIR") or ".").expanduser().resolve()
    staticfile_dir = base / "staticfile"
    paths = set(staticfile_dir.glob("*.txt"))
    result_file = staticfile_dir / "result.json"
    metadata = result_file if result_file.is_file() else staticfile_dir / "stdout.log"
    if metadata.is_file():
        for line in metadata.read_text(errors="replace").split("\n"):
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (
                not isinstance(record, dict)
                or record.get("type") != "ArchiveResult"
                or record.get("status") != "succeeded"
            ):
                continue
            content_type = (
                str(record.get("content_type", "")).split(";", 1)[0].strip().lower()
            )
            output = record.get("output_str")
            if not isinstance(output, str) or not (
                content_type.startswith("text/")
                or content_type in TEXT_SOURCE_MIME_TYPES
            ):
                continue
            # Staticfile reuses the responses-owned body when available. Its
            # portable result path must still remain inside this snapshot.
            path = (base / output).resolve()
            if path.is_relative_to(base):
                paths.add(path)
    # Only text parsers need the optional raw response. Hooks that just
    # check for a completed download need no document processing.
    from abx_plugins.plugins.responses.documents import captured_document_path

    document = captured_document_path(base, url)
    if document:
        paths.add(document)
    return tuple(
        path
        for path in sorted(paths)
        if path.resolve().is_relative_to(base)
        and path.is_file()
        and path.stat().st_size > 0
    )


def read_snapshot_source_text(
    url: str,
    *,
    snap_dir: Path,
    timeout: float,
    user_agent: str,
) -> str:
    """Read captured/imported source, with HTTP fallback for standalone parsers.

    Completed navigation is this capture's attempt. Transport or HTTP failures
    do not authorize a new origin request per parser. Saved/imported text still
    takes precedence, and a failure for another URL is unrelated.
    """
    source_paths = iter_staticfile_text_inputs(snap_dir, url)
    if source_paths:
        return "\n".join(
            path.read_text(encoding="utf-8", errors="replace") for path in source_paths
        )
    file_content = read_file_url_text(url)
    if file_content is not None:
        return file_content
    if not url.startswith(("http://", "https://")):
        return ""
    if has_failed_source_navigation(url, snap_dir) or has_binary_source_navigation(
        url,
        snap_dir,
    ):
        return ""

    import urllib.request

    request = build_request(url, headers={"User-Agent": user_agent})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", errors="replace")
