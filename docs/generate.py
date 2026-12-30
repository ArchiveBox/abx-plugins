#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

SITE_DIR = Path(__file__).resolve().parent
REPO_ROOT = SITE_DIR.parent
PLUGINS_DIR = REPO_ROOT / "abx_plugins" / "plugins"
TEMPLATE_DIR = SITE_DIR
DEFAULT_OUTPUT_DIR = REPO_ROOT / "_site"
ASSETS_DIR = SITE_DIR / "css"
EXCLUDED_PLUGIN_DIRS = {"__pycache__"}
GITHUB_REPO = "https://github.com/ArchiveBox/abx-plugins"
DEFAULT_GITHUB_REF = os.environ.get("ABX_MARKETPLACE_GITHUB_REF", "main")
LANGUAGE_NAMES = {
    "js": "JavaScript",
    "py": "Python",
    "sh": "Shell",
}
HOOK_PHASES = ("Crawl", "Snapshot")


def github_tree_url(relative_path: str) -> str:
    return f"{GITHUB_REPO}/tree/{DEFAULT_GITHUB_REF}/{relative_path}"


def github_blob_url(relative_path: str) -> str:
    return f"{GITHUB_REPO}/blob/{DEFAULT_GITHUB_REF}/{relative_path}"


def fallback_icon(plugin_name: str) -> Markup:
    letter = plugin_name[:1].upper() or "?"
    return Markup(
        f"""
        <span class="abx-output-icon abx-output-icon--fallback" title="{plugin_name}">
          <svg width="18" height="18" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
            <rect x="3" y="3" width="18" height="18" rx="6" fill="currentColor" opacity="0.18"></rect>
            <text x="12" y="16" text-anchor="middle" font-size="11" font-family="IBM Plex Mono, monospace" fill="currentColor">{letter}</text>
          </svg>
        </span>
        """,
    )


def load_icon(plugin_dir: Path) -> Markup:
    icon_path = plugin_dir / "templates" / "icon.html"
    if not icon_path.exists():
        return fallback_icon(plugin_dir.name)
    return Markup(icon_path.read_text(encoding="utf-8").strip())


def load_config(plugin_dir: Path) -> dict[str, Any]:
    config_path = plugin_dir / "config.json"
    if not config_path.exists():
        return {}
    return json.loads(config_path.read_text(encoding="utf-8"))


def as_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if item not in (None, "")]


MIMETYPE_CATEGORIES: dict[str, tuple[str, str]] = {
    # prefix -> (css class suffix, emoji)
    "text/html": ("html", "🌐"),
    "text/plain": ("text", "📄"),
    "text/markdown": ("text", "📝"),
    "text/css": ("code", "🎨"),
    "text/csv": ("data", "📊"),
    "text/xml": ("code", "📋"),
    "text/vtt": ("media", "💬"),
    "text/": ("text", "📄"),
    "image/png": ("image", "🖼"),
    "image/": ("image", "🖼"),
    "video/": ("media", "🎬"),
    "audio/": ("media", "🎵"),
    "font/": ("code", "🔤"),
    "application/pdf": ("doc", "📕"),
    "application/json": ("data", "📦"),
    "application/x-ndjson": ("data", "📦"),
    "application/xml": ("code", "📋"),
    "application/tei+xml": ("code", "📋"),
    "application/javascript": ("code", "⚡"),
    "application/warc": ("archive", "🗄"),
    "application/gzip": ("archive", "🗜"),
    "application/zip": ("archive", "🗜"),
    "application/epub+zip": ("doc", "📚"),
    "application/vnd.sqlite3": ("data", "🗃"),
    "application/x-subrip": ("media", "💬"),
    "application/octet-stream": ("binary", "💾"),
    "application/x-": ("binary", "💾"),
    "application/": ("binary", "💾"),
    "message/rfc822": ("archive", "✉️"),
}


def enrich_mimetype(mime: str) -> dict[str, str]:
    """Return a dict with label, css_class, and emoji for a mimetype."""
    label = mime.rstrip("/")
    for prefix, (css_class, emoji) in MIMETYPE_CATEGORIES.items():
        if mime == prefix or mime.startswith(prefix):
            return {"raw": mime, "label": label, "css_class": css_class, "emoji": emoji}
    return {"raw": mime, "label": label, "css_class": "binary", "emoji": "💾"}


def as_mimetype_list(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    return [enrich_mimetype(str(item)) for item in value if item not in (None, "")]


def resolve_binary_name(
    name: str,
    config_properties: dict[str, Any],
) -> str:
    """Resolve {VAR_NAME} to the default value from config properties."""
    if name.startswith("{") and name.endswith("}"):
        var = name[1:-1]
        prop = config_properties.get(var, {})
        default = prop.get("default")
        if isinstance(default, str) and default:
            return default
    return name


def as_required_binary_list(
    value: Any,
    config_properties: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    props = config_properties or {}
    items: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        binproviders = item.get("binproviders")
        if not isinstance(name, str) or not name:
            continue
        if not isinstance(binproviders, str) or not binproviders:
            continue
        normalized = dict(item)
        display_name = resolve_binary_name(name, props)
        normalized["display_name"] = display_name
        overrides = normalized.get("overrides")
        overrides_summary = ""
        if isinstance(overrides, dict) and overrides:
            overrides_summary = json.dumps(
                overrides,
                ensure_ascii=False,
                sort_keys=True,
            )
        min_version = normalized.get("min_version")
        summary_parts = [f"providers={binproviders}"]
        if min_version:
            summary_parts.append(f"min={min_version}")
        normalized["overrides_summary"] = overrides_summary
        normalized["summary"] = " | ".join(summary_parts)
        normalized["title"] = "\n".join(
            part
            for part in (
                display_name,
                f"providers: {binproviders}",
                f"min_version: {min_version}" if min_version else None,
            )
            if part
        )
        items.append(normalized)
    return items


def _esc(text: str) -> str:
    """HTML-escape a string."""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def format_json_value(value: Any) -> str:
    """Return plain JSON string for backwards compat (not used in templates)."""
    if value is None:
        return "null"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, indent=2)
    return json.dumps(value, ensure_ascii=False)


def format_json_value_html(value: Any) -> Markup:
    """Return syntax-highlighted HTML for a config default value."""
    if value is None:
        return Markup('<span class="cfg-null">null</span>')
    if isinstance(value, bool):
        cls = "cfg-bool-true" if value else "cfg-bool-false"
        return Markup(f'<span class="{cls}">{str(value).lower()}</span>')
    if isinstance(value, (int, float)):
        return Markup(f'<span class="cfg-number">{_esc(str(value))}</span>')
    if isinstance(value, str):
        escaped = _esc(value)
        return Markup(f'<span class="cfg-string">&quot;{escaped}&quot;</span>')
    if isinstance(value, list):
        if not value:
            return Markup('<span class="cfg-bracket">[]</span>')
        items = "".join(
            f'<div class="cfg-array-item">{format_json_value_html(item)}</div>'
            for item in value
        )
        return Markup(
            f'<span class="cfg-bracket">[</span>'
            f'<div class="cfg-array">{items}</div>'
            f'<span class="cfg-bracket">]</span>',
        )
    if isinstance(value, dict):
        if not value:
            return Markup('<span class="cfg-bracket">{{}}</span>')
        rows = "".join(
            f'<div class="cfg-obj-row">'
            f'<span class="cfg-obj-key">{_esc(str(k))}</span>: '
            f"{format_json_value_html(v)}"
            f"</div>"
            for k, v in value.items()
        )
        return Markup(
            f'<span class="cfg-bracket">{{</span>'
            f'<div class="cfg-obj">{rows}</div>'
            f'<span class="cfg-bracket">}}</span>',
        )
    return Markup(_esc(json.dumps(value, ensure_ascii=False)))


def normalize_type(schema_type: Any) -> str:
    if isinstance(schema_type, list):
        return " | ".join(str(item) for item in schema_type)
    if schema_type:
        return str(schema_type)
    return "unknown"


def parse_hook_filename(filename: str) -> dict[str, Any]:
    hook_prefix, _, payload = filename.partition("__")
    phase = hook_prefix.removeprefix("on_") or "Hook"
    pieces = payload.split(".")
    extension = pieces[-1] if len(pieces) > 1 else ""
    stem_pieces = pieces[:-1] if extension else pieces
    is_background = "bg" in stem_pieces
    is_daemon = "daemon" in stem_pieces
    base_parts = [
        part for part in stem_pieces if part not in {"daemon", "finite", "bg"}
    ]
    base_name = ".".join(base_parts)
    order_text, _, slug = base_name.partition("_")
    order = int(order_text) if order_text.isdigit() else None
    slug = slug if order is not None else base_name
    label = slug.replace("_", " ") if slug else phase.lower()
    return {
        "filename": filename,
        "phase": phase,
        "label": label,
        "order": order,
        "is_background": is_background,
        "is_daemon": is_daemon,
        "language_code": extension or None,
        "language": LANGUAGE_NAMES.get(extension, extension or "unknown"),
    }


def collect_hooks(plugin_dir: Path) -> list[dict[str, Any]]:
    hooks: list[dict[str, Any]] = []
    for path in sorted(plugin_dir.iterdir()):
        if not path.is_file():
            continue
        if not path.name.startswith(
            (
                "on_CrawlSetup__",
                "on_Snapshot__",
            ),
        ):
            continue
        hook = parse_hook_filename(path.name)
        hook["source_url"] = github_blob_url(path.relative_to(REPO_ROOT).as_posix())
        hooks.append(hook)
    return hooks


def collect_config_fields(
    plugin_dir: Path,
    config_schema: dict[str, Any],
) -> list[dict[str, Any]]:
    properties = config_schema.get("properties", {})
    fields: list[dict[str, Any]] = []
    for key, details in properties.items():
        fields.append(
            {
                "key": key,
                "type": normalize_type(details.get("type")),
                "description": details.get("description", ""),
                "default": format_json_value_html(details.get("default"))
                if "default" in details
                else None,
                "aliases": list(details.get("x-aliases", [])),
                "fallback": details.get("x-fallback"),
                "minimum": details.get("minimum"),
                "pattern": details.get("pattern"),
                "enum": list(details.get("enum", [])),
            },
        )
    return fields


def build_commands(
    plugin_name: str,
    hooks: list[dict[str, Any]],
    config_fields: list[dict[str, Any]],
    url: str,
    viewer: str = "",
) -> dict[str, str]:
    has_snapshot = any(hook["phase"] == "Snapshot" for hook in hooks)
    has_setup = any(hook["phase"] == "CrawlSetup" for hook in hooks)
    enable_key = next(
        (field["key"] for field in config_fields if field["key"].endswith("_ENABLED")),
        None,
    )
    env_prefix = f"{enable_key}=true " if enable_key else ""
    # Public share URLs can contain shell metacharacters, including apostrophes.
    quoted_url = shlex.quote(url)

    if has_snapshot:
        archivebox = f"{env_prefix}archivebox add {quoted_url}"
        abx_dl = f"abx-dl --plugins={plugin_name} {quoted_url}"
        note = ""
    elif has_setup:
        archivebox = f"archivebox init\n{env_prefix}archivebox install"
        abx_dl = f"abx-dl plugins --install {plugin_name}"
        note = "Setup plugins install dependencies or prepare shared runtime state."
    elif viewer:
        # A list viewer opens an existing collection without starting a crawl.
        archivebox = f"{env_prefix}archivebox server 127.0.0.1:5797"
        abx_dl = f"abx-dl plugins {plugin_name}"
        note = f"Open the snapshot list in ArchiveBox and select {viewer} from the viewer menu."
    else:
        archivebox = f"archivebox add {quoted_url}"
        abx_dl = f"abx-dl plugins {plugin_name}"
        note = "Utility plugins are typically consumed indirectly, so the example shows the closest inspection workflow."

    return {
        "archivebox": archivebox,
        "abx_dl": abx_dl,
        "note": note,
    }


def plugin_phases(hooks: list[dict[str, Any]]) -> list[str]:
    phases = {hook["phase"] for hook in hooks}
    return [phase for phase in HOOK_PHASES if phase in phases]


def dominant_language(hooks: list[dict[str, Any]]) -> str | None:
    counts = {"py": 0, "js": 0}
    for hook in hooks:
        language_code = hook.get("language_code")
        if language_code in counts:
            counts[language_code] += 1

    if counts["py"] > counts["js"]:
        return "python"
    if counts["js"] > counts["py"]:
        return "javascript"
    return None


def highest_hook_order_for_phase(hooks: list[dict[str, Any]], phase: str) -> int | None:
    orders = [
        hook["order"]
        for hook in hooks
        if hook["phase"] == phase and hook["order"] is not None
    ]
    if not orders:
        return None
    return max(orders)


def plugin_added_times(repo_root: Path, plugins_dir: Path) -> dict[str, int]:
    """Read first catalog appearances from the published branch history."""
    try:
        # A shallow boundary looks like an initial addition for every tracked
        # file. Don't mislabel old plugins with that commit's date.
        if (
            subprocess.check_output(
                ["git", "rev-parse", "--is-shallow-repository"],
                cwd=repo_root,
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
            != "false"
        ):
            return {}
        scope = plugins_dir.relative_to(repo_root).as_posix()
        log = subprocess.check_output(
            [
                "git",
                "log",
                "--first-parent",
                "--diff-merges=first-parent",
                "--topo-order",
                "--reverse",
                "--diff-filter=AR",
                "--find-renames",
                "--format=@%ct",
                "--name-status",
                "-z",
                "--",
                f":(glob){scope}/*/config.json",
            ],
            cwd=repo_root,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return {}

    added: dict[str, int] = {}
    timestamp = 0
    tokens = iter(log.split("\0"))
    for token in tokens:
        status = token.strip()
        if status.startswith("@"):
            timestamp = int(status[1:])
        elif status == "A":
            added.setdefault(next(tokens), timestamp)
        elif status.startswith("R"):
            previous, current = next(tokens), next(tokens)
            added.setdefault(current, added.get(previous, timestamp))

    return {Path(path).parent.name: stamp for path, stamp in added.items()}


def template_badges(plugin_dir: Path) -> list[str]:
    templates_dir = plugin_dir / "templates"
    badges: list[str] = []
    if (templates_dir / "card.html").exists():
        badges.append("Embed")
    if (templates_dir / "full.html").exists():
        badges.append("Fullscreen")
    if any((templates_dir / "viewers").glob("*.html")):
        badges.append("Viewer")
    return badges


def build_plugin(plugin_dir: Path) -> dict[str, Any]:
    relative_dir = plugin_dir.relative_to(REPO_ROOT).as_posix()
    config_schema = load_config(plugin_dir)
    hooks = collect_hooks(plugin_dir)
    config_fields = collect_config_fields(plugin_dir, config_schema)
    phases = plugin_phases(hooks)
    primary_language = dominant_language(hooks)
    display_order = highest_hook_order_for_phase(hooks, "Snapshot")
    if display_order is None:
        display_order = highest_hook_order_for_phase(hooks, "Crawl")
    template_labels = template_badges(plugin_dir)
    display_title = str(config_schema.get("title") or plugin_dir.name)
    description = str(config_schema.get("description") or "").strip()
    recipe = plugin_dir / "screenshot.json"
    screenshot = json.loads(recipe.read_text()) if recipe.is_file() else {}
    # Use the same real input as the plugin's published preview, especially for
    # hooks that only accept their provider's share links or a file format.
    commands = build_commands(
        plugin_dir.name,
        hooks,
        config_fields,
        screenshot.get("url") or "https://news.ycombinator.com/",
        viewer=display_title if "Viewer" in template_labels else "",
    )
    # Library captures can give an output its own title (e.g. automatic tags).
    # Use that published view name instead of guessing its image filename.
    screenshot_view = screenshot.get("view") or screenshot.get("library", {}).get(
        "output_view",
        f"Snapshot View ({plugin_dir.name})",
    )
    # The card uses the first view. Its expanded gallery must also expose
    # every named app page output declared by the same recipe.
    views = [
        screenshot_view,
        *(
            output["name"]
            for output in screenshot.get("app_page", {}).get("outputs", [])
        ),
    ]
    screenshots = [
        (re.sub(r"[^a-z0-9]+", "-", view.lower()).strip("-"), view) for view in views
    ]
    # A new plugin can ship before the central gallery has captured it.
    # Publish complete screenshot sets from the same revision as the viewer.
    screenshot_dir = Path("screenshots") / plugin_dir.name
    bundled = all(
        (SITE_DIR / screenshot_dir / f"{slug}-{size}.png").is_file()
        for slug, _ in screenshots
        for size in ("desktop", "tablet", "mobile")
    )
    required_plugins = as_string_list(config_schema.get("required_plugins"))
    required_binaries = as_required_binary_list(
        config_schema.get("required_binaries"),
        config_schema.get("properties", {}),
    )
    required_binary_names = [item["name"] for item in required_binaries]
    required_binary_summaries = [
        f"{item['name']} ({item['summary']})" for item in required_binaries
    ]
    output_mimetypes = as_mimetype_list(config_schema.get("output_mimetypes"))
    search_parts = [plugin_dir.name, *phases]
    search_parts.append(display_title)
    if description:
        search_parts.append(description)
    if primary_language:
        search_parts.append(primary_language)
    search_parts.extend(template_labels)
    search_parts.extend(required_plugins)
    search_parts.extend(required_binary_names)
    search_parts.extend(item["binproviders"] for item in required_binaries)
    search_parts.extend(
        str(item.get("min_version") or "") for item in required_binaries
    )
    search_parts.extend(
        item["overrides_summary"]
        for item in required_binaries
        if item.get("overrides_summary")
    )
    search_parts.extend(item["label"] for item in output_mimetypes)
    search_parts.extend(hook["filename"] for hook in hooks)
    for field in config_fields:
        search_parts.append(field["key"])
        if field["description"]:
            search_parts.append(field["description"])
    return {
        "name": plugin_dir.name,
        "display_title": display_title,
        "screenshot_profile": screenshot.get("profile", "desktop"),
        "screenshot_dir": screenshot_dir.as_posix() if bundled else "",
        "screenshots": screenshots
        if screenshot
        or "Fullscreen" in template_labels
        or ("Embed" in template_labels and not config_schema.get("card_hidden"))
        else [],
        "description": description,
        "phases": phases,
        "primary_language": primary_language,
        "icon_html": load_icon(plugin_dir),
        "source_url": github_tree_url(relative_dir),
        "hooks": hooks,
        "hook_count": len(hooks),
        "config_fields": config_fields,
        "config_count": len(config_fields),
        "has_config": bool(config_fields),
        "commands": commands,
        "template_labels": template_labels,
        "required_plugins": required_plugins,
        "required_binaries": required_binaries,
        "required_binary_names": required_binary_names,
        "required_binary_summaries": required_binary_summaries,
        "output_mimetypes": output_mimetypes,
        "display_order": display_order,
        "search_text": " ".join(search_parts).lower(),
    }


def collect_plugins() -> list[dict[str, Any]]:
    plugins = []
    for plugin_dir in sorted(PLUGINS_DIR.iterdir(), key=lambda path: path.name.lower()):
        if not plugin_dir.is_dir() or plugin_dir.name in EXCLUDED_PLUGIN_DIRS:
            continue
        if load_config(plugin_dir).get("hidden"):
            continue
        plugins.append(build_plugin(plugin_dir))
    added = plugin_added_times(REPO_ROOT, PLUGINS_DIR)
    plugins.sort(
        key=lambda plugin: (
            plugin["name"] not in added,
            -added.get(plugin["name"], 0),
            plugin["name"].casefold(),
            plugin["name"],
        ),
    )
    return plugins


def copy_assets(output_dir: Path) -> None:
    target_dir = output_dir / "css"
    target_dir.mkdir(parents=True, exist_ok=True)
    for asset in ASSETS_DIR.glob("*.css"):
        destination = target_dir / asset.name
        if asset.resolve() == destination.resolve():
            continue
        shutil.copy2(asset, destination)

    if (SITE_DIR / "assets").resolve() != (output_dir / "assets").resolve():
        shutil.copytree(SITE_DIR / "assets", output_dir / "assets", dirs_exist_ok=True)


def render_marketplace(output_dir: Path, template_name: str) -> Path:
    plugins = collect_plugins()
    environment = Environment(
        loader=FileSystemLoader(TEMPLATE_DIR),
        autoescape=select_autoescape(["html", "xml", "html.j2", "xml.j2"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    template = environment.get_template(template_name)
    html = template.render(
        site={
            "generated_at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
            "github_repo": GITHUB_REPO,
            "github_ref": DEFAULT_GITHUB_REF,
            "plugin_count": len(plugins),
            "hook_count": sum(plugin["hook_count"] for plugin in plugins),
            "config_count": sum(plugin["config_count"] for plugin in plugins),
            "plugins": plugins,
        },
    )

    output_dir.mkdir(parents=True, exist_ok=True)
    index_path = output_dir / "index.html"
    index_path.write_text(html + "\n", encoding="utf-8")
    copy_assets(output_dir)
    for plugin in plugins:
        if not (directory := plugin["screenshot_dir"]):
            continue
        (output_dir / directory).mkdir(parents=True, exist_ok=True)
        for slug, _ in plugin["screenshots"]:
            for size in ("desktop", "tablet", "mobile"):
                image = Path(directory) / f"{slug}-{size}.png"
                shutil.copyfile(SITE_DIR / image, output_dir / image)
    (output_dir / "CNAME").write_text(
        (SITE_DIR / "CNAME").read_text(),
        encoding="utf-8",
    )
    (output_dir / ".nojekyll").write_text("", encoding="utf-8")
    subprocess.run(
        [
            "uv",
            "run",
            "--no-project",
            "python",
            str(REPO_ROOT / ".github/pages/site.py"),
            "render",
            str(output_dir.resolve()),
        ],
        check=True,
    )
    return index_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build the abx-plugins marketplace site.",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="Directory to write the generated GitHub Pages site into.",
    )
    parser.add_argument(
        "--template",
        default="index.html.j2",
        help="Template file to render from the docs/ directory.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    output_path = render_marketplace(Path(args.output_dir), args.template)
    print(f"Generated marketplace site at {output_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
