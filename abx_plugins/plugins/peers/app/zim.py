# /// script
# dependencies = ["libzim==4.1.0"]
# ///
"""Write a searchable Kiwix book from a public Snapshot JSONL export."""

import json
import sys
from datetime import date
from html import escape
from pathlib import Path

# libzim is provided by the script environment, isolated from Django.
from libzim.reader import Archive  # ty: ignore[import-not-found]  # pyright: ignore[reportMissingImports]
from libzim.writer import Creator, Hint, Item, StringProvider  # ty: ignore[import-not-found]  # pyright: ignore[reportMissingImports]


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
        # Captured markup could execute under the Kiwix server origin.
        # The book contains only the escaped metadata selected for sharing.
        title = escape(self.get_title())
        url = escape(self.record["url"])
        tags = escape(", ".join(self.record["tags"]))
        date = escape(self.record["bookmarked_at"][:10])
        return StringProvider(
            f'<!doctype html><meta charset="utf-8"><title>{title}</title>'
            f'<h1>{title}</h1><a href="{url}">{url}</a><p>{date} · {tags}</p>'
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
