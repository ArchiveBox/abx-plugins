import json
import os
import subprocess
import tempfile
from pathlib import Path
from urllib.request import urlopen

import pytest

from abxpkg import prepare_script_exec_plan

from abx_plugins.plugins.base.testing import (
    get_hydrated_required_binary,
    get_hook_script,
    get_plugin_dir,
    install_required_binary_from_config,
)


PLUGIN_DIR = get_plugin_dir(__file__)
PLUGINS_ROOT = PLUGIN_DIR.parent
_DEFUDDLE_HOOK = get_hook_script(PLUGIN_DIR, "on_Snapshot__*_defuddle.*")
if _DEFUDDLE_HOOK is None:
    raise FileNotFoundError(f"Hook not found in {PLUGIN_DIR}")
DEFUDDLE_HOOK = _DEFUDDLE_HOOK

TEST_URL = "https://example.com"
_defuddle_binary_path = None


def create_example_html(tmpdir: Path) -> Path:
    """Create a local singlefile HTML fixture used as parser input."""
    singlefile_dir = tmpdir / "singlefile"
    singlefile_dir.mkdir(parents=True, exist_ok=True)
    html_file = singlefile_dir / "singlefile.html"
    html_file.write_text(
        "<html><head><title>Example Domain</title></head><body><article><h1>Example Domain</h1><p>Example text body</p></article></body></html>",
        encoding="utf-8",
    )
    return html_file


def require_defuddle_binary() -> str:
    """Return defuddle binary path or fail with actionable context."""
    binary_path = get_defuddle_binary_path()
    assert binary_path, (
        "defuddle dependency resolution failed. required_binaries should resolve "
        "the binary automatically in this test environment."
    )
    assert Path(binary_path).is_file(), f"defuddle binary path invalid: {binary_path}"
    return binary_path


def get_defuddle_binary_path() -> str | None:
    """Get defuddle binary path, installing via abxpkg if needed."""
    global _defuddle_binary_path
    if _defuddle_binary_path and Path(_defuddle_binary_path).is_file():
        return _defuddle_binary_path

    binary = install_required_binary_from_config(PLUGIN_DIR, "defuddle")
    if binary and binary.abspath:
        assert install_required_binary_from_config(PLUGIN_DIR, "linkedom").abspath
        # The first script launch resolves the interpreter and the pinned
        # Node package too. Finish that work during real dependency setup
        # so the extraction deadline starts with an executable hook.
        assert prepare_script_exec_plan(
            DEFUDDLE_HOOK,
            env={**os.environ, "DEFUDDLE_BINARY": str(binary.abspath)},
        )
        _defuddle_binary_path = str(binary.abspath)
        return _defuddle_binary_path

    return None


def test_hook_script_exists():
    assert DEFUDDLE_HOOK.exists(), f"Hook script not found: {DEFUDDLE_HOOK}"


def test_crawl_hook_emits_defuddle_binary_request_record():
    binary = get_hydrated_required_binary(PLUGIN_DIR, "defuddle")
    assert binary.get("binproviders") == "env,pnpm"
    assert binary.get("overrides", {}).get("pnpm", {}).get("install_args") == [
        "defuddle@0.19.13",
    ]
    assert binary.get("overrides", {}).get("pnpm", {}).get("version") == "0.19.13"
    # Parsing the saved document needs linkedom even when Defuddle's
    # optional dependencies were omitted by the package manager.
    parser = get_hydrated_required_binary(PLUGIN_DIR, "linkedom")
    assert parser["binproviders"] == "env,pnpm"
    assert parser["overrides"]["env"]["library_names"] == ["linkedom"]
    assert parser["overrides"]["pnpm"]["install_args"] == ["linkedom@0.18.13"]


def test_verify_deps_with_abxpkg():
    binary_path = require_defuddle_binary()
    assert Path(binary_path).is_file()


def test_extracts_article_with_real_binary(httpserver):
    binary_path = require_defuddle_binary()
    test_url = httpserver.url_for("/defuddle-article")

    httpserver.expect_request("/defuddle-article").respond_with_data(
        "<html><head><title>Defuddle Test Article</title></head><body>"
        "<article><h1>Defuddle Test Article</h1>"
        "<p>This is test content for defuddle parser integration.</p>"
        "</article></body></html>",
        content_type="text/html; charset=utf-8",
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)
        snap_dir = tmpdir / "snap"
        snap_dir.mkdir(parents=True, exist_ok=True)
        singlefile_dir = snap_dir / "singlefile"
        singlefile_dir.mkdir(parents=True, exist_ok=True)
        html_source = singlefile_dir / "singlefile.html"
        with urlopen(test_url, timeout=10) as response:
            page_html = response.read().decode("utf-8")
        html_source.write_text(
            page_html,
            encoding="utf-8",
        )

        env = os.environ.copy()
        env["SNAP_DIR"] = str(snap_dir)
        env["DEFUDDLE_BINARY"] = binary_path

        result = subprocess.run(
            [
                str(DEFUDDLE_HOOK),
                "--url",
                test_url,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )

        assert result.returncode == 0, result.stderr

        output_dir = snap_dir / "defuddle"
        assert (output_dir / "content.html").exists()
        assert (output_dir / "content.txt").exists()
        assert (output_dir / "article.json").exists()

        assert (
            "defuddle parser integration"
            in (output_dir / "content.html").read_text(encoding="utf-8").lower()
        )
        assert (
            "defuddle parser integration"
            in (output_dir / "content.txt").read_text(encoding="utf-8").lower()
        )
        metadata = json.loads((output_dir / "article.json").read_text(encoding="utf-8"))
        assert metadata.get("title") == "Defuddle Test Article", metadata


def test_prefers_dom_output_over_singlefile_when_both_exist(
    tmp_path: Path,
    real_competing_html_snapshot,
):
    binary_path = require_defuddle_binary()
    snap_dir = real_competing_html_snapshot(tmp_path, "defuddle-precedence")
    env = os.environ.copy()
    env["SNAP_DIR"] = str(snap_dir)
    env["DEFUDDLE_BINARY"] = binary_path
    result = subprocess.run(
        [str(DEFUDDLE_HOOK), "--url", TEST_URL],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    output_dir = snap_dir / "defuddle"
    html_output = (output_dir / "content.html").read_text().lower()
    text_output = (output_dir / "content.txt").read_text().lower()
    metadata = json.loads((output_dir / "article.json").read_text())
    assert "example domain dom source" in html_output
    assert "example domain dom source" in text_output
    assert "archivebox" not in html_output
    assert "archivebox" not in text_output
    assert metadata.get("title") == "Example Domain"


@pytest.mark.parametrize("base_href", ["", "/reference/"])
def test_saved_article_resolves_links_against_original_url(tmp_path: Path, base_href):
    source = tmp_path / "dom" / "output.html"
    source.parent.mkdir()
    source.write_text(
        "<html><head><title>Archived article links</title>"
        + (f'<base href="{base_href}">' if base_href else "")
        + "</head><body><article><h1>Archived article links</h1>"
        + "<p>This article preserves useful references and illustrations when read from a saved copy. "
        "Readers should be able to follow the original author and related articles.</p>"
        * 5
        + '<p>Read the <a href="/reference-index">reference index</a>, '
        '<a href="related">related article</a>, and <a href="#details">details below</a>.</p>'
        '<h2 id="details">Details</h2><p>Contact <a href="mailto:reader@example.test">the author</a>.</p>'
        '<img src="diagram.svg" alt="Saved diagram" width="640" height="320">'
        "</article></body></html>",
    )
    original = source.read_bytes()
    result = subprocess.run(
        [
            str(DEFUDDLE_HOOK),
            "--url",
            "https://publication.example.test/articles/current",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "DEFUDDLE_BINARY": require_defuddle_binary(),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    content = (tmp_path / "defuddle" / "content.html").read_text()
    directory = base_href or "/articles/"
    assert 'href="https://publication.example.test/reference-index"' in content
    assert f'href="https://publication.example.test{directory}related"' in content
    assert 'href="#details"' in content
    assert 'href="mailto:reader@example.test"' in content
    assert f'src="https://publication.example.test{directory}diagram.svg"' in content
    # Resolving attributes must not introduce a global base that would send
    # archive-local response/image references back to the live website.
    assert "<base" not in content
    assert source.read_bytes() == original


@pytest.mark.parametrize(
    ("args", "extra", "expected"),
    [
        (["--version"], [], "0.19.13"),
        ([], ["--property", "title"], "Example Domain"),
    ],
)
def test_custom_arguments_keep_cli_output(tmp_path: Path, args, extra, expected):
    source = create_example_html(tmp_path)
    original_html = source.read_bytes()
    env = os.environ.copy()
    env.update(
        SNAP_DIR=str(tmp_path),
        DEFUDDLE_BINARY=require_defuddle_binary(),
        DEFUDDLE_ARGS=json.dumps(args),
        DEFUDDLE_ARGS_EXTRA=json.dumps(extra),
    )
    result = subprocess.run(
        [str(DEFUDDLE_HOOK), "--url", TEST_URL],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    output_dir = tmp_path / "defuddle"
    assert (output_dir / "content.txt").read_text() == expected
    assert (output_dir / "content.html").read_text() == f"<pre>{expected}</pre>"
    assert json.loads((output_dir / "article.json").read_text()) == {}
    assert source.read_bytes() == original_html


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
