"""Source and Markdown views over decoded snapshot text."""

import html
import re
from pathlib import Path

MARKDOWN_INLINE_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+(?:\([^)]*\)[^)\s]*)*)\)")
HTML_TAG_RE = re.compile(r"<[A-Za-z][^>]*>")
HTML_BODY_RE = re.compile(r"<body[^>]*>(.*)</body>", flags=re.IGNORECASE | re.DOTALL)
HTML_DOCUMENT_RE = re.compile(
    r"^\s*(?:<!doctype\s+html\b|<html(?:\s|>))",
    flags=re.IGNORECASE,
)


def _extract_markdown_candidate(text: str) -> str:
    # Keep the document markers that _looks_like_markdown uses to reject HTML.
    # Stripping its body first both defeated that guard and scanned large saved
    # pages (including embedded assets) for Markdown on every replay request.
    # HTML permits omitted head/body/end tags, including SingleFile's output.
    if HTML_DOCUMENT_RE.match(text):
        return text
    candidate = text
    body_match = HTML_BODY_RE.search(candidate)
    if body_match:
        candidate = body_match.group(1)
    candidate = re.sub(r"^\s*<p[^>]*>", "", candidate, flags=re.IGNORECASE)
    candidate = re.sub(r"</p>\s*$", "", candidate, flags=re.IGNORECASE)
    return candidate.strip()


def _looks_like_markdown(text: str) -> bool:
    if HTML_DOCUMENT_RE.match(text):
        return False
    lower = text.lower()
    if "<html" in lower and "<head" in lower and "</body>" in lower:
        return False
    md_markers = 0
    md_markers += len(re.findall(r"^\s{0,3}#{1,6}\s+\S", text, flags=re.MULTILINE))
    md_markers += len(re.findall(r"^\s*[-*+]\s+\S", text, flags=re.MULTILINE))
    md_markers += len(re.findall(r"^\s*\d+\.\s+\S", text, flags=re.MULTILINE))
    md_markers += text.count("[TOC]")
    md_markers += len(MARKDOWN_INLINE_LINK_RE.findall(text))
    md_markers += text.count("\n---") + text.count("\n***")
    return md_markers >= 6


def markdown_preview(text: str, content_type: str):
    candidate = _extract_markdown_candidate(text)
    if content_type.startswith("text/markdown") or _looks_like_markdown(candidate):
        return render_markdown(candidate)
    return None


def render_text(
    text: str,
    title: str,
    *,
    download_url: str = "?raw=1",
    passive_preview: bool = False,
) -> str:
    from django.template.loader import render_to_string

    escaped_title = html.escape(title)
    escaped_text = html.escape(text)
    suffix = Path(title).suffix.lower()
    plain = suffix == ".txt"
    highlight = "" if plain else render_to_string("static/highlight.html")
    controls = ""
    if suffix in {".md", ".markdown", ".html", ".htm"}:
        controls = render_to_string(
            "static/preview_mode.html",
            {"standalone": True, "markdown": suffix in {".md", ".markdown"}},
        )
        icon = render_to_string("static/download_icon.html")
        controls += f'<a href="{html.escape(download_url)}" download="{escaped_title}" aria-label="Download" style="color:inherit;display:flex">{icon}</a>'
    body = f'<pre class="archivebox-text-preview">\n{escaped_text}</pre>'
    if passive_preview and controls:
        # One-domain replay blocks viewer JS as well as captured scripts.
        # Use normal links and keep the existing replay CSP on both documents.
        rendered = render_markdown(text) if suffix in {".md", ".markdown"} else text
        body = f'<iframe class="document-preview" sandbox="" title="{escaped_title}" srcdoc="{html.escape(rendered)}"></iframe>'
    return f"""<!doctype html>
<html lang="en" class="{"plain" if plain else ""}">
<head>
{render_to_string("core/typography.html")}
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{escaped_title}</title>
    <style>
        :root {{
            color-scheme: dark;
        }}
        html, body {{
            margin: 0;
            padding: 0;
            background: #111;
            color: #f3f3f3;
            font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
        }}
        html.plain, .plain body, .plain .archivebox-text-preview, .plain .archivebox-text-preview-header {{
            color-scheme: light;
            background: white;
            color: black;
        }}
        .archivebox-text-preview-header {{
            display: flex;
            align-items: center;
            gap: 12px;
            overflow-wrap: anywhere;
            position: sticky;
            top: 0;
            z-index: 1;
            padding: 10px 14px;
            font-family: var(--font-family-primary);
            font-size: 12px;
            line-height: 1.4;
            color: #bbb;
            background: rgba(17, 17, 17, 0.96);
            border-bottom: 1px solid rgba(255, 255, 255, 0.08);
            backdrop-filter: blur(8px);
        }}
        .archivebox-text-preview {{
            margin: 0;
            padding: 14px;
            white-space: pre-wrap;
            word-break: break-word;
            tab-size: 2;
            line-height: 1.45;
            font-size: 13px;
        }}
    </style>
</head>
<body>
    <div class="archivebox-text-preview-header"><span style="flex:1;min-width:0">{escaped_title}</span>{controls}</div>
    {body}
{highlight}
{render_to_string("includes/preview_height.html")}
</body>
</html>"""


def render_markdown(markdown_text: str) -> str:
    # Saved repository READMEs need the same table/code rendering in every install;
    # an optional dependency silently degraded them to a partial handwritten parser.
    from django.template.loader import render_to_string
    from markdown import markdown

    body = markdown(
        markdown_text,
        extensions=["extra", "toc", "sane_lists"],
        output_format="html",
    )
    wrapped = (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<style>body{max-width:900px;margin:24px auto;padding:0 16px;"
        "font-family:var(--font-family-primary);"
        "line-height:1.55;} img{max-width:100%;} pre{background:#f6f6f6;padding:12px;overflow:auto;}"
        ".toc ul{list-style:none;padding-left:0;} .toc li{margin:4px 0;}</style>"
        + render_to_string("core/typography.html")
        + "</head><body>"
        + f"{body}"
        "</body></html>"
    )
    return wrapped
