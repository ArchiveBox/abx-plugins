#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""
Extract or transform snapshot content using Claude Code AI agent.

Resolves the Claude Code CLI through the claudecode plugin's required binaries.
Runs a user-configurable prompt against the snapshot directory,
allowing Claude to read existing extractor outputs and generate
new derived content.

Usage: on_Snapshot__84_claudecodeextract.py --url=<url>
Output: Creates claudecodeextract/ directory with AI-generated output files

Environment variables:
    CLAUDECODEEXTRACT_ENABLED: Enable AI extraction (default: false)
    CLAUDECODEEXTRACT_PROMPT: Custom prompt for extraction
    CLAUDECODEEXTRACT_TIMEOUT: Timeout in seconds (default: 120)
    CLAUDECODEEXTRACT_MODEL: Claude model to use (default: inherits CLAUDECODE_MODEL, which defaults to sonnet)
    CLAUDECODEEXTRACT_MAX_TURNS: Max agentic turns (default: 50)
    ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN: Claude Code auth
"""

import sys
from tempfile import TemporaryDirectory
from pathlib import Path

import rich_click as click

# Add parent directory to path for imports
from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    load_config,
)
from abx_plugins.plugins.claudecode.claudecode_utils import (
    build_system_prompt,
    claude_code_auth,
    run_claude_code,
)


# Extractor metadata
PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = load_config(hydrate_binaries=False, hydrate_user_agent=False)
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
CRAWL_DIR = Path(CONFIG.CRAWL_DIR or SNAP_DIR.parent).resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True, help="URL being archived")
@click.option(
    "--snapshot-id",
    default="",
    help="Snapshot UUID for the cleanup/extraction task",
)
def main(url: str, snapshot_id: str):
    """Extract or transform content using Claude Code AI agent."""

    try:
        if not CONFIG.CLAUDECODEEXTRACT_ENABLED:
            print(
                "Skipping Claude Code extraction (CLAUDECODEEXTRACT_ENABLED=False)",
                file=sys.stderr,
            )
            emit_archive_result_record("skipped", "CLAUDECODEEXTRACT_ENABLED=False")
            sys.exit(0)

        if not CONFIG.CLAUDECODE_ENABLED:
            emit_archive_result_record("skipped", "CLAUDECODE_ENABLED=False")
            return

        # Enabling a plugin alone must never authorize an agent task.
        user_prompt = (CONFIG.CLAUDECODEEXTRACT_PROMPT or "").strip()
        if not user_prompt:
            emit_archive_result_record("skipped", "CLAUDECODEEXTRACT_PROMPT not set")
            return
        if not claude_code_auth(CONFIG):
            emit_archive_result_record("skipped", "Claude Code auth not set")
            return

        print("Claude Code extraction started", file=sys.stderr, flush=True)
        # Get configuration
        timeout = int(CONFIG.CLAUDECODEEXTRACT_TIMEOUT)
        model = str(CONFIG.CLAUDECODEEXTRACT_MODEL)
        max_turns = int(CONFIG.CLAUDECODEEXTRACT_MAX_TURNS)

        # Previous attempts may have left valid files in OUTPUT_DIR. Only
        # publish files written by this invocation after Claude exits cleanly.
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=OUTPUT_DIR) as temporary:
            stage = Path(temporary)
            # Build system prompt with snapshot context
            system_prompt = build_system_prompt(
                snap_dir=SNAP_DIR,
                crawl_dir=CRAWL_DIR,
                extra_context=(
                    f"You are processing the snapshot for URL: {url}\n"
                    f"Snapshot ID: {snapshot_id}\n\n"
                    f"Snapshot directory (your working directory): {SNAP_DIR}\n"
                    f"Your output directory: {stage}\n\n"
                    "## Scope & Permissions\n"
                    f"You may READ any files within the snapshot directory: {SNAP_DIR}\n"
                    f"You may CREATE and UPDATE files inside your output directory: {stage}\n"
                    "Do NOT modify source extractor outputs outside your output directory.\n"
                    "Do NOT print output to stdout instead of writing files.\n\n"
                    "## Required Deliverable\n"
                    "You must complete the task exactly as requested in the user prompt.\n"
                    "Do not merely describe the output in your response. You must use the Write tool to create the file or files themselves.\n"
                    "Before finishing, verify the output file or files exist and are non-empty by reading them or listing them from the filesystem.\n\n"
                    "CRITICAL RESTRICTION: You MUST NOT read from or write to any path "
                    f"outside of {SNAP_DIR}. Do not use absolute paths to other directories. "
                    "Do not use .. to escape the snapshot directory."
                ),
            )

            # Compose the full prompt
            full_prompt = (
                f"URL being archived: {url}\n\n"
                f"Your output directory (save files here): {stage}\n\n"
                f"Task:\n{user_prompt}\n\n"
            )

            # Run Claude Code
            stdout, stderr, returncode = run_claude_code(
                prompt=full_prompt,
                work_dir=SNAP_DIR,
                system_prompt=system_prompt,
                timeout=timeout,
                max_turns=max_turns,
                model=model,
                allowed_tools=[
                    "Read",
                    "Write",
                    "Bash(cat:*)",
                    "Bash(ls:*)",
                    "Bash(find:*)",
                    "Bash(head:*)",
                    "Bash(tail:*)",
                    "Bash(wc:*)",
                ],
                session_log_path=OUTPUT_DIR / "session.json",
            )

            if stderr:
                print(stderr, file=sys.stderr)

            # Save Claude's response
            if stdout:
                response_path = OUTPUT_DIR / "response.txt"
                response_path.write_text(stdout, encoding="utf-8")

            if returncode != 0:
                error_detail = (
                    stderr.strip().split("\n")[-1] if stderr else f"exit={returncode}"
                )
                emit_archive_result_record(
                    "failed",
                    f"Claude Code failed: {error_detail}",
                )
                sys.exit(1)

            output_files = []
            for file in sorted(stage.rglob("*")):
                relative = file.relative_to(stage)
                if relative.as_posix() in {"session.json", "response.txt"}:
                    continue
                if not file.is_file() or not file.stat().st_size:
                    continue
                destination = OUTPUT_DIR / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                file.replace(destination)
                output_files.append(relative.as_posix())

        if not output_files:
            emit_archive_result_record("noresults", "No output files generated")
            return

        primary = "content.md" if "content.md" in output_files else output_files[0]
        emit_archive_result_record(
            "succeeded",
            f"{PLUGIN_DIR}/{primary}",
            output_files=output_files,
        )

    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        print(f"ERROR: {error}", file=sys.stderr)
        emit_archive_result_record("failed", error)
        sys.exit(1)


if __name__ == "__main__":
    main()
