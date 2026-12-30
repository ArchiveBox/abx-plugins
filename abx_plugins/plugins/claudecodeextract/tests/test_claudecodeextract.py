"""
Tests for the claudecodeextract plugin.

Tests verify:
1. Hook script exists
2. Config schema is valid and declares claudecode dependency
3. Hook skips when disabled
4. Hook skips when credentials or instructions are missing
5. Full extraction pipeline runs against real snapshot data (integration, requires Claude Code auth)
"""

import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from tests.test_fixtures import skip_if_claude_out_of_credits

from abx_plugins.plugins.base.testing import (
    get_plugin_dir,
    get_hook_script,
    parse_jsonl_output,
    run_hook,
)
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import chrome_session


PLUGIN_DIR = get_plugin_dir(__file__)
_EXTRACT_HOOK = get_hook_script(PLUGIN_DIR, "on_Snapshot__*_claudecodeextract*")
if _EXTRACT_HOOK is None:
    raise FileNotFoundError(f"Extract hook not found in {PLUGIN_DIR}")
EXTRACT_HOOK = _EXTRACT_HOOK
TEST_URL = "https://example.com"
DOM_PLUGIN_DIR = PLUGIN_DIR.parent / "dom"
_DOM_HOOK = get_hook_script(DOM_PLUGIN_DIR, "on_Snapshot__*_dom.*")
if _DOM_HOOK is None:
    raise FileNotFoundError(f"DOM hook not found in {DOM_PLUGIN_DIR}")
DOM_HOOK = _DOM_HOOK


def create_real_snapshot(root: Path, test_url: str, snapshot_id: str) -> Path:
    """Create extractor output by running the shipped DOM hook against real Chrome."""
    with chrome_session(
        root,
        snapshot_id=snapshot_id,
        test_url=test_url,
        navigate=True,
        timeout=45,
    ) as (_process, _pid, snapshot_chrome_dir, env):
        snap_dir = snapshot_chrome_dir.parent
        dom_dir = snap_dir / "dom"
        dom_dir.mkdir()
        result = subprocess.run(
            [str(DOM_HOOK), f"--url={test_url}", f"--snapshot-id={snapshot_id}"],
            cwd=dom_dir,
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
        assert result.returncode == 0, result.stderr
        assert (dom_dir / "output.html").stat().st_size > 200
        return snap_dir


class TestClaudeCodeExtractPlugin:
    """Test the claudecodeextract plugin."""

    def test_hook_exists(self):
        """Hook script should exist."""
        assert EXTRACT_HOOK.exists(), f"Hook not found: {EXTRACT_HOOK}"

    def test_config_json_exists_and_valid(self):
        """config.json should exist and declare claudecode dependency."""
        config_path = PLUGIN_DIR / "config.json"
        assert config_path.exists(), "config.json not found"

        from abx_plugins.plugins.base.utils import _load_schema

        config = _load_schema(config_path)
        assert config["type"] == "object"
        assert config["additionalProperties"] is False
        assert config.get("$schema") == "http://json-schema.org/draft-07/schema#"
        assert "claudecode" in config.get("required_plugins", [])
        assert config["hooks"]["claudecodeextract"]["run"] == "all"
        assert "CLAUDECODEEXTRACT_ENABLED" in config["properties"]
        assert "CLAUDECODEEXTRACT_PROMPT" in config["properties"]
        assert "CLAUDECODEEXTRACT_MODEL" in config["properties"]
        assert "CLAUDECODEEXTRACT_TIMEOUT" in config["properties"]
        assert "CLAUDECODEEXTRACT_MAX_TURNS" in config["properties"]

    def test_config_has_example_prompt(self):
        config_path = PLUGIN_DIR / "config.json"
        config = json.loads(config_path.read_text())
        prompt = config["properties"]["CLAUDECODEEXTRACT_PROMPT"]
        assert prompt["default"] == ""
        example = prompt["examples"][0]
        assert len(example) > 50, "Example prompt should be meaningful"
        assert "markdown" in example.lower() or "Markdown" in example

    def test_templates_exist(self):
        """Template files should exist."""
        templates_dir = PLUGIN_DIR / "templates"
        assert (templates_dir / "icon.html").exists()
        assert (templates_dir / "card.html").exists()
        assert (templates_dir / "full.html").exists()

    def test_hook_skips_when_claudecode_disabled(self, tmp_path):
        code, stdout, stderr = run_hook(
            EXTRACT_HOOK,
            TEST_URL,
            None,
            cwd=tmp_path,
            env={
                **os.environ,
                "SNAP_DIR": str(tmp_path),
                "CLAUDECODE_ENABLED": "false",
                "CLAUDECODEEXTRACT_ENABLED": "true",
            },
            timeout=30,
        )
        assert code == 0, stderr
        result = parse_jsonl_output(stdout)
        assert result is not None, f"Expected JSONL output, got: {stdout}"
        assert result["status"] == "skipped"
        assert result["output_str"] == "CLAUDECODE_ENABLED=False"

    def test_hook_skips_when_disabled(self):
        """Hook should skip when CLAUDECODEEXTRACT_ENABLED=false."""
        with tempfile.TemporaryDirectory() as tmpdir:
            snap_dir = Path(tmpdir) / "snap"
            snap_dir.mkdir()
            output_dir = snap_dir / "claudecodeextract"
            output_dir.mkdir()

            env = os.environ.copy()
            env["SNAP_DIR"] = str(snap_dir)
            env["CLAUDECODEEXTRACT_ENABLED"] = "false"

            returncode, stdout, stderr = run_hook(
                EXTRACT_HOOK,
                TEST_URL,
                "test-snapshot",
                cwd=output_dir,
                env=env,
                timeout=30,
            )

            assert returncode == 0, f"Hook failed: {stderr}"
            result = parse_jsonl_output(stdout)
            assert result is not None, f"Expected JSONL output, got: {stdout}"
            assert result["status"] == "skipped"

    def test_disabled_hook_only_reflects_extra_context_without_snapshot_id_input(self):
        """A disabled hook needs no ID input and still reflects correlation fields."""
        with tempfile.TemporaryDirectory() as tmpdir:
            snap_dir = Path(tmpdir) / "snap"
            snap_dir.mkdir()
            output_dir = snap_dir / "claudecodeextract"
            output_dir.mkdir()

            env = os.environ.copy()
            env["SNAP_DIR"] = str(snap_dir)
            env["CLAUDECODEEXTRACT_ENABLED"] = "false"
            env["EXTRA_CONTEXT"] = json.dumps({"snapshot_id": "ctx-snapshot"})

            returncode, stdout, stderr = run_hook(
                EXTRACT_HOOK,
                TEST_URL,
                None,
                cwd=output_dir,
                env=env,
                timeout=30,
            )

            assert returncode == 0, f"Hook failed: {stderr}"
            assert "Missing option '--snapshot-id'" not in stderr
            result = parse_jsonl_output(stdout)
            assert result is not None, f"Expected JSONL output, got: {stdout}"
            assert result["status"] == "skipped"
            assert result["snapshot_id"] == "ctx-snapshot"

    @pytest.mark.parametrize(
        ("prompt", "key", "reason"),
        [
            (None, "", "CLAUDECODEEXTRACT_PROMPT"),
            (
                None,
                "invalid-key-for-authentication-rejection",
                "CLAUDECODEEXTRACT_PROMPT",
            ),
            (
                "  ",
                "invalid-key-for-authentication-rejection",
                "CLAUDECODEEXTRACT_PROMPT",
            ),
            ("Summarize the page.", "  ", "auth"),
        ],
    )
    def test_hook_skips_incomplete_configuration(self, tmp_path, prompt, key, reason):
        env = os.environ.copy()
        env.update(
            SNAP_DIR=str(tmp_path),
            CLAUDECODE_ENABLED="true",
            CLAUDECODEEXTRACT_ENABLED="true",
            ANTHROPIC_API_KEY=key,
            CLAUDE_CODE_OAUTH_TOKEN="  ",
        )
        env.pop("CLAUDECODEEXTRACT_PROMPT", None)
        if prompt is not None:
            env["CLAUDECODEEXTRACT_PROMPT"] = prompt
        code, stdout, stderr = run_hook(
            EXTRACT_HOOK,
            TEST_URL,
            "test-snapshot",
            cwd=tmp_path,
            env=env,
            timeout=30,
        )
        assert code == 0, stdout + stderr
        result = parse_jsonl_output(stdout)
        assert result is not None, stdout
        assert result["status"] == "skipped"
        assert reason in result["output_str"]
        assert not (tmp_path / "claudecodeextract").exists()


# Check credentials before pytest installs the session-scoped Chrome dependencies.
@pytest.mark.usefixtures(
    "installed_claude_code_prereqs",
    "ensure_claude_code_prereqs",
    "ensure_chrome_test_prereqs",
)
class TestClaudeCodeExtractIntegration:
    """Integration tests that run the full extract pipeline with real Claude Code.

    These tests require claude binary in PATH and ANTHROPIC_API_KEY or
    CLAUDE_CODE_OAUTH_TOKEN set.
    """

    def test_extract_generates_markdown_from_snapshot(self, chrome_test_url):
        """Full extract hook should read snapshot outputs and generate markdown."""
        with tempfile.TemporaryDirectory() as tmpdir:
            snap_dir = create_real_snapshot(
                Path(tmpdir),
                chrome_test_url,
                "test-extract-integration",
            )

            output_dir = snap_dir / "claudecodeextract"
            output_dir.mkdir()

            env = os.environ.copy()
            env["SNAP_DIR"] = str(snap_dir)
            env["CRAWL_DIR"] = str(Path(tmpdir) / "crawl")
            env["CLAUDECODE_ENABLED"] = "true"
            env["CLAUDECODEEXTRACT_ENABLED"] = "true"
            env["CLAUDECODEEXTRACT_PROMPT"] = json.loads(
                (PLUGIN_DIR / "config.json").read_text(),
            )["properties"]["CLAUDECODEEXTRACT_PROMPT"]["examples"][-1]
            env["CLAUDECODEEXTRACT_MODEL"] = "haiku"
            env["CLAUDECODEEXTRACT_TIMEOUT"] = "90"

            returncode, stdout, stderr = run_hook(
                EXTRACT_HOOK,
                TEST_URL,
                "test-extract-integration",
                cwd=output_dir,
                env=env,
                timeout=120,
            )

            result = parse_jsonl_output(stdout)
            assert result is not None, (
                f"No ArchiveResult in output. stderr: {stderr[:500]}"
            )
            if result["status"] == "failed":
                skip_if_claude_out_of_credits(result.get("output_str", ""))
            assert result["status"] == "succeeded", (
                f"Extract should succeed. status={result['status']}, "
                f"output={result.get('output_str', '')}, stderr: {stderr[:500]}"
            )

            # Example prompt should generate content.md with markdown from snapshot
            assert result["output_str"] == "claudecodeextract/content.md"
            assert "content.md" in result["output_files"]
            content_md = output_dir / "content.md"
            assert content_md.exists(), (
                f"Example prompt should create content.md. "
                f"Dir contents: {list(output_dir.iterdir())}"
            )
            md_text = content_md.read_text()
            assert len(md_text) > 20, "content.md should contain meaningful markdown"
            assert "example" in md_text.lower(), (
                f"content.md should contain content from the snapshot: {md_text[:300]}"
            )

    def test_extract_with_custom_prompt(self, chrome_test_url):
        """Extract hook should respect custom CLAUDECODEEXTRACT_PROMPT."""
        with tempfile.TemporaryDirectory() as tmpdir:
            snap_dir = create_real_snapshot(
                Path(tmpdir),
                chrome_test_url,
                "test-custom-prompt",
            )

            output_dir = snap_dir / "claudecodeextract"
            output_dir.mkdir()

            env = os.environ.copy()
            env["SNAP_DIR"] = str(snap_dir)
            env["CRAWL_DIR"] = str(Path(tmpdir) / "crawl")
            env["CLAUDECODE_ENABLED"] = "true"
            env["CLAUDECODEEXTRACT_ENABLED"] = "true"
            env["CLAUDECODEEXTRACT_MODEL"] = "haiku"
            env["CLAUDECODEEXTRACT_TIMEOUT"] = "90"
            env["CLAUDECODEEXTRACT_PROMPT"] = (
                "Read the dom/output.html file and extract the title. "
                "Write a JSON file named extracted.json in your output directory "
                'containing {"title": "<the title you found>"}.'
            )

            returncode, stdout, stderr = run_hook(
                EXTRACT_HOOK,
                TEST_URL,
                "test-custom-prompt",
                cwd=output_dir,
                env=env,
                timeout=120,
            )

            result = parse_jsonl_output(stdout)
            assert result is not None, f"No ArchiveResult. stderr: {stderr[:500]}"
            if result["status"] == "failed":
                skip_if_claude_out_of_credits(result.get("output_str", ""))
            assert result["status"] == "succeeded", (
                f"Custom prompt extraction should succeed: {stderr[:500]}"
            )

            # Verify the custom output file was created
            assert result["output_str"] == "claudecodeextract/extracted.json"
            assert "extracted.json" in result["output_files"]
            extracted_file = output_dir / "extracted.json"
            assert extracted_file.exists(), (
                f"Custom prompt should create extracted.json. "
                f"Dir: {list(output_dir.iterdir())}"
            )
            extracted = json.loads(extracted_file.read_text())
            assert "title" in extracted, f"Should have 'title' key: {extracted}"
            assert "example" in extracted["title"].lower(), (
                f"Title should contain 'example': {extracted['title']}"
            )


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
