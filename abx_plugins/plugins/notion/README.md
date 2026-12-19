# Notion

Saves the rendered public Notion page as `files/public-page.html` using the
existing Chrome session. `downloads.json` records the title, file sizes, and
SHA256 hashes. When selected, the existing Defuddle hook independently consumes
the saved HTML and writes Markdown to `defuddle/content.md`.

After attaching to Chrome, the hook recognizes document URLs by their page ID,
or a published `notion.site` subdomain root with the actual page-content marker.
Ordinary Notion product, help, pricing, and home pages return `noresults`.

These are saved public-page artifacts, not Notion's native workspace export.
For virtualized pages, the hook walks the page's real scroll container and retains
rendered sections in document order, then restores its original scroll position.
It removes virtual scroll spacers from the saved HTML and fails if the collected
section indexes have gaps. This uses public rendered HTML, not private page data.
The current public page is captured; linked subpages, hidden toggle content,
database views not loaded in the browser, and remote media are not recursively
downloaded. No private API, account creation, or untested authenticated export
branch is used.

Configure `NOTION_ENABLED` (default true) and `NOTION_TIMEOUT` (seconds, default
120, with `TIMEOUT` fallback). Disabled capture returns `skipped`; unrelated
pages return `noresults` after attachment. Recognized-page navigation, content
capture errors remain `failed`.

The public fixture is Notion's own
[Cookie Tables](https://notion.notion.site/Notion-Cookie-Tables-c38abeb47f8e420a94ade9ac053d90fd).
Its anonymous More actions menu has no Export control. The live test checks real
headings, links, and cookie-table rows in both saved formats.

```console
uv run pytest abx_plugins/plugins/notion/tests/test_notion.py -q
```

The saved HTML preserves the public page's four tables. The saved Markdown also
contains the headings, links and table rows, but ArchiveBox's Markdown renderer
displays its pipe rows as paragraphs. The HTML output preserves the table layout.

Real public capture replayed through ArchiveBox's normal file browser:

![notion real capture replay](https://archivebox.io/screenshots/snapshot-view-notion-desktop.png)

[Tablet](https://archivebox.io/screenshots/snapshot-view-notion-tablet.png) · [Mobile](https://archivebox.io/screenshots/snapshot-view-notion-mobile.png).

ArchiveBox defaults to the saved HTML preview, preserving the table layout. Download retrieves the saved HTML; converted Markdown is available in the Defuddle output. Nested collections or duplicate formats use the file explorer.

[Live scheduled screenshot gallery](https://archivebox.io/screenshots/#snapshot-view-notion).
