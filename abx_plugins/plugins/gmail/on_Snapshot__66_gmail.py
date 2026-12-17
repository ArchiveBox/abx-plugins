#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///
"""Save open Gmail conversations and downloaded .eml messages with headers and attachment names."""

import json
import re
from email import policy
from email.parser import BytesParser
from importlib import import_module
from pathlib import Path
from urllib.parse import urlsplit

import rich_click as click

from abx_plugins.plugins.base.filesystem import resolve_contained_file
from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    load_config,
    read_article_html,
    write_text_atomic,
)


def body_text(markup):
    body = import_module("bs4").BeautifulSoup(markup, "html.parser")
    for element in body.select("script,style,template,[hidden]"):
        element.decompose()
    return body.get_text("\n", strip=True)


def exported_message(path):
    mail = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
    body = mail.get_body(preferencelist=("plain", "html"))
    if body is None or not mail["From"]:
        return None
    content = body.get_content()
    return {
        "subject": str(mail.get("Subject", "")),
        "messages": [
            {
                "sender": str(mail["From"]),
                "to": str(mail.get("To", "")),
                "date": str(mail.get("Date", "")),
                "text": body_text(content)
                if body.get_content_subtype() == "html"
                else content.strip(),
                "attachments": [
                    part.get_filename()
                    for part in mail.iter_attachments()
                    if part.get_filename()
                ],
            },
        ],
    }


def conversation(source):
    page = import_module("bs4").BeautifulSoup(
        read_article_html(str(source))[0], "html.parser"
    )
    # Limit extraction to expanded messages. Inbox rows, drafts and sidebars
    # can belong to other conversations and must never enter this output.
    subject = page.select_one('[role="main"] h2.hP')
    if not subject:
        return None
    messages = []
    for row in page.select('[role="main"] [data-message-id]'):
        sender = row.select_one(".gD[email]")
        body = row.select_one(".a3s")
        if not sender or not body or row.find_parent(attrs={"aria-hidden": "true"}):
            continue
        date = row.select_one(".g3")
        messages.append(
            {
                "sender": sender.get("name") or sender["email"],
                "address": sender["email"],
                "date": date.get("title", date.text) if date else "",
                "to": ", ".join(e["email"] for e in row.select(".g2[email]")),
                "text": body_text(str(body)),
                "attachments": [a.get_text(strip=True) for a in row.select(".aV3")],
            },
        )
    return (
        {"subject": subject.get_text(strip=True), "messages": messages}
        if messages
        else None
    )


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True)
def main(url: str):
    config = load_config()
    if not config.GMAIL_ENABLED:
        return emit_archive_result_record("skipped", "GMAIL_ENABLED=False")
    root = Path(config.SNAP_DIR or ".").resolve()
    target = urlsplit(url)
    output = root / "gmail"
    source = root / "dom/output.html"
    data = None
    if target.path.lower().endswith(".eml"):
        # GitHub and other mail archives serve EML as text/plain. Match only
        # this navigation's saved document, never an incidental attachment.
        responses = root / "responses"
        index = responses / "index.jsonl"
        if index.is_file():
            with index.open("rb") as lines:
                for line in lines:
                    try:
                        item = json.loads(line)
                        if (
                            not isinstance(item, dict)
                            or item.get("url") != url
                            or item.get("method") != "GET"
                            or item.get("resourceType") != "document"
                            or item.get("status") != 200
                        ):
                            continue
                        with resolve_contained_file(responses, item["path"]) as (
                            path,
                            info,
                        ):
                            if info.st_size <= 32 * 1024 * 1024:
                                data = exported_message(path)
                    except (KeyError, ValueError, TypeError, OSError):
                        continue
        if data is None:
            files = list((root / "staticfile").glob("*.eml"))
            if (
                len(files) == 1
                and not files[0].is_symlink()
                and files[0].stat().st_size <= 32 * 1024 * 1024
            ):
                data = exported_message(files[0])
    elif (
        target.hostname == "mail.google.com"
        and source.is_file()
        and re.search(r"/[a-zA-Z0-9_-]{14,}$", target.fragment)
    ):
        data = conversation(source)
    if not data:
        return emit_archive_result_record(
            "noresults",
            "No open Gmail message or saved email",
        )
    output.mkdir(parents=True, exist_ok=True)
    write_text_atomic(
        output / "gmail.json",
        json.dumps(data, ensure_ascii=False, indent=2),
    )
    emit_archive_result_record("succeeded", "gmail.json")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        emit_archive_result_record("failed", str(error))
        raise
