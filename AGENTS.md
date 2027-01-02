# abx-plugins Agent Guide

`abx-plugins` contains standalone plugin hook scripts and config schemas used by `abx-dl` and ArchiveBox. Keep this repo on `main`.

## Shared Standards

- **Code Review Rules** — Apply the [monorepo Shared Standards](https://github.com/ArchiveBox/monorepo/blob/main/AGENTS.md#shared-standards), all applicable `AGENTS.md` files and the [ArchiveBox Plugin Specification](https://github.com/ArchiveBox/ArchiveBox/blob/dev/docs/ArchiveBox-Plugin-Specification.md). **Every violation is P0 and must be fixed before merge.** Cite the changed line or PR description, explain WHY it matters and specify the required correction.
- Use the single canonical checkout. Never create extra worktrees or duplicate clones. Before editing, read this guide and any local workspace guide, check the branch and inspect local changes.
- Read `README.md` for the plugin contract, hook lifecycle, `config.json` schema, and test commands.
- Use `uv` and `uv run` for Python commands. Do not use system `python`, direct `.venv/bin/python`, or `pip` commands.
- **Never invent new terminology, names or high-level labels.** Preserve established spelling and capitalization across code, UI, config, filenames, test filenames and test names. Reuse or extend existing schemas and follow the repo’s implementation patterns. Use existing helper APIs, fixtures, scripts and CLI commands.
- Keep edits focused and minimal. Never introduce redundant aliases or unnecessary wrappers, shims or abstraction layers.
- Trace root causes from observed behavior. Every time you are tempted to add a retry, timeout, or fallback branch, ask if we can go a level or two deeper and prevent the underlying issue from happening in the first place. Don't assume existing code is a constraint we must work around, you are free to question upstream design decisions and propose improvements to avoid adding downstream complexity. Remember we don't care about Python API or plugin compat at all, do not add unnecessary defensiveness or compat code. We only need compat across published stable versions (no compat within dev is needed).
- **Always write WHY comments around complex code.** Explain the constraint or tradeoff and why you ruled out alternatives. Exclude comments and docstrings from line counts and diff size limits.

- Start behavior fixes with a failing test when a test is requested or practical. Do not weaken tests or assertions, skip tests, xfail tests, or accept flaky behavior.
- For tests and verification, use real hook scripts, CLI commands, installs, browsers, subprocesses, files, URLs or `pytest-httpserver`, and existing fixtures. Never bypass user-facing flows. Never use mocks, monkeypatches, fakes or simulations, including for handlers, binaries, hooks or buses.
- Assert the actual exit codes, JSONL records, output files, config hydration, filesystem contents, field values, and side effects.
- Verify the full workflow through the same UI or CLI a user would use, with live sites and real data. Never use placeholders such as example.com, invented people or contrived examples. Never piece together a substitute from separate commands, browser sessions, hooks or saved outputs. Diagnose failures and rerun the workflow. Report blocked workflows as unverified.
- **Run all snapshot plugins for every archiving demo, capture verification and plugin change.** Archive multiple randomly chosen live URLs from Hacker News, even for changes to one plugin or none. Wait for completion, inspect saved outputs, report failures and skips, and use that run for all results, screenshots and demos.
- **Screenshots are mandatory for every change without exception**, including backend, CLI, tests, configuration, documentation and rules. Before pushing any batch, opening a PR or reporting completion, show the user inspected screenshots of the change working. If taking a screenshot fails, troubleshoot and retry until you get it. Switch tools if needed. Never substitute other evidence.
- **Capture the running app, browser, device or terminal directly.** Show the actual UI for UI changes. Never fabricate or reconstruct screenshots, even from real output. No `termshot`, generated images, mockups, composites or scripts that recreate a display.
- **For logs, take a screenshot of the real terminal window showing verbatim application output.** Trigger the changed application through its normal UI, CLI or public API with real data. Show only logs it naturally emits while receiving and handling the action. Never retype, reformat, splice, simulate or add output.
- Open and visually inspect every screenshot at its captured size before showing it. Check correctness, alignment of text and icons, spacing, contrast, readability, clipping, overlap, missing assets, loading states and rendering glitches. Fix problems, recapture and inspect again.

- Never open a PR, including a draft, without an explicit user request.
- Plugins can supply database migrations in `abx_plugins/plugins/*/app/migrations/`. Never push a migration, schema change or persistent index directly to `main`. Include these changes in a PR and explain their benefit. The same PR can include the related feature or fix. Wait for the user’s review and explicit approval before merging or publishing. General feature or performance requests do not authorize these changes.
- **Every PR description must start with WHY the change is needed.** Explain the alternatives actually considered and why you chose this approach. Include relevant reasoning from WHY comments and links to related issues, code or references. Embed inspected workflow screenshots directly beside the behavior they demonstrate and verify they render. Never add “Validation” or “Evidence” sections.

## Development Setup

```bash
set -euo pipefail
uv sync --inexact
uv run --no-sync --no-sources python - <<'PY'
from pathlib import Path

import abx_plugins

repo = Path.cwd().resolve()
package = Path(abx_plugins.__file__).resolve().parent
plugins = {path.name for path in (package / "plugins").iterdir() if path.is_dir()}
assert package.is_relative_to(repo)
assert {"base", "chrome", "hashes", "title", "wget"} <= plugins
PY
```

## User-Facing Setup

Run a plugin hook directly:

```bash
set -euo pipefail
output_dir="$(mktemp -d)"
trap 'rm -rf -- "$output_dir"' EXIT
cp README.md "$output_dir/README.md"
(cd "$output_dir" && uv run --project "$OLDPWD" --no-sync --no-sources \
  bash -c 'exec "$1" --url=https://github.com/ArchiveBox/abx-plugins' bash \
  "$OLDPWD/abx_plugins/plugins/hashes/on_Snapshot__93_hashes.py" \
  >result.jsonl)
grep -q '"status": "succeeded"' "$output_dir/result.jsonl"
test -s "$output_dir/hashes/hashes.json"
```

## Basic Usage

Inspect plugin config and hooks:

```bash
set -euo pipefail
test -d abx_plugins/plugins/title
uv run --no-sync --no-sources python -m json.tool abx_plugins/plugins/chrome/config.json >/dev/null
test -x abx_plugins/plugins/title/on_Snapshot__54_title.js
```

Check that `load_config` preserves `ABXPKG_LIB_DIR` and that the title hook exists.

```bash
set -euo pipefail
uv run --no-sync --no-sources python - <<'PY'
import tempfile
from pathlib import Path

from abx_plugins.plugins.base.utils import BASE_CONFIG_PATH, load_config

lib_dir = Path(tempfile.mkdtemp()) / "lib"
config = load_config(
    BASE_CONFIG_PATH,
    global_config={"ABXPKG_LIB_DIR": str(lib_dir)},
    environ={},
    hydrate_binaries=False,
)
assert config.ABXPKG_LIB_DIR == str(lib_dir)
assert Path("abx_plugins/plugins/title/on_Snapshot__54_title.js").is_file()
PY
```

Run JS syntax checks for edited hook scripts:

```bash
set -euo pipefail
node -c abx_plugins/plugins/chrome/chrome_utils.js
node -c abx_plugins/plugins/title/on_Snapshot__54_title.js
```

## Hook Rules

- Each plugin owns its dependencies, SDK imports, requests, decisions, rules, output parsing and presentation. Hooks must run independently of ArchiveBox and `abx-dl`. Never special-case individual plugins in ArchiveBox, `abx-dl`, `abxpkg` or `base`. Never import a plugin or its SDK there, even lazily, or branch on its name, settings, service, filenames or output paths. Use existing discovery, hook and presentation contracts.
- Never mention a specific plugin by name in `base`. The same rule applies to ArchiveBox, `abx-dl` and `abxpkg`. Document optional use of another plugin’s saved output. Validate it locally and handle missing or malformed data without running that plugin. Disabled plugins must make no external requests.
- For every plugin change, inspect ArchiveBox, `abx-dl`, `abxpkg` and `base` for violations. Verify independent and disabled operation. Update the gallery scenario and inspect desktop, tablet and mobile screenshots of the saved result in action. Never substitute settings screens or failed captures.
- Every plugin must have `config.json` declaring user-facing settings, `conftest.py`-based pytest tests under `tests/test_*.py` and a `screenshot.json` gallery scenario.
- Follow the [workspace plugin rules](https://github.com/ArchiveBox/monorepo/blob/main/AGENTS.md#1-plugin-isolation). Declare plugin dependencies through `required_plugins` and binary dependencies through `required_binaries`.
- Plugins inherit config from `required_plugins`; do not duplicate config already provided by dependencies.
- Honor `hooks.<action>.after` dependencies among selected hooks. Order ready hooks by numeric order, then filename.
- Foreground hooks block later work.
- Background hooks are programmatically distinct only by `bg`, never by `daemon` or `finite` filename text.
- Background hooks signal readiness by flushing a newline-terminated `{"type":"Process","status":"ready"}` record to stdout when the next hook can start. A successful or skipped exit also releases the wait. Other output does not signal readiness.
- Snapshot hooks emit JSONL records on stdout after any background readiness line, and diagnostics on stderr.
- Plugins using Chrome must use `chrome_utils.js`. Never open independent browser connections.
- Chrome snapshot hooks must select the page from the persisted `target_id.txt`. Never infer it from the active tab, last tab or URL. Hooks that read the settled page must also require the completed `navigation.json` marker.
