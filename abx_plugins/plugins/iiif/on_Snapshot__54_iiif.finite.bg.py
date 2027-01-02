#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Save IIIF Presentation manifests directly or from a viewer's optional saved DOM."""

import codecs
import os
import re
import signal
import subprocess
import sys
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl, urljoin, urlsplit

import rich_click as click

from abx_plugins.plugins.base.filesystem import resolve_contained_file
from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    emit_process_ready,
    load_config,
)


def manifest_url(url):
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"}:
        return None
    # Universal Viewer and Mirador links can carry the manifest in the
    # fragment. Do this before examining the path of the viewer itself.
    for query in (parts.query, parts.fragment.lstrip("?")):
        for key, value in parse_qsl(query):
            if key.lower() in {
                "manifest",
                "iiif-content",
                "iiif-manifest",
            } and value.startswith(("https://", "http://")):
                return value
    path = parts.path.lower().rstrip("/")
    if re.search(r"/manifest(?:\.json(?:ld)?)?$", path) or (
        ("/iiif/" in path or (parts.hostname or "").startswith("iiif."))
        and (
            re.search(r"/(?:presentation|manifests?)/", path)
            or path.endswith((".json", ".jsonld"))
        )
        and not path.endswith(("/info.json", "/context.json"))
    ):
        return url
    return None


class ManifestLinks(HTMLParser):
    def __init__(self, url):
        super().__init__()
        self.base = url
        self.url = None

    def handle_starttag(self, tag, attrs):
        if self.url:
            return
        fields = dict(attrs)
        direct = fields.get("data-iiif-manifest") or fields.get("data-manifest")
        link = direct or fields.get("href") or fields.get("src") or ""
        if not link:
            return
        url = urljoin(self.base, link)
        hint = " ".join(str(v) for _, v in attrs).lower()
        # Ordinary web-app manifests are unrelated, even on library sites.
        if "iiif" in hint or fields.get("data-iiif-manifest"):
            if direct or (tag == "link" and "iiif.io/api/presentation" in hint):
                self.url = url
            else:
                self.url = manifest_url(url)

    def handle_data(self, data):
        # Some viewers (including Wellcome) put the source in embedded
        # JSON instead of an anchor. Never execute viewer JavaScript.
        if self.url or self.lasttag != "script" or "iiif" not in data.lower():
            return
        for link in re.finditer(r'"(https?://[^"\s<>]+)"', data.replace(r"\/", "/")):
            url = link.group(1)
            if "iiif" in url.lower() and (source := manifest_url(url)):
                self.url = source
                return


def discover(url, root):
    if source := manifest_url(url):
        return source
    # Repository viewers can live on arbitrary domains. Inspect only the
    # rendered document if available. Never start Chrome for discovery.
    try:
        with resolve_contained_file(root, "dom/output.html") as (path, info):
            if info.st_size > 16 * 1024 * 1024:
                return None
            with path.open("rb") as stream:
                tail = b""
                while chunk := stream.read(65536):
                    if b"iiif" in (tail + chunk).lower():
                        break
                    tail = chunk[-3:]
                else:
                    return None
                # Rewind for the parser so a tag split across chunks stays
                # intact and markup inside script strings isn't read as HTML.
                stream.seek(0)
                parser = ManifestLinks(url)
                for chunk in codecs.iterdecode(
                    iter(lambda: stream.read(65536), b""),
                    "utf-8",
                    errors="replace",
                ):
                    parser.feed(chunk)
                    if parser.url:
                        return parser.url
    except (OSError, ValueError):
        return None


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True)
def main(url):
    config = load_config(hydrate_binaries=False, hydrate_user_agent=False)
    if not config.IIIF_ENABLED:
        return emit_archive_result_record("skipped", "IIIF_ENABLED=False")
    root = Path(config.SNAP_DIR or ".").resolve()
    source = discover(url, root)
    if not source:
        return emit_archive_result_record("noresults", "No IIIF manifest")
    # Snapshot cleanup sends SIGTERM to the entire group. Finish the finite
    # download during its grace period. A forced kill cannot publish a partial PDF.
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    emit_process_ready("IIIF download started")
    output = root / "iiif"
    output.mkdir(exist_ok=True)
    os.chdir(output)
    # Only the converter needs the native PDF library. Keep disabled and
    # unrelated snapshots free of package installs and network requests.
    with tempfile.TemporaryDirectory(dir=output, prefix=".iiif-") as tmp:
        stage = Path(tmp)
        subprocess.run(
            [str(Path(__file__).resolve().with_name("capture.py")), f"--url={source}"],
            cwd=stage,
            check=True,
            timeout=config.IIIF_TIMEOUT,
            stdout=sys.stderr,
        )
        if not (stage / "output.pdf").exists():
            return emit_archive_result_record("noresults", "No IIIF image pages")
        # A revised manifest may have fewer pages. Replace the old set only
        # after all new files have been written and the PDF has closed.
        files = list(stage.iterdir())
        stale = set(output.glob("page-*.*")) - {output / file.name for file in files}
        for file in sorted(files, key=lambda file: file.name == "manifest.json"):
            file.replace(output / file.name)
        for file in stale:
            if re.fullmatch(
                r"page-\d{5,}(?:-annotations-\d+\.json|-source\.txt|\.(?:jpg|png|xml|txt))",
                file.name,
            ):
                file.unlink()
    emit_archive_result_record("succeeded", "iiif/manifest.json")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(error, file=sys.stderr)
        emit_archive_result_record("failed", str(error))
        sys.exit(1)
