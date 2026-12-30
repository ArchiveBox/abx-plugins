from __future__ import annotations

import ast
import json
import re
from importlib.util import resolve_name
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGINS_ROOT = REPO_ROOT / "abx_plugins" / "plugins"


def _is_forbidden_import(module_name: str, forbidden_roots: tuple[str, ...]) -> bool:
    return any(
        module_name == forbidden or module_name.startswith(f"{forbidden}.")
        for forbidden in forbidden_roots
    )


def _iter_non_test_plugin_python_files() -> list[Path]:
    files: list[Path] = []
    for path in PLUGINS_ROOT.rglob("*.py"):
        rel_parts = path.relative_to(PLUGINS_ROOT).parts
        if "tests" in rel_parts:
            continue
        files.append(path)
    return files


def _collect_forbidden_imports(
    path: Path,
    forbidden_roots: tuple[str, ...],
) -> list[tuple[int, str]]:
    violations: list[tuple[int, str]] = []
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden_import(alias.name, forbidden_roots):
                    violations.append((node.lineno, alias.name))

        elif isinstance(node, ast.ImportFrom):
            package = ".".join(path.relative_to(REPO_ROOT).parts[:-1])
            module = (
                resolve_name("." * node.level + (node.module or ""), package)
                if node.level
                else node.module or ""
            )
            for imported in (
                module,
                *(f"{module}.{alias.name}" for alias in node.names),
            ):
                if _is_forbidden_import(imported, forbidden_roots):
                    violations.append((node.lineno, imported))

        elif isinstance(node, ast.Call):
            if not node.args:
                continue
            first_arg = node.args[0]
            if not isinstance(first_arg, ast.Constant) or not isinstance(
                first_arg.value,
                str,
            ):
                continue

            if isinstance(node.func, ast.Name) and node.func.id in {
                "__import__",
                "import_module",
            }:
                if _is_forbidden_import(first_arg.value, forbidden_roots):
                    violations.append((node.lineno, first_arg.value))

            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "import_module"
            ):
                if _is_forbidden_import(first_arg.value, forbidden_roots):
                    violations.append((node.lineno, first_arg.value))

    return violations


@pytest.fixture
def plugin_dependency_violations():
    integrations = tuple(
        f"abx_plugins.plugins.{path.parent.name}.archivebox"
        for path in PLUGINS_ROOT.glob("*/archivebox")
        if path.is_dir()
    )
    app_modules = tuple(
        f"abx_plugins.plugins.{folder.name}.app"
        for folder in PLUGINS_ROOT.iterdir()
        if (folder / "app.py").is_file() or (folder / "app/__init__.py").is_file()
    )
    integrations += (*app_modules, "abx_plugins.plugins.base.django")
    integrations += tuple(
        f"abx_plugins.plugins.{path.parent.name}.{path.stem}"
        for path in PLUGINS_ROOT.glob("*/*.py")
        if path.stem in {"apps", "admin", "middleware", "urls", "views", "api", "cards"}
    )
    # A lazy import still runs a provider behind the user's back when another
    # plugin calls a shared helper. Discover SDKs from installed manifests so
    # adding a provider doesn't require extending a blacklist in the host.
    siblings = set()
    libraries = set()
    for manifest in PLUGINS_ROOT.glob("*/config.json"):
        name = manifest.parent.name
        if name == "base":
            continue
        siblings.add(name)
        config = json.loads(manifest.read_text())
        for binary in (
            *config.get("required_binaries", []),
            *config.get("x-python-dependencies", []),
        ):
            if isinstance(binary, dict):
                for spec in binary.get("overrides", {}).values():
                    if isinstance(spec, dict):
                        libraries.update(spec.get("library_names", []))
    failures: list[str] = []
    for script in (PLUGINS_ROOT / "base").rglob("*.js"):
        if "tests" in script.parts:
            continue
        for lineno, line in enumerate(script.read_text().splitlines(), 1):
            for name in re.findall(
                r"""\bplugin(?:Name|Id|_name|_id)?\s*(?:===?|!==?)\s*["']([^"']+)["']""",
                line,
            ):
                if name in siblings:
                    failures.append(f"base/{script.name}:{lineno} selects {name!r}")
            for module in re.findall(
                r"""(?:require\s*\(|import\s*\(|from\s+|import\s+)\s*["']([^"']+)""",
                line,
            ):
                if (
                    module.startswith(".")
                    and not (script.parent / module)
                    .resolve()
                    .is_relative_to(PLUGINS_ROOT / "base")
                ) or any(
                    module == lib or module.startswith(f"{lib}/") for lib in libraries
                ):
                    failures.append(f"base/{script.name}:{lineno} imports {module!r}")
    sibling_modules = tuple(f"abx_plugins.plugins.{name}" for name in siblings)
    for path in _iter_non_test_plugin_python_files():
        rel = path.relative_to(PLUGINS_ROOT)
        module = ".".join(path.relative_to(REPO_ROOT).with_suffix("").parts)
        is_host_adapter = _is_forbidden_import(module, integrations)
        forbidden = (
            ("abx_dl",)
            if is_host_adapter
            else ("archivebox", "abx_dl", "django", *integrations)
        )
        if rel.parts[0] == "base":
            forbidden += (*sibling_modules, *libraries)
        for lineno, module_name in _collect_forbidden_imports(path, forbidden):
            failures.append(f"{rel}:{lineno} imports {module_name!r}")
    return failures
