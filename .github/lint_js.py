"""Lint tracked scripts, including the JavaScript inside Django templates."""

import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


def inline_scripts(source: str) -> str:
    # Preserve line numbers so diagnostics point back to the template. JSON
    # data and scripts supplied entirely by a template variable are not JS source.
    lines = ""
    for match in re.finditer(
        r"<script\b([^>]*)>(.*?)</script\s*>",
        source,
        re.I | re.S,
    ):
        attrs, body = match.groups()
        if (
            "json" in attrs.lower()
            or not body.strip()
            or re.fullmatch(r"\s*{{[^{}]*}}\s*", body)
        ):
            continue
        lines += (
            "\n" * (source.count("\n", 0, match.start(2)) - lines.count("\n"))
            + body
            + ";"
        )
    return lines


with TemporaryDirectory(dir=".") as tmp:
    # These deferred classic scripts share global bindings. Read the actual
    # load order from the template to catch missing declarations across files.
    viewer = Path("abx_plugins/plugins/networkgraph")
    page = (viewer / "templates/networkgraph/index.html").read_text()
    graph = [
        viewer / "static" / f
        for f in re.findall(r"networkgraph-asset' '([\w.-]+\.m?js)'", page)
    ]
    combined = Path(tmp, "networkgraph.js")
    # Repeated directive prologues are only directives in separate scripts.
    combined.write_text(
        '"use strict";\n'
        + "\n".join(path.read_text().removeprefix('"use strict";') for path in graph),
    )
    scripts = [str(combined)]
    # The paper viewer includes two scripts in the renderer's
    # closure. Lint the fragments with their actual callers and bindings.
    card = viewer / "static/card.js"
    paper = viewer.parent / "citationgraph/static/paper.js"
    embed = viewer / "static/embed.js"
    renderer_template = viewer / "templates/embed.html"
    paths = subprocess.check_output(["git", "ls-files", "-z"], text=True).split("\0")
    for name in paths:
        path = Path(name)
        if "/tests/fixtures/" in name or not path.is_file():
            continue
        if name.startswith(
            "abx_plugins/plugins/networkgraph/static/vendor/",
        ) or name in {
            "abx_plugins/plugins/calendar/vendor/ical.cjs",
            "abx_plugins/plugins/caddl/static/model-viewer/three.bundle.js",
            "abx_plugins/plugins/ebooks/static/ebooks/foliate.bundle.js",
        }:
            continue
        if path in graph or path in (card, paper, embed, renderer_template):
            continue
        if re.search(r"\.[cm]?[jt]sx?$", name):
            scripts.append(name)
            continue
        if path.suffix != ".html":
            continue
        page = path.read_text()
        source = inline_scripts(page)
        # The Graph card inserts pageLinks in the same module as its caller.
        if path == viewer / "templates/links.html":
            source = source.replace("{{ links|safe }}", card.read_text())
        if '{% plugin_ui "jsonld" "document" %}' in page:
            source += inline_scripts(
                Path("abx_plugins/plugins/jsonld/templates/document.html").read_text(),
            )
        if '{% plugin_ui "seo" "link_preview" %}' in source:
            source += Path(
                "abx_plugins/plugins/seo/templates/link_preview.html",
            ).read_text()
        # The offline card gets the same verifier module through its plugin
        # slot because the shared template engine cannot resolve local includes.
        if (
            '{% include "hub/web/verify.mjs" %}' in source
            or '{% plugin_ui "tlsnotary" "verify" %}' in source
        ):
            source += (path.parent.parent / "hub/web/verify.mjs").read_text()
        if '{% include "static/paper.js" %}' in source:
            source = source.replace(
                '{% include "static/paper.js" %}',
                paper.read_text(),
            )
            renderer = inline_scripts(renderer_template.read_text())
            renderer = renderer.replace(
                "{{ quadtree|safe }}",
                "const d3 = globalThis.d3;",
            )
            # The solver is linted separately as a module. Import its
            # exports here so it keeps its own scope and lint settings.
            renderer = renderer.replace(
                "{{ solver|safe }}",
                'import { partition, layoutOverview, forceSimulation, forceCollide } from "./layout.mjs";',
            )
            renderer = renderer.replace("{{ polygon|safe }}", "")
            renderer = renderer.replace(
                "{{ zoom|safe }}",
                (viewer / "static/zoom.js").read_text(),
            )
            renderer = renderer.replace("{{ embed|safe }}", embed.read_text())
            source = combined.read_text() + "\n" + renderer + "\n" + source
        if source:
            # Django's context is only available at render time. Keep the
            # surrounding JS expressions and block bodies visible to Oxlint.
            source = re.sub(r"{#.*?#}", "", source)
            source = re.sub(r"""(['"]){{[^{}]*}}\1""", "__value", source)
            source = re.sub(r"{{.*?}}", "__value", source)
            source = re.sub(
                r"{% if [^%]+%}([^{}\n]*?){% else %}([^{}\n]*?){% endif %}",
                r"(globalThis ? \1 : \2)",
                source,
            )
            source = re.sub(r"{%.*?%}", "", source)
            target = Path(tmp, name + ".js")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source)
            scripts.append(str(target))

    raise SystemExit(
        subprocess.call(
            [
                "abxpkg",
                "--install",
                "--binproviders=env,pnpm",
                "--min-version=1.98.0",
                '--overrides={"pnpm":{"install_args":["oxlint@1.98.0"],"postinstall_scripts":true}}',
                "run",
                "oxlint",
                "--deny-warnings",
                *scripts,
            ],
        ),
    )
