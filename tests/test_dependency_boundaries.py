def test_plugin_dependency_boundaries(plugin_dependency_violations) -> None:
    """Standalone runtimes cannot depend on a host or its optional adapters."""
    assert not plugin_dependency_violations, (
        "Plugin dependency boundary violations:\n"
        + "\n".join(plugin_dependency_violations)
    )


def test_base_does_not_dispatch_by_plugin_name():
    """Even without imports a special case couples shared code to a provider."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "abx_plugins/plugins"
    names = {path.parent.name for path in root.glob("*/config.json")} - {"base"}
    failures = []
    for path in (root / "base").rglob("*.py"):
        if "tests" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Compare):
                target = node.left
            elif isinstance(node, ast.For):
                target = node.target
            else:
                continue
            field = getattr(target, "id", None) or getattr(target, "attr", None)
            if field not in {"plugin", "plugin_name", "plugin_id"}:
                continue
            # A literal list in a loop hardcodes the same dispatch as an if chain.
            values = node.iter if isinstance(node, ast.For) else node
            for part in ast.walk(values):
                if (
                    isinstance(part, ast.Constant)
                    and isinstance(part.value, str)
                    and part.value.lower() in names
                ):
                    failures.append(f"{path.name}:{part.lineno} selects {part.value!r}")
    assert not failures, "\n".join(failures)


def test_base_does_not_select_plugin_settings_or_output_paths():
    """A provider's own config and saved files must stay optional for base."""
    import json
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "abx_plugins/plugins"
    manifests = {
        path.parent.name: json.loads(path.read_text()).get("properties", {})
        for path in root.glob("*/config.json")
    }
    shared = manifests.pop("base")
    settings = set().union(*manifests.values()) - shared.keys()
    # Check joined paths as well as literals. A directory name alone could
    # also be an ordinary word or a format shared by unrelated plugins.
    path_pattern = re.compile(
        r"""["'`](?:\.\./)*(?:%s)(?:/|["'`]\s*(?:/|,)\s*["'`])[^"'\s`]+\.[\w]+"""
        % "|".join(map(re.escape, manifests)),
    )
    failures = []
    for path in (root / "base").rglob("*"):
        if path.suffix not in {".py", ".js"} or "tests" in path.parts:
            continue
        source = path.read_text()
        for match in re.finditer(r"\b[A-Z][A-Z0-9_]+\b", source):
            if match[0] in settings:
                failures.append(f"{path.name} uses {match[0]}")
        for match in path_pattern.finditer(source):
            failures.append(f"{path.name} reads {match[0]}")
    assert not failures, "\n".join(failures)
