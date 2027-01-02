#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Validate local downloads before publishing them. Never extract ZIP paths."""

import json
import posixpath
import sys
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from abx_plugins.plugins.base.filesystem import resolve_contained_file
from abx_plugins.plugins.base.utils import write_text_atomic

FORMATS = {
    "epub": "application/epub+zip",
    "azw3": "application/vnd.amazon.ebook",
    "azw": "application/vnd.amazon.ebook",
    "mobi": "application/x-mobipocket-ebook",
    "fb2": "application/x-fictionbook+xml",
    "fbz": "application/x-zip-compressed-fb2",
    "cbz": "application/vnd.comicbook+zip",
    "pdf": "application/pdf",
}


def save_cover(record, name, data):
    # Never publish arbitrary HTML or scripted SVG from a book as artwork.
    for signature, extension in [
        (b"\xff\xd8\xff", "jpg"),
        (b"\x89PNG\r\n\x1a\n", "png"),
        (b"RIFF", "webp"),
    ]:
        if data.startswith(signature) and (
            extension != "webp" or data[8:12] == b"WEBP"
        ):
            record["image"] = f"{name}.cover.{extension}"
            Path(record["image"]).write_bytes(data)
            return


def kindle_metadata(path, record, name):
    # Palm databases store a short, often truncated label. The MOBI header
    # points to the full title and EXTH records for authors and cover art.
    with path.open("rb") as stream:
        header = stream.read(78)
        count = int.from_bytes(header[76:78])
        if header[60:68] not in (b"BOOKMOBI", b"TEXtREAd") or not count:
            raise ValueError("Invalid Kindle book")
        directory = stream.read(count * 8)
        offsets = [
            int.from_bytes(directory[i : i + 4]) for i in range(0, len(directory), 8)
        ]
        offsets.append(path.stat().st_size)

        def read(index, limit):
            if (
                not 0 <= index < len(offsets) - 1
                or not 0 < offsets[index + 1] - offsets[index] <= limit
            ):
                raise ValueError("Invalid book record")
            stream.seek(offsets[index])
            return stream.read(offsets[index + 1] - offsets[index])

        first = read(0, 2 << 20)

        def number(pos):
            return int.from_bytes(first[pos : pos + 4])

        record["name"] = (
            header[:32].split(b"\0")[0].decode(errors="replace").replace("_", " ")
            or record["name"]
        )
        if first[16:20] != b"MOBI":
            return
        encoding = "cp1252" if number(28) == 1252 else "utf-8"
        start = number(84)
        if (
            title := first[start : start + number(88)]
            .decode(encoding, errors="replace")
            .strip()
        ):
            record["name"] = title
        pos = 16 + number(20)
        if first[pos : pos + 4] != b"EXTH":
            return
        total = number(pos + 8)
        pos += 12
        for _ in range(total):
            kind, length = number(pos), number(pos + 4)
            if length < 8 or pos + length > len(first):
                break
            if kind == 100:
                author = first[pos + 8 : pos + length].decode(
                    encoding,
                    errors="replace",
                )
                record.setdefault("author", []).append(
                    {"@type": "Person", "name": author},
                )
            elif kind == 201 and length == 12:
                index = number(108) + number(pos + 8)
                if index < count and 0 < offsets[index + 1] - offsets[index] <= 8 << 20:
                    save_cover(record, name, read(index, 8 << 20))
            pos += length


def read_member(archive, key, limit=2 << 20):
    # Even metadata and cover entries in an untrusted ZIP can expand to GBs.
    if archive.getinfo(key).file_size > limit:
        raise ValueError("Book metadata exceeds size limit")
    return archive.read(key)


def describe(path, kind, name):
    record: dict[str, object] = {
        "@context": "https://schema.org",
        "@type": "Book",
        "name": Path(name).stem,
        "encodingFormat": FORMATS[kind],
    }
    cover = None
    if kind in {"epub", "cbz", "fbz"}:
        with ZipFile(path) as archive:
            if kind == "epub":
                root = ET.fromstring(read_member(archive, "META-INF/container.xml"))
                package = root.find(".//{*}rootfile")
                if package is None:
                    raise ValueError("No EPUB package")
                key = package.attrib["full-path"]
                opf = ET.fromstring(read_member(archive, key))
                metadata = opf.find("{*}metadata")
                if metadata is None or opf.find("{*}spine") is None:
                    raise ValueError("Invalid EPUB package")
                for tag, prop in (
                    ("title", "name"),
                    ("language", "inLanguage"),
                    ("identifier", "identifier"),
                    ("date", "datePublished"),
                ):
                    if value := metadata.findtext("{*}" + tag):
                        record[prop] = value.strip()
                record["author"] = [
                    {"@type": "Person", "name": a.text.strip()}
                    for a in metadata.findall("{*}creator")
                    if a.text
                ]
                legacy = metadata.find('{*}meta[@name="cover"]')
                image_id = legacy.get("content") if legacy is not None else None
                for item in opf.findall("{*}manifest/{*}item"):
                    if "cover-image" in item.get("properties", "").split() or (
                        image_id and item.get("id") == image_id
                    ):
                        cover = posixpath.normpath(
                            posixpath.join(
                                posixpath.dirname(key),
                                unquote(item.get("href", "")),
                            ),
                        )
                        break
            elif kind == "cbz":
                cover = next(
                    (
                        n
                        for n in sorted(archive.namelist())
                        if n.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
                    ),
                    None,
                )
                if not cover:
                    raise ValueError("No comic pages")
            elif not any(n.lower().endswith(".fb2") for n in archive.namelist()):
                raise ValueError("No FictionBook document")
            if (
                cover
                and cover in archive.namelist()
                and archive.getinfo(cover).file_size <= 8 << 20
            ):
                data = read_member(archive, cover, 8 << 20)
                save_cover(record, name, data)
    elif kind in ("azw", "azw3", "mobi"):
        kindle_metadata(path, record, name)
    else:
        with path.open("rb") as file:
            header = file.read(4096)
        if kind == "fb2" and b"<FictionBook" not in header:
            raise ValueError("Invalid FictionBook")
        elif kind == "pdf" and not header.startswith(b"%PDF-"):
            raise ValueError("Invalid PDF")
    return record


def main():
    root = Path.cwd().parent
    books = []
    editions = {}
    for item in json.load(sys.stdin):
        try:
            name = item["name"]
            with resolve_contained_file(root, item["path"]) as (source, _):
                record = describe(source, item["kind"], Path(name).name)
            if not name.startswith("../"):
                (root / item["path"]).replace(name)
            # Only reuse descriptive metadata from an independently validated
            # edition. ISBNs and publication dates can differ across formats.
            if edition := editions.get(item.get("edition")):
                for key in ("name", "author", "image", "inLanguage"):
                    if key in edition:
                        record[key] = edition[key]
            editions[name] = record
            books.append(dict(record, contentUrl=name, url=item["url"]))
        except (
            OSError,
            ValueError,
            KeyError,
            BadZipFile,
            ET.ParseError,
            RuntimeError,
        ) as exc:
            print(f"{item.get('name', 'ebook')}: {exc}", file=sys.stderr)
    if books:
        # The text index consumes plain text; do not make search parse the
        # acquisition URLs or structured records to find a title or author.
        write_text_atomic(
            Path("books.txt"),
            "".join(
                book["name"]
                + "\n"
                + "".join(author["name"] + "\n" for author in book.get("author", []))
                for book in books
            ),
        )
        write_text_atomic(
            Path("books.ldjson"),
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in books),
        )
    print(json.dumps(books))


if __name__ == "__main__":
    main()
