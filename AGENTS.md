# abx-plugins Agent Guide

`abx-plugins` contains standalone plugin hook scripts and config schemas used by `abx-dl` and ArchiveBox. Keep this repo on `main`.

## Shared Standards

- **Code Review Rules** — **Every violation is P0 and must be fixed before merge.** This applies to every rule below, the [monorepo Shared Standards](https://github.com/ArchiveBox/monorepo/blob/main/AGENTS.md#shared-standards), all applicable `AGENTS.md` files and the [ArchiveBox Plugin Specification](https://github.com/ArchiveBox/ArchiveBox/blob/dev/docs/ArchiveBox-Plugin-Specification.md). For each violation, cite the changed line or PR description, explain WHY it matters and specify the required correction.
  - Never invent terminology, names or high-level labels. Never introduce naming drift, redundant aliases or duplicate schemas. Reuse existing helpers and fixtures. Preserve established spelling and capitalization across code, UI, config, filenames, test filenames and test names. Complex logic must have WHY comments explaining constraints, tradeoffs and alternatives.
  - Every PR description must start with WHY the change is needed, explain alternatives considered and the choice made, link relevant issues, code or references and embed inspected screenshots of the real workflow, including CLI and backend changes. Put results beside the behavior they demonstrate. Never add “Validation” or “Evidence” sections.
  - Use real end-to-end tests with existing fixtures and user-facing paths. Never use mocks or fakes, weaken assertions or skip tests. Verify actual outputs and side effects. Migrations, database schema changes and persistent indexes require a separate PR and explicit approval.
  - Never mention or special-case individual plugins in ArchiveBox, `abx-dl`, `abxpkg` or the `base` plugin. Never import a specific plugin or its SDK, even lazily, or branch on its name, settings, service, filenames or output paths. Each plugin must own its dependencies, requests, decisions, parsing and presentation. Use generic discovery, hooks and presentation contracts. Only share service-independent helpers used by multiple plugins in `base`.
  - Hooks must run independently of ArchiveBox and `abx-dl`, handle missing or malformed optional outputs without running another plugin and make no external requests when disabled. Follow the specification for `required_plugins`, hook ordering, readiness, stdout JSONL and stderr diagnostics.
  - Every plugin must have `config.json`, `conftest.py`-based pytest tests under `tests/test_*.py` and a `screenshot.json` gallery scenario. Include desktop, tablet and mobile screenshots showing the working result from a completed all-plugin run on multiple live URLs from Hacker News. Never substitute settings screens or failed captures.
  - Plugins using Chrome must use `chrome_utils.js`. Select the Snapshot page by persisted `target_id.txt` and require completed `navigation.json` before reading the settled page. Never open independent browser connections or select a page by active tab, last tab or URL.

- Use the single canonical checkout. Never create extra worktrees or duplicate clones. Before editing, read this guide and any local workspace guide, check the branch and inspect local changes.
- Read `README.md` for the plugin contract, hook lifecycle, `config.json` schema, and test commands.
- Use `uv` and `uv run` for Python commands. Do not use system `python`, direct `.venv/bin/python`, or `pip` commands.
- **Never invent new terminology, names or high-level labels.** Reuse or extend existing schemas and follow the repo’s naming and implementation patterns. Use existing helper APIs, fixtures, scripts and CLI commands.
- Keep edits focused and minimal. Do not add wrappers, shims, aliases, layers of naming drift, or extra abstraction layers unless absolutely required.
- Trace root causes from observed behavior. Every time you are tempted to add a retry, timeout, or fallback branch, ask if we can go a level or two deeper and prevent the underlying issue from happening in the first place. Don't assume existing code is a constraint we must work around, you are free to question upstream design decisions and propose improvements to avoid adding downstream complexity. Remember we don't care about Python API or plugin compat at all, do not add unnecessary defensiveness or compat code. We only need compat across published stable versions (no compat within dev is needed).
- **Always write WHY comments around complex code.** Explain the constraint or tradeoff and why you ruled out alternatives. Exclude comments and docstrings from line counts and diff size limits.

- Start behavior fixes with a failing test when a test is requested or practical. Do not weaken tests or assertions, skip tests, xfail tests, or accept flaky behavior.
- For tests and verification, use real hook scripts, CLI commands, installs, browsers, subprocesses, files, URLs or `pytest-httpserver`, and existing fixtures. Never bypass user-facing flows. Never use mocks, monkeypatches, fakes or simulations, including for handlers, binaries, hooks or buses.
- Assert the actual exit codes, JSONL records, output files, config hydration, filesystem contents, field values, and side effects.
- Verify the full workflow through the same UI or CLI a user would use, with live sites and real data. Never use placeholders such as example.com, invented people or contrived examples. Never piece together a substitute from separate commands, browser sessions, hooks or saved outputs. Diagnose failures and rerun the workflow. Report blocked workflows as unverified.
- **Run all snapshot plugins for every archiving demo, capture verification and plugin change.** Archive multiple randomly chosen live URLs from Hacker News, even for changes to one plugin or none. Wait for completion, inspect saved outputs, report failures and skips, and use that run for all results, screenshots and demos. Opening a persona alone skips crawl setup.
- **Screenshots are mandatory for every change without exception**, including backend, CLI, tests, configuration, documentation and rules. Before pushing any batch, opening a PR or reporting completion, show the user inspected screenshots of the change working. If taking a screenshot fails, troubleshoot and retry until you get it. Switch tools if needed. Never substitute other evidence.
- **Capture the running app, browser, device or terminal directly.** Show the actual UI for UI changes. Never fabricate or reconstruct screenshots, even from real output. No `termshot`, generated images, mockups, composites or scripts that recreate a display.
- **For logs, take a screenshot of the real terminal window showing verbatim application output.** Trigger the changed application through its normal UI, CLI or public API with real data. Show only logs it naturally emits while receiving and handling the action. Never retype, reformat, splice, simulate or add output.
- Open and visually inspect every screenshot at its captured size before showing it. Check correctness, alignment of text and icons, spacing, contrast, readability, clipping, overlap, missing assets, loading states and rendering glitches. Fix problems, recapture and inspect again.

- Never open a PR, including a draft, without an explicit user request.
- Plugins can supply database migrations in `abx_plugins/plugins/*/app/migrations/`. Never push a migration, schema change or persistent index directly to `main`. Each requires a separate PR explaining the benefit. Wait for the user’s review and explicit approval before merging or publishing. General feature or performance requests do not authorize these changes.
- **Every PR description** must explain the need for the change, the alternatives actually considered and why you chose this approach. Include relevant reasoning from WHY comments. Embed the inspected workflow screenshots directly in the description and verify they render.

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
printf 'hello\n' >"$output_dir/output.html"
(cd "$output_dir" && uv run --project "$OLDPWD" --no-sync --no-sources \
  bash -c 'exec "$1" --url=https://example.com' bash \
  "$OLDPWD/abx_plugins/plugins/hashes/hooks/on_Snapshot__93_hashes.py" \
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
test -x abx_plugins/plugins/title/hooks/on_Snapshot__54_title.js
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
assert Path("abx_plugins/plugins/title/hooks/on_Snapshot__54_title.js").is_file()
PY
```

Run JS syntax checks for edited hook scripts:

```bash
set -euo pipefail
node -c abx_plugins/plugins/chrome/chrome_utils.js
node -c abx_plugins/plugins/title/hooks/on_Snapshot__54_title.js
```

## Hook Rules

- Keep plugins independent of ArchiveBox Python. Each plugin owns its SDK imports, requests, decisions, rules, output parsing and presentation. ArchiveBox and `base` must use existing discovery, hook and presentation contracts. Never import a specific plugin or its SDK there, or branch on its name, settings, output paths or the service it calls.
- Share code in `base` only if multiple plugins use it and it works independently of any plugin or service. Document optional use of another plugin’s saved output. Validate it locally and handle missing or malformed data without running that plugin. Disabling a plugin must stop it from sending data to external services.
- For every plugin change, inspect ArchiveBox and `base` for plugin-specific imports (including lazy imports) and special cases. Verify disabled and independent operation. Update or add gallery scenarios and check desktop, tablet and mobile screenshots of the saved result in action. Settings screens and failed captures cannot demonstrate a working result.
- `config.json` owns user-facing plugin config and `binaries`.
- Plugins inherit config from `required_plugins`; do not duplicate config already provided by dependencies.
- Hook ordering is lexicographic by hook filename.
- Foreground hooks block later work.
- Background hooks are programmatically distinct only by `bg`, never by `daemon` or `finite` filename text.
- Background hooks must emit their first stdout line only after they are ready for the next hook to launch; non-ready diagnostics go to stderr.
- Snapshot hooks emit JSONL records on stdout after any background readiness line, and diagnostics on stderr.
- Chrome-specific logic belongs in the Chrome plugin helpers.
- Chrome snapshot hooks must select the page from the persisted `target_id.txt`; never infer it from the active tab, last tab, or URL. Hooks that read the settled page must also require the completed `navigation.json` marker.
