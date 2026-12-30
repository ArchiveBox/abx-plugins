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
