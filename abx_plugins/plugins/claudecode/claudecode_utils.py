"""
Shared utilities for Claude Code plugins.

Provides functions to spawn Claude Code CLI with appropriate system prompts
describing the crawl/snapshot directory layout and current metadata.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NotRequired, TypedDict

from abx_plugins.plugins.base.utils import load_config


CLAUDECODE_CONFIG_PATH = Path(__file__).with_name("config.json")


def _write_text_within_directory(root: Path, path: Path, content: str) -> None:
    """Write beneath root without following symlinks in the destination path."""
    root = root.resolve(strict=True)
    target = path if path.is_absolute() else root / path
    relative_target = target.absolute().relative_to(root)
    if not relative_target.parts or relative_target.name in {"", ".", ".."}:
        raise ValueError(f"Invalid output file path: {path}")

    directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in relative_target.parts[:-1]:
            try:
                os.mkdir(component, mode=0o700, dir_fd=directory_fd)
            except FileExistsError:
                pass
            child_fd = os.open(
                component,
                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=directory_fd,
            )
            os.close(directory_fd)
            directory_fd = child_fd

        file_fd = os.open(
            relative_target.name,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=directory_fd,
        )
        with os.fdopen(file_fd, "w", encoding="utf-8") as file:
            file.write(content)
    finally:
        os.close(directory_fd)


def claude_code_auth(config) -> dict[str, str]:
    """Use the same credential for the hook check and the Claude subprocess."""
    # CI can have an exhausted API key alongside a valid OAuth token. Pass
    # only one credential so the CLI cannot select a different one.
    for key in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
        value = (getattr(config, key) or "").strip()
        if value:
            return {key: value}
    return {}


def _resolve_claude_code_binary(config) -> tuple[str, dict[str, str]]:
    """Resolve Node and Claude Code through the plugin's abxpkg declarations."""
    from abxpkg import BinProvider
    from abx_plugins.plugins.base.utils import load_required_binary_from_config

    binary_environ = os.environ.copy()
    global_config = config.model_dump()
    loaded_dependencies = [
        load_required_binary_from_config(
            binary_name,
            CLAUDECODE_CONFIG_PATH,
            global_config=global_config,
            environ=binary_environ,
            install=True,
        )
        for binary_name in (
            str(config.NODE_BINARY),
            str(config.CLAUDECODE_BINARY),
        )
    ]
    if any(not loaded.loaded_abspath for loaded in loaded_dependencies):
        raise RuntimeError(
            "Claude Code dependencies did not resolve from required_binaries",
        )

    providers = [
        loaded.loaded_binprovider
        for loaded in loaded_dependencies
        if loaded.loaded_binprovider is not None
    ]
    binary_env = BinProvider.build_exec_env(
        providers=providers,
        base_env=binary_environ,
    )
    return str(loaded_dependencies[-1].loaded_abspath), binary_env


class ExtractorOutput(TypedDict):
    name: str
    files: list[str]


class SnapshotMetadata(TypedDict):
    snap_dir: str
    extractor_outputs: NotRequired[list[ExtractorOutput]]


def get_crawl_metadata(crawl_dir: Path) -> dict[str, object]:
    """Read crawl metadata from the crawl directory."""
    metadata: dict[str, object] = {
        "crawl_dir": str(crawl_dir),
    }

    # Try to read crawl metadata files
    for meta_file in ("crawl.json", "metadata.json", "config.json"):
        meta_path = crawl_dir / meta_file
        if meta_path.exists():
            try:
                metadata[meta_file] = json.loads(meta_path.read_text())
            except (json.JSONDecodeError, OSError):
                pass

    return metadata


def get_snapshot_metadata(snap_dir: Path) -> SnapshotMetadata:
    """Read snapshot metadata from the snapshot directory."""
    metadata: SnapshotMetadata = {
        "snap_dir": str(snap_dir),
    }

    # List existing extractor output directories
    if snap_dir.exists():
        extractor_dirs: list[ExtractorOutput] = []
        for item in sorted(snap_dir.iterdir()):
            if item.is_dir() and not item.name.startswith("."):
                files: list[str] = []
                try:
                    files = [f.name for f in item.iterdir() if f.is_file()]
                except OSError:
                    pass
                extractor_dirs.append(
                    {
                        "name": item.name,
                        "files": files,
                    },
                )
        metadata["extractor_outputs"] = extractor_dirs

    return metadata


def build_system_prompt(
    snap_dir: Path | None = None,
    crawl_dir: Path | None = None,
    extra_context: str = "",
) -> str:
    """Build a system prompt describing the archive environment."""
    parts = []

    parts.append(
        "You are an AI agent running inside ArchiveBox, a self-hosted web archiving tool. "
        "You have access to the filesystem and can read/write files.",
    )

    parts.append(
        "\n## Directory Layout\n"
        "ArchiveBox organizes archives in a two-level hierarchy:\n"
        "- **Crawl directory** (`CRAWL_DIR`): The top-level directory for a crawl job. "
        "Contains crawl-wide config, logs, and plugin outputs.\n"
        "- **Snapshot directory** (`SNAP_DIR`): Each URL being archived gets its own snapshot directory "
        "inside the crawl. Contains per-URL extractor outputs.\n",
    )

    if crawl_dir and crawl_dir.exists():
        crawl_meta = get_crawl_metadata(crawl_dir)
        parts.append(
            f"\n## Current Crawl\n```\nCRAWL_DIR={crawl_meta['crawl_dir']}\n```\n",
        )

    if snap_dir and snap_dir.exists():
        snap_meta = get_snapshot_metadata(snap_dir)
        parts.append(
            f"\n## Current Snapshot\n```\nSNAP_DIR={snap_meta['snap_dir']}\n```\n",
        )

        extractor_outputs = (
            snap_meta["extractor_outputs"] if "extractor_outputs" in snap_meta else []
        )
        if extractor_outputs:
            parts.append("### Extractor Outputs Available\n")
            for ext in extractor_outputs:
                file_list = ", ".join(ext["files"][:10])
                if len(ext["files"]) > 10:
                    file_list += f", ... (+{len(ext['files']) - 10} more)"
                parts.append(f"- **{ext['name']}/**: {file_list}")
            parts.append("")

    parts.append(
        "\n## Snapshot Directory Layout\n"
        "Each snapshot directory contains subdirectories for each extractor plugin:\n"
        "```\n"
        "<snap_dir>/\n"
        "  favicon/           # Favicon files\n"
        "  screenshot/        # Full-page screenshot PNG\n"
        "  dom/               # Raw DOM HTML dump\n"
        "  singlefile/        # SingleFile self-contained HTML\n"
        "  readability/       # Readability article extraction (content.html, content.txt, article.json)\n"
        "  mercury/           # Mercury parser extraction\n"
        "  defuddle/          # Defuddle extraction\n"
        "  htmltotext/        # HTML-to-text conversion\n"
        "  wget/              # wget mirror of the page\n"
        "  media/             # Media files (youtube-dl)\n"
        "  pdf/               # PDF rendering of the page\n"
        "  headers/           # HTTP headers\n"
        "  hashes/            # File hashes (Merkle tree)\n"
        "  ...\n"
        "```\n",
    )

    if extra_context:
        parts.append(f"\n## Additional Instructions\n{extra_context}\n")

    return "\n".join(parts)


def run_claude_code(
    prompt: str,
    work_dir: str | Path,
    system_prompt: str = "",
    timeout: int = 120,
    max_turns: int = 50,
    model: str = "sonnet",
    allowed_tools: list[str] | None = None,
    json_schema: dict[str, object] | None = None,
    isolated: bool = False,
    session_log_path: str | Path | None = None,
) -> tuple[str, str, int]:
    """
    Run Claude Code CLI with the given prompt and configuration.

    Args:
        isolated: Run with no settings sources or MCP configuration and with
            temporary HOME/XDG directories while retaining environment auth.
        session_log_path: If set, save the full session conversation log
            as JSON to this path.

    Returns: (stdout, stderr, returncode)
    """
    config = load_config(CLAUDECODE_CONFIG_PATH, hydrate_binaries=False)
    try:
        binary, binary_env = _resolve_claude_code_binary(config)
    except Exception as err:
        return "", f"Claude Code dependency resolution failed: {err}", 1

    cmd = [binary]

    # Add print flag for non-interactive output
    cmd.extend(["--print"])

    if isolated:
        cmd.extend(
            [
                "--no-session-persistence",
                "--disable-slash-commands",
                "--no-chrome",
                "--setting-sources",
                "",
                "--strict-mcp-config",
            ],
        )

    # Add model
    cmd.extend(["--model", model])

    # Add max turns
    cmd.extend(["--max-turns", str(max_turns)])

    # Add system prompt
    if system_prompt:
        cmd.extend(["--system-prompt", system_prompt])

    # Add allowed tools (restrict to safe tools by default)
    if allowed_tools is not None:
        available_tools = sorted({tool.split("(", 1)[0] for tool in allowed_tools})
        cmd.extend(["--tools", ",".join(available_tools)])
        for tool in allowed_tools:
            cmd.extend(["--allowedTools", tool])
    else:
        # Default: allow read, write, and bash (no destructive tools)
        cmd.extend(["--tools", "Bash,Read,Write"])
        cmd.extend(["--allowedTools", "Read"])
        cmd.extend(["--allowedTools", "Write"])
        cmd.extend(["--allowedTools", "Bash(cat:*)"])
        cmd.extend(["--allowedTools", "Bash(ls:*)"])
        cmd.extend(["--allowedTools", "Bash(find:*)"])
        cmd.extend(["--allowedTools", "Bash(head:*)"])
        cmd.extend(["--allowedTools", "Bash(tail:*)"])
        cmd.extend(["--allowedTools", "Bash(wc:*)"])

    # Use JSON output to capture the conversation messages (prompt + responses).
    # Note: this captures the message-level log, not a full tool-use transcript.
    if session_log_path or json_schema:
        cmd.extend(["--output-format", "json"])
    if json_schema:
        cmd.extend(["--json-schema", json.dumps(json_schema, separators=(",", ":"))])

    # Add the prompt
    cmd.extend(["--", prompt])

    # Filter out sensitive env vars to avoid leaking secrets into the agent session
    DENIED_ENV_VARS = {
        # Secrets and credentials that should not be passed to the agent
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITLAB_TOKEN",
        "DATABASE_URL",
        "DB_PASSWORD",
        "DB_PASS",
        "SECRET_KEY",
        "DJANGO_SECRET_KEY",
        "SMTP_PASSWORD",
        "EMAIL_PASSWORD",
        "TWOCAPTCHA_API_KEY",
        "API_KEY_2CAPTCHA",
        "OPENAI_API_KEY",
        "COOKIES_FILE",
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
        "GPG_AGENT_INFO",
    }
    env = {k: v for k, v in binary_env.items() if k not in DENIED_ENV_VARS}

    env.update(claude_code_auth(config))

    print(
        f"[*] Model: {model}, Max turns: {max_turns}, Timeout: {timeout}s",
        file=sys.stderr,
    )

    try:
        with tempfile.TemporaryDirectory(prefix="archivebox-claude-home-") as home:
            if isolated:
                env["HOME"] = home
                env["XDG_CONFIG_HOME"] = str(Path(home) / "config")
                env["XDG_CACHE_HOME"] = str(Path(home) / "cache")
                env["XDG_DATA_HOME"] = str(Path(home) / "data")
            subprocess_cwd = home if isolated else str(work_dir)
            print(f"[*] Running Claude Code in {subprocess_cwd}...", file=sys.stderr)
            result = subprocess.run(
                cmd,
                cwd=subprocess_cwd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )

        # Save session log if requested
        if (session_log_path or json_schema) and result.stdout:
            if session_log_path:
                try:
                    _write_text_within_directory(
                        Path(work_dir),
                        Path(session_log_path),
                        result.stdout,
                    )
                    print(
                        f"[+] Session log saved to {session_log_path}",
                        file=sys.stderr,
                    )
                    print(result.stdout, file=sys.stderr)
                except (OSError, ValueError) as e:
                    print(f"[!] Failed to save session log: {e}", file=sys.stderr)

            # When using JSON output format, the text response is embedded in the JSON
            # Extract it for the caller
            text_response = ""
            try:
                session_data = json.loads(result.stdout)
                if isinstance(session_data, list):
                    # Extract assistant text from conversation messages
                    for msg in session_data:
                        if "role" in msg and msg["role"] == "assistant":
                            content = msg["content"] if "content" in msg else []
                            if isinstance(content, list):
                                for block in content:
                                    if (
                                        isinstance(block, dict)
                                        and "type" in block
                                        and block["type"] == "text"
                                    ):
                                        text_response += (
                                            str(block["text"])
                                            if "text" in block
                                            else ""
                                        )
                            elif isinstance(content, str):
                                text_response += content
                elif isinstance(session_data, dict):
                    # A structured CLI error is a failed run even when the
                    # process returned successfully and wrote a session log.
                    if session_data.get("is_error"):
                        return (
                            "",
                            str(
                                session_data.get("result")
                                or result.stderr
                                or "Claude Code failed",
                            ),
                            1,
                        )
                    if json_schema and isinstance(
                        session_data.get("structured_output"),
                        dict,
                    ):
                        text_response = json.dumps(session_data["structured_output"])
                    else:
                        text_response = (
                            str(session_data["result"])
                            if "result" in session_data
                            else result.stdout
                        )
            except (json.JSONDecodeError, KeyError):
                text_response = result.stdout

            return text_response, result.stderr, result.returncode

        return result.stdout, result.stderr, result.returncode
    except subprocess.TimeoutExpired:
        return "", f"Claude Code timed out after {timeout} seconds", 1
    except FileNotFoundError:
        return "", f"Claude Code binary not found: {binary}", 1
    except Exception as e:
        return "", f"{type(e).__name__}: {e}", 1
