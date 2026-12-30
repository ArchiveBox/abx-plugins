#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""
Clean up redundant/duplicate snapshot outputs using Claude Code AI agent.

Runs near the end of the snapshot pipeline (priority 92, before hashes at 93)
to analyze all extractor outputs, identify duplicates and redundant files,
and keep only the best version of each.

Resolves the Claude Code CLI through the claudecode plugin's required binaries.

Usage: on_Snapshot__92_claudecodecleanup.py --url=<url>
Output: Creates claudecodecleanup/ directory with cleanup_report.txt

Environment variables:
    CLAUDECODECLEANUP_ENABLED: Enable AI cleanup (default: false)
    CLAUDECODECLEANUP_PROMPT: Custom prompt for cleanup behavior
    CLAUDECODECLEANUP_TIMEOUT: Timeout in seconds (default: 180)
    CLAUDECODECLEANUP_MODEL: Claude model to use (default: inherits CLAUDECODE_MODEL, which defaults to sonnet)
    CLAUDECODECLEANUP_MAX_TURNS: Max agentic turns (default: 50)
    ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN: Claude Code auth
"""

import sys
import json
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
from abx_plugins.plugins.claudecodecleanup.cleanup_utils import (
    apply_cleanup_deletions,
    build_cleanup_inventory_with_capabilities,
    ensure_owned_output_dir,
    validate_snapshot_ledger,
    write_owned_output_file,
)


# Extractor metadata
PLUGIN_DIR = Path(__file__).resolve().parent.name
CONFIG = load_config(hydrate_binaries=False, hydrate_user_agent=False)
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
CRAWL_DIR = Path(CONFIG.CRAWL_DIR or SNAP_DIR.parent).resolve()
OUTPUT_DIR = SNAP_DIR / PLUGIN_DIR
# NOTE: OUTPUT_DIR is created after building the system prompt so that
# get_snapshot_metadata() doesn't list our own empty dir as an extractor output

DELETION_PLAN_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "delete_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Opaque deletion ids present in the supplied inventory.",
        },
        "report": {
            "type": "string",
            "description": "Concise cleanup decision report under 500 words.",
        },
    },
    "required": ["delete_ids", "report"],
    "additionalProperties": False,
}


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
    """Clean up redundant snapshot outputs using Claude Code AI agent."""

    try:
        if not CONFIG.CLAUDECODECLEANUP_ENABLED:
            print(
                "Skipping Claude Code cleanup (CLAUDECODECLEANUP_ENABLED=False)",
                file=sys.stderr,
            )
            emit_archive_result_record("skipped", "CLAUDECODECLEANUP_ENABLED=False")
            sys.exit(0)

        if not CONFIG.CLAUDECODE_ENABLED:
            emit_archive_result_record("skipped", "CLAUDECODE_ENABLED=False")
            return

        # Enabling a plugin alone must never authorize an agent task.
        user_prompt = (CONFIG.CLAUDECODECLEANUP_PROMPT or "").strip()
        if not user_prompt:
            emit_archive_result_record("skipped", "CLAUDECODECLEANUP_PROMPT not set")
            return
        if not claude_code_auth(CONFIG):
            emit_archive_result_record("skipped", "Claude Code auth not set")
            return

        print("Claude Code cleanup started", file=sys.stderr, flush=True)
        _snap_dir, allowed_directories = validate_snapshot_ledger(
            SNAP_DIR,
            snapshot_id,
            url,
        )

        # Get configuration
        timeout = int(CONFIG.CLAUDECODECLEANUP_TIMEOUT)
        model = str(CONFIG.CLAUDECODECLEANUP_MODEL)
        max_turns = int(CONFIG.CLAUDECODECLEANUP_MAX_TURNS)

        # Build system prompt with snapshot context
        system_prompt = build_system_prompt(
            snap_dir=SNAP_DIR,
            crawl_dir=CRAWL_DIR,
            extra_context=(
                f"You are performing cleanup on the snapshot for URL: {url}\n"
                f"Snapshot ID: {snapshot_id}\n\n"
                f"Snapshot directory (your working directory): {SNAP_DIR}\n"
                f"Your output directory: {OUTPUT_DIR}\n\n"
                "## Scope & Permissions\n"
                "You have no filesystem or shell tools. Decide only from the supplied "
                "inventory and return the required structured deletion plan. ArchiveBox "
                "will validate and apply safe relative paths.\n\n"
                "## Invariants\n"
                "- Never request hashes/, claudecodecleanup/, JSON metadata, or process-control files.\n"
                "- Every delete_ids item must be an opaque id from FILE_METADATA or EMPTY_DIRECTORIES.\n"
                "- Finish with a concise, non-empty report even when nothing should be removed."
            ),
        )

        # Create output dir after system prompt is built (so it's not listed as an extractor)
        ensure_owned_output_dir(SNAP_DIR, OUTPUT_DIR)

        inventory, capabilities = build_cleanup_inventory_with_capabilities(
            SNAP_DIR,
            OUTPUT_DIR,
            allowed_directories=allowed_directories,
        )

        # Compose the full prompt
        full_prompt = (
            f"URL being archived: {url}\n\n"
            f"Task:\n{user_prompt}\n\n"
            f"Deterministic snapshot inventory:\n{inventory}\n\n"
            "Return the structured deletion plan and report."
        )

        stdout, stderr, returncode = run_claude_code(
            prompt=full_prompt,
            work_dir=OUTPUT_DIR,
            system_prompt=system_prompt,
            timeout=timeout,
            max_turns=max_turns,
            model=model,
            allowed_tools=[],
            json_schema=DELETION_PLAN_SCHEMA,
            isolated=True,
            session_log_path=OUTPUT_DIR / "session.json",
        )

        if stderr:
            print(stderr, file=sys.stderr)

        if returncode != 0:
            error_detail = (
                stderr.strip().split("\n")[-1] if stderr else f"exit={returncode}"
            )
            emit_archive_result_record("failed", f"Claude Code failed: {error_detail}")
            sys.exit(1)

        plan = json.loads(stdout)
        requested_ids = plan["delete_ids"]
        report = str(plan["report"]).strip()
        if not report:
            raise ValueError("Claude Code returned an empty cleanup report")
        deleted_paths = apply_cleanup_deletions(
            SNAP_DIR,
            OUTPUT_DIR,
            snapshot_id,
            url,
            capabilities,
            requested_ids,
        )
        applied = "\n".join(f"- {path}" for path in deleted_paths) or "- None"
        final_report = f"{report}\n\nApplied deletions:\n{applied}\n"
        write_owned_output_file(SNAP_DIR, OUTPUT_DIR, "response.txt", final_report)
        write_owned_output_file(
            SNAP_DIR,
            OUTPUT_DIR,
            "cleanup_report.txt",
            final_report,
        )

        # Check for cleanup report
        report_path = OUTPUT_DIR / "cleanup_report.txt"
        if report_path.exists():
            report_size = report_path.stat().st_size
            print(f"[+] Cleanup report: {report_size} bytes", file=sys.stderr)
            emit_archive_result_record("succeeded", f"{PLUGIN_DIR}/cleanup_report.txt")
        else:
            emit_archive_result_record("failed", "cleanup_report.txt was not created")
            sys.exit(1)

        sys.exit(0)

    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        print(f"ERROR: {error}", file=sys.stderr)
        emit_archive_result_record("failed", error)
        sys.exit(1)


if __name__ == "__main__":
    main()
