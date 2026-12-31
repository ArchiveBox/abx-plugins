"""Bookmark records shared by import hooks and upload previews."""

import csv
import io
import json
from datetime import datetime, timezone
from html import unescape

from abx_plugins.plugins.base.url_cleaning import sanitize_extracted_url

PLUGIN_NAME = "parse_jsonl_urls"


def parse_bookmarked_at(
    link: dict,
    *,
    pocket_timestamp: int | str | None = None,
) -> str | None:
    """Parse timestamp from various JSON formats, return ISO 8601."""

    def json_date(s: str) -> datetime:
        # Try ISO 8601 format
        return datetime.fromisoformat(s.split(",", 1)[0])

    def to_iso(dt: datetime) -> str:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()

    try:
        if link.get("bookmarked_at"):
            # Already in our format, pass through
            return link["bookmarked_at"]
        elif pocket_timestamp:
            # Both Pocket exports store the saved date in Unix seconds.
            return datetime.fromtimestamp(
                int(pocket_timestamp),
                tz=timezone.utc,
            ).isoformat()
        elif link.get("timestamp"):
            # Chrome/Firefox histories use microseconds
            return to_iso(
                datetime.fromtimestamp(link["timestamp"] / 1000000, tz=timezone.utc),
            )
        elif link.get("time"):
            return to_iso(json_date(link["time"]))
        elif link.get("Creation date"):
            return to_iso(datetime.strptime(link["Creation date"], "%d/%m/%Y %H:%M:%S"))
        elif link.get("created_at"):
            return to_iso(json_date(link["created_at"]))
        elif link.get("created"):
            return to_iso(json_date(link["created"]))
        elif link.get("date"):
            return to_iso(json_date(link["date"]))
        elif link.get("bookmarked"):
            return to_iso(json_date(link["bookmarked"]))
        elif link.get("saved"):
            return to_iso(json_date(link["saved"]))
    except (ValueError, TypeError, KeyError, OverflowError, OSError):
        pass

    return None


def json_object_to_entry(link: dict) -> dict | None:
    """Convert a JSON bookmark object to a URL entry."""
    # Parse URL (try various field names)
    url = (
        link.get("href") or link.get("url") or link.get("URL") or link.get("given_url")
    )
    if not isinstance(url, str) or not url:
        return None
    archivebox_record = link.get("type") == "Snapshot" and bool(
        link.get("schema_version"),
    )
    cleaned_url = url if archivebox_record else sanitize_extracted_url(url)
    if not cleaned_url:
        return None

    entry = {
        "type": "Snapshot",
        "url": cleaned_url,
        "plugin": PLUGIN_NAME,
    }

    # Parse title
    title = link.get("title") or link.get("Title")
    if isinstance(title, str) and title:
        title = title.strip()
    elif isinstance(link.get("description"), str) and link["description"]:
        title = link["description"].replace(" — Readability", "").strip()
    elif isinstance(link.get("name"), str) and link["name"]:
        title = link["name"].strip()
    if isinstance(title, str) and title:
        entry["title"] = title if archivebox_record else unescape(title)

    pocket_timestamp = None
    tags = link.get("tags") or ""
    if isinstance(link.get("savedId"), str) and "isFavorite" in link:
        pocket_timestamp = link.get("_createdAt")
        tag_names = []
        if isinstance(tags, list):
            tag_names = [
                tag["name"]
                for tag in tags
                if isinstance(tag, dict)
                and isinstance(tag.get("name"), str)
                and tag["name"]
            ]
        if link["isFavorite"] is True:
            tag_names.append("⭐️")
        tags = ",".join(dict.fromkeys(tag_names))
    elif {"title", "url", "time_added", "tags", "status"}.issubset(link) and isinstance(
        tags,
        str,
    ):
        pocket_timestamp = link.get("time_added")
        tags = tags.replace("|", ",")
    elif "Creation date" in link and "URL" in link:
        # Wallabag separates columns with semicolons and tags with commas.
        # Spaces inside a single label are part of the tag.
        tags = ",".join(t.strip() for t in (link.get("Tags") or "").split(","))
    elif isinstance(tags, list) or "is_fav" in link or "is_starred" in link:
        # Exports have string labels, while API entries carry tag objects.
        labels = []
        for tag in tags if isinstance(tags, list) else str(tags).split(","):
            label = tag.get("label") if isinstance(tag, dict) else tag
            if isinstance(label, str) and label.strip():
                labels.append(label.strip())
        if link.get("is_starred", link.get("is_fav")) in (True, "1"):
            labels.append("⭐️")
        tags = ",".join(dict.fromkeys(labels))
    elif not archivebox_record and isinstance(tags, str) and "," not in tags and tags:
        # If no comma, assume space-separated
        tags = tags.replace(" ", ",")
    if isinstance(tags, str) and tags:
        entry["tags"] = tags if archivebox_record else unescape(tags)
    bookmarked_at = parse_bookmarked_at(link, pocket_timestamp=pocket_timestamp)
    if bookmarked_at:
        entry["bookmarked_at"] = bookmarked_at

    return entry


def iter_bookmarks(content: str):
    for record in iter_json_records(content):
        if isinstance(record, dict) and (entry := json_object_to_entry(record)):
            yield entry


def iter_json_records(content: str):
    """Accept a JSON document or one bookmark object per JSONL line."""
    if bookmark_input_format(content) == "csv":
        text = content.lstrip("\ufeff")
        if text.startswith(("Title;URL;", '"Title";"URL";')):
            # A whole article occupies one quoted field. Sniffing a sample
            # cut inside HTML can pick a comma from the article as delimiter.
            if len(text) > csv.field_size_limit():
                csv.field_size_limit(len(text))
            yield from csv.DictReader(io.StringIO(text), delimiter=";")
            return
        try:
            dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        yield from csv.DictReader(io.StringIO(text), dialect=dialect)
        return
    content = content.lstrip("\ufeff")
    try:
        document = json.loads(content)
    except json.JSONDecodeError:
        for line in content.split("\n"):
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue
    else:
        if isinstance(document, dict) and isinstance(document.get("_embedded"), dict):
            items = document["_embedded"].get("items")
            if isinstance(items, list):
                yield from items
                return
        yield from document if isinstance(document, list) else [document]


def bookmark_input_format(content: str, *, strict: bool = False) -> str | None:
    """Recognize structured bookmark inputs without scanning URL text as CSV."""
    text = content.lstrip("\ufeff \t\r\n")
    if text.startswith(("{", "[")):
        # A complete bookmark export owns its URL fields. Ambiguous text
        # (including Markdown links and loose JSON lines) still needs the
        # other parsers when ArchiveBox auto-selects the input format.
        if strict:
            try:
                doc = json.loads(text)
            except json.JSONDecodeError:
                return None
            if isinstance(doc, dict) and isinstance(doc.get("_embedded"), dict):
                doc = doc["_embedded"].get("items")
            records = doc if isinstance(doc, list) else [doc]
            if not any(
                isinstance(row, dict) and ("is_archived" in row or "is_fav" in row)
                for row in records
            ):
                return None
        return "json"
    if (
        text.startswith(("Title;URL;", '"Title";"URL";'))
        and "Creation date" in text.partition("\n")[0]
    ):
        return "csv"
    if strict:
        return None
    header = next(csv.reader(io.StringIO(text[:8192])), [])
    if "url" in header and any(
        field in header for field in ("title", "bookmarked_at", "tags")
    ):
        return "csv"
    return None
