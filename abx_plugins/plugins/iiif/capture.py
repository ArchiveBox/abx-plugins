#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Download a Presentation 2 or 3 manifest and assemble its scans in reading order."""

import json
import re
import socket
import sys
from importlib import import_module
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

import imagesize
import rich_click as click

from abx_plugins.plugins.base.utils import build_request, load_config

pymupdf = import_module("pymupdf")
urllib3 = import_module("urllib3")


def objects(value):
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, dict):
            yield item


def identifier(node):
    return node.get("id") or node.get("@id")


def label(node):
    value = node.get("label")
    if isinstance(value, dict):
        value = value.get("@value") or value.get("en") or next(iter(value.values()), "")
    if isinstance(value, list):
        value = value[0] if value else ""
    if isinstance(value, dict):
        value = value.get("@value")
    return value if isinstance(value, str) else ""


class Download:
    def __init__(self, config):
        # This is a public API client. Wellcome rejects non-browser TLS
        # requests that claim to originate from Chrome.
        self.user_agent = "ArchiveBox (+https://github.com/ArchiveBox/ArchiveBox)"
        self.timeout = config.IIIF_TIMEOUT
        # MuPDF retains compressed image streams until the assembled PDF
        # closes. Leave headroom for the decoder and page text.
        self.remaining = (config.MEMORY_LIMIT or 2 * 1024**3) // 3

    def save(self, url, path, limit=16 * 1024**2):
        # The manifest controls every asset, including cross-institutional
        # links. Pin the validated public address at each redirect while
        # retaining the original TLS name. Never forward viewer credentials.
        for _ in range(5):
            parts = urlsplit(url)
            if (
                parts.scheme not in ("https", "http")
                or not parts.hostname
                or parts.username is not None
                or parts.port not in (None, 80, 443)
            ):
                raise ValueError("Invalid IIIF resource URL")
            host = parts.hostname
            address = ip_address(socket.gethostbyname(host))
            if not address.is_global or address.is_multicast:
                raise ValueError("IIIF resource requires a public address")
            pool = (
                urllib3.HTTPSConnectionPool(
                    str(address),
                    server_hostname=host,
                    port=parts.port,
                    timeout=self.timeout,
                )
                if parts.scheme == "https"
                else urllib3.HTTPConnectionPool(
                    str(address),
                    port=parts.port,
                    timeout=self.timeout,
                )
            )
            request = build_request(
                url,
                headers={"User-Agent": self.user_agent, "Host": parts.netloc},
            )
            with (
                pool,
                pool.urlopen(
                    "GET",
                    request.selector,
                    headers=request.headers,
                    retries=False,
                    redirect=False,
                    preload_content=False,
                ) as response,
            ):
                if location := response.get_redirect_location():
                    url = urljoin(url, location)
                    continue
                if response.status != 200:
                    raise ValueError(f"HTTP {response.status} for {host}")
                with path.open("wb") as stream:
                    for block in response.stream(65536):
                        self.remaining -= len(block)
                        limit -= len(block)
                        if min(limit, self.remaining) < 0:
                            raise ValueError("IIIF download exceeds size limit")
                        stream.write(block)
                return
        raise ValueError("Too many IIIF redirects")


def image_url(canvas):
    if "images" in canvas:
        paintings = objects(canvas["images"])
    else:
        paintings = (
            anno
            for page in objects(canvas.get("items"))
            for anno in objects(page.get("items"))
            if anno.get("motivation") == "painting"
        )
    for annotation in paintings:
        for image in objects(annotation.get("body") or annotation.get("resource")):
            if image.get("type") == "Choice":
                image = next(objects(image.get("items")), {})
            if (image.get("type") or image.get("@type")) not in (
                "Image",
                "dctypes:Image",
            ) and not str(image.get("format")).startswith("image/"):
                continue
            # Manifests commonly point the body at a reduced viewer image.
            # Level 0 services only guarantee explicitly listed sizes.
            for service in objects(image.get("service")):
                profile = str(service.get("profile", ""))
                base = identifier(service)
                if base and ("level1" in profile or "level2" in profile):
                    version = service.get("type") or service.get("@type")
                    size = (
                        "max"
                        if version == "ImageService3" or "/image/3/" in profile
                        else "full"
                    )
                    return f"{base.rstrip('/')}/full/{size}/0/default.jpg"
            if identifier(image):
                return identifier(image)


def ocr_lines(path):
    """Normalize the source ALTO line boxes to the image's coordinate system."""
    root = ElementTree.parse(path)
    for page in root.iterfind(".//{*}Page"):
        width, height = float(page.attrib["WIDTH"]), float(page.attrib["HEIGHT"])
        for line in page.iterfind(".//{*}TextLine"):
            value = " ".join(
                s.get("CONTENT", "") for s in line.iterfind(".//{*}String")
            )
            x, y, w, h = (
                float(line.attrib[key]) for key in ("HPOS", "VPOS", "WIDTH", "HEIGHT")
            )
            yield value, (x / width, y / height, w / width, h / height)


def annotations(download, canvas, stem, entry):
    """Keep the source annotation lists even when they contain non-text notes."""
    sources = canvas.get("annotations") or canvas.get("otherContent")
    for index, source in enumerate(objects(sources), 1):
        try:
            if not ("items" in source or "resources" in source):
                path = Path(f"{stem}-annotations-{index}.json")
                download.save(identifier(source), path)
                source = json.loads(path.read_bytes())
                if not isinstance(source, dict):
                    raise ValueError("Invalid annotation list")
                entry.setdefault("annotations", []).append(path.name)
            for annotation in objects(source.get("items") or source.get("resources")):
                for body in objects(
                    annotation.get("body") or annotation.get("resource"),
                ):
                    text = body.get("value") or body.get("chars")
                    if not isinstance(text, str) or not text:
                        continue
                    target = annotation.get("target") or annotation.get("on")
                    match = re.search(
                        r"#xywh=(?:pixel:)?(\d+),(\d+),(\d+),(\d+)",
                        str(target),
                    )
                    box = None
                    if match and canvas.get("width") and canvas.get("height"):
                        x, y, w, h = map(int, match.groups())
                        box = (
                            x / canvas["width"],
                            y / canvas["height"],
                            w / canvas["width"],
                            h / canvas["height"],
                        )
                    yield text, box
        except (ValueError, OSError, TypeError, urllib3.exceptions.HTTPError) as error:
            print(f"{stem} annotations: {error}", file=sys.stderr)


def text_layer(download, canvas, stem, entry, page):
    lines = list(annotations(download, canvas, stem, entry))
    for source in objects(canvas.get("seeAlso")):
        profile = str(source.get("profile", "")).lower()
        if "alto" not in profile and source.get("format") != "text/plain":
            continue
        try:
            path = Path(stem + (".xml" if "alto" in profile else "-source.txt"))
            download.save(identifier(source), path)
            data = (
                list(ocr_lines(path))
                if path.suffix == ".xml"
                else [(path.read_text(), None)]
            )
            entry["ocr"] = path.name
            # ALTO and annotation lists can describe exactly the same text.
            # One invisible text layer avoids duplicate search hits.
            if data:
                lines = data
                break
        except (
            ValueError,
            OSError,
            TypeError,
            KeyError,
            ZeroDivisionError,
            ElementTree.ParseError,
            urllib3.exceptions.HTTPError,
        ) as error:
            print(f"{stem} OCR: {error}", file=sys.stderr)
    if not lines:
        return
    entry["text"] = stem + ".txt"
    writer = pymupdf.TextWriter(page.rect)
    font = pymupdf.Font("helv")
    with Path(entry["text"]).open("w", encoding="utf-8") as text:
        for index, (value, box) in enumerate(lines):
            text.write(value + "\n")
            x, y, w, h = box or (0, index / len(lines), 1, 1 / len(lines))
            if not value or not (0 <= x < 1 and 0 <= y < 1 and w > 0 and h > 0):
                continue
            size = min(
                h * page.rect.height * 0.8,
                w * page.rect.width / max(font.text_length(value, fontsize=1), 0.1),
            )
            writer.append(
                (x * page.rect.width, y * page.rect.height + size),
                value,
                font=font,
                fontsize=size,
            )
    writer.write_text(page, render_mode=3)


@click.command()
@click.option("--url", required=True)
def main(url):
    config = load_config(hydrate_binaries=False, hydrate_user_agent=False)
    download = Download(config)
    manifest = Path("manifest.json")
    download.save(url, manifest, 32 * 1024**2)
    with manifest.open("rb") as stream:
        data = json.load(stream)
    if not isinstance(data, dict) or (data.get("type") or data.get("@type")) not in (
        "Manifest",
        "sc:Manifest",
    ):
        return
    # Presentation 2 can offer alternative sequences. The first is the
    # default order, concatenating them would duplicate the scans.
    sequence = next(objects(data.get("sequences")), {})
    canvases = data.get("items") or sequence.get("canvases")
    with (
        pymupdf.open() as pdf,
        Path("pages.ldjson").open("w", encoding="utf-8") as pages,
    ):
        toc = []
        for canvas in objects(canvases):
            source = image_url(canvas)
            if not source:
                continue
            position = len(toc) + 1
            stem = f"page-{position:05}"
            image = Path(stem + ".jpg")
            download.save(source, image, 128 * 1024**2)
            with image.open("rb") as stream:
                prefix = stream.read(8)
            if prefix == b"\x89PNG\r\n\x1a\n":
                image = image.rename(stem + ".png")
            elif not prefix.startswith(b"\xff\xd8\xff"):
                raise ValueError(f"Invalid JPEG or PNG on page {position}")
            width, height = imagesize.get(str(image))
            if min(width, height) < 1 or width * height > 200_000_000:
                raise ValueError(f"Invalid dimensions on page {position}")
            scale = 842 / max(width, height)
            page = pdf.new_page(width=scale * width, height=scale * height)
            page.insert_image(page.rect, filename=str(image))
            if position == 1:
                page.get_pixmap(matrix=pymupdf.Matrix(0.5, 0.5)).save("preview.jpg")
            title = label(canvas)
            if title in {"", "-"}:
                title = f"Page {position}"
            toc.append([1, title, position])
            entry = {
                "id": identifier(canvas),
                "position": position,
                "label": title,
                "url": source,
                "image": image.name,
            }
            text_layer(download, canvas, stem, entry, page)
            pages.write(json.dumps(entry, ensure_ascii=False) + "\n")
        if toc:
            pdf.set_metadata({"title": label(data), "subject": url})
            pdf.set_toc(toc)
            pdf.save("output.pdf", deflate=True)


if __name__ == "__main__":
    main()
