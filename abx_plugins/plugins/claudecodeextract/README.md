# claudecodeextract

AI-powered content extraction plugin. Runs a user-configurable prompt against the snapshot directory using [Claude Code CLI](https://docs.anthropic.com/en/docs/claude-code), allowing Claude to read existing extractor outputs and generate new derived content.

The example prompt asks Claude to read existing extractor outputs and write a Markdown version of the page to `content.md`.

## Dependencies

| Dependency | Provided by | Notes |
|---|---|---|
| `claude` CLI | [`claudecode`](../claudecode/) plugin | Must have `CLAUDECODE_ENABLED=true` |
| `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` | Environment | One required |

## Configuration

The hook skips snapshots without a prompt or Claude Code credentials. Model, timeout and turn limits inherit the corresponding `CLAUDECODE_*` settings.

| Variable | Type | Default | Fallback | Description |
|---|---|---|---|---|
| `CLAUDECODEEXTRACT_ENABLED` | bool | `false` | — | Enable AI extraction. |
| `CLAUDECODEEXTRACT_PROMPT` | string | `""` | — | The prompt sent to Claude. Customize to extract different content. |
| `CLAUDECODEEXTRACT_TIMEOUT` | int | `120` | `CLAUDECODE_TIMEOUT` | Timeout in seconds. |
| `CLAUDECODEEXTRACT_MODEL` | string | `sonnet` | `CLAUDECODE_MODEL` | Claude model to use. |
| `CLAUDECODEEXTRACT_MAX_TURNS` | int | `50` | `CLAUDECODE_MAX_TURNS` | Max agentic turns. |

**Example prompt**
> Read all the previously extracted outputs in this snapshot directory (readability/, mercury/, defuddle/, htmltotext/, dom/, singlefile/, etc.). Using the best available source, generate a clean, well-formatted Markdown representation of the page content. Save the output as content.md in your output directory.

## Hooks

| Hook | Event | Priority | Description |
|---|---|---|---|
| `on_Snapshot__58_claudecodeextract.py` | `Snapshot` | 58 | Runs after most extractors (singlefile, readability, etc.) so their outputs are available as input. |

## Permissions / Scope

- **Read:** Any file within the snapshot directory (`SNAP_DIR`)
- **Write:** Only to its own output directory (`SNAP_DIR/claudecodeextract/`)
- The agent cannot access files outside the snapshot directory

## Output

Files are written to `SNAP_DIR/claudecodeextract/`:

| File | Description |
|---|---|
| `content.md` | Markdown output requested by the example prompt |
| `response.txt` | Raw text response from Claude |
| `session.json` | Full conversation log (JSON) |

## Usage

```bash
# Enable the extraction plugin
export CLAUDECODE_ENABLED=true
export CLAUDECODEEXTRACT_ENABLED=true
export CLAUDECODEEXTRACT_PROMPT="Write a Markdown summary to content.md."
export ANTHROPIC_API_KEY=sk-ant-...
```
