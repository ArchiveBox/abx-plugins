"""Render the same local reader in file previews and portable exports."""

from html import escape
from pathlib import Path
from string import Template


def render_file_preview(filename, output_path, *, static_base):
    template = Path(__file__).parent / "templates/previewers/ebook.html"
    return Template(template.read_text(encoding="utf-8")).substitute(
        title=escape(filename),
        icon=(template.parent.parent / "icon.html").read_text(encoding="utf-8"),
        output_path=escape(output_path),
        reader=escape(f"{static_base.rstrip('/')}/ebooks/reader.js"),
    )
