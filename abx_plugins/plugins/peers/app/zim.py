# /// script
# dependencies = ["libzim==4.1.0", "nh3==0.3.8", "lxml==6.2.1"]
# ///
"""Write a searchable Kiwix book from a public Snapshot JSONL export."""

import json
import sys
from datetime import date
from html import escape
from pathlib import Path

# libzim is provided by the script environment, isolated from Django.
import nh3  # ty: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
from lxml import html as document
from libzim.reader import Archive  # ty: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
from libzim.writer import Creator, Hint, Item, StringProvider  # ty: ignore[import-not-found]  # pyright: ignore[reportMissingImports]


def offline_page(path):
    # Site navigation, hidden controls and page scripts lose their original
    # behavior offline. Prefer the main document over that surrounding UI.
    tree = document.parse(str(path), parser=document.HTMLParser(no_network=True))
    articles = tree.xpath("//article[.//h1]")
    main = articles if len(articles) == 1 else tree.xpath("//main")
    content = main[0] if len(main) == 1 else tree.find("body")
    if content is None:
        return ""
    for hidden in content.xpath(
        './/*[@hidden or @aria-hidden="true" or @class="screen-reader-text"]',
    ):
        hidden.drop_tree()
    html = document.tostring(content, encoding="unicode", with_tail=False)

    # All books share the Kiwix origin. Keep readable markup and embedded
    # images, but never run captured scripts or request remote resources.
    def attribute(tag, name, value):
        if tag == "img" and name == "src":
            return value if value.startswith("data:image/") else None
        if name == "href" and not value.startswith(("http://", "https://", "#")):
            return None
        return value

    return nh3.clean(
        html,
        attribute_filter=attribute,
        url_schemes={"https", "http", "data"},
        clean_content_tags={"script", "style", "iframe", "template", "noscript"},
    )


class Page(Item):
    def __init__(self, number, record):
        super().__init__()
        self.path = str(number)
        self.record = record

    def get_path(self):
        return self.path

    def get_title(self):
        return self.record["title"] or self.record["url"]

    def get_mimetype(self):
        return "text/html"

    def get_hints(self):
        return {Hint.FRONT_ARTICLE: True}

    def get_contentprovider(self):
        title = escape(self.get_title())
        url = escape(self.record["url"])
        tags = escape(", ".join(self.record["tags"]))
        date = escape(self.record["bookmarked_at"][:10])
        page = ""
        if files := self.record.get("files"):
            source, size, modified = next(iter(files.values()))
            path = Path(source)
            stat = path.stat()
            if path.resolve() != path or (stat.st_size, stat.st_mtime_ns) != (
                size,
                modified,
            ):
                raise ValueError("Archived page changed.")
            page = offline_page(path)
        return StringProvider(
            f'<!doctype html><meta charset="utf-8"><title>{title}</title>'
            """<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">"""
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            "<style>body{max-width:48rem;margin:auto;padding:1.2rem;font:1.1rem/1.6 system-ui;overflow-wrap:anywhere}"
            "h1,h2,h3{line-height:1.18}img{max-width:100%;height:auto}pre,table{overflow:auto;display:block}a{color:#24649c}"
            "header{border-bottom:1px solid #bbb;margin-bottom:1rem;padding-bottom:1rem;font-size:.9rem}</style>"
            f'<header><a href="{url}">{url}</a><br>{date} · {tags}</header>'
            + (page or f"<h1>{title}</h1>"),
        )


if __name__ == "__main__":
    path = Path(sys.argv[2])
    with Creator(path).config_indexing(True, "eng") as book:
        for key, value in dict(
            Title="ArchiveBox",
            Language="eng",
            Creator="ArchiveBox",
            Publisher="ArchiveBox",
            Name="archivebox",
            Date=date.today().isoformat(),
            Description="Shared snapshots",
        ).items():
            book.add_metadata(key, value)
        book.set_mainpath("1")
        with Path(sys.argv[1]).open() as records:
            for number, line in enumerate(records, 1):
                book.add_item(Page(number, json.loads(line)))

    # kiwix-serve --monitorLibrary watches the OPDS library, not individual
    # ZIM files. A new UUID tells it to reopen the atomically replaced book.
    archive = Archive(path)
    Path(sys.argv[3]).write_text(f"""<feed xmlns="http://www.w3.org/2005/Atom">
    <entry>
      <id>urn:uuid:{archive.uuid}</id>
      <title>ArchiveBox</title>
      <updated>{date.today().isoformat()}T00:00:00Z</updated>
      <summary>Shared snapshots</summary>
      <language>eng</language>
      <name>archivebox</name>
      <tags>_ftindex:yes</tags>
      <articleCount>{archive.article_count}</articleCount>
      <author><name>ArchiveBox</name></author>
      <publisher><name>ArchiveBox</name></publisher>
      <link rel="http://opds-spec.org/acquisition/open-access" href="archivebox.zim"
            type="application/x-zim" length="{path.stat().st_size}"/>
    </entry>
</feed>""")
