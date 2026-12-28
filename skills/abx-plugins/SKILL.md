---
name: abx-plugins
description: Use this when working on ArchiveBox plugin hooks, config schemas, hook ordering, browser helpers, required binaries, and plugin tests.
---

# abx-plugins

## Purpose

`abx-plugins` contains standalone hook scripts and config schemas used by ArchiveBox and `abx-dl`.

## Shared Rules

Before starting, read and follow the full `AGENTS.md` in this repo’s root.

For related work, see [abx-dl](https://github.com/ArchiveBox/abx-dl/blob/main/skills/abx-dl/SKILL.md) for hook execution, [abxpkg](https://github.com/ArchiveBox/abxpkg/blob/main/skills/abxpkg/SKILL.md) for binaries and [archivebox](https://github.com/ArchiveBox/ArchiveBox/blob/dev/skills/archivebox/SKILL.md) for collection integration.

## Development Setup

```bash
set -euo pipefail
uv sync --inexact
uv run --no-sync --no-sources python - <<'PY'
from pathlib import Path

import abx_plugins

package = Path(abx_plugins.__file__).resolve().parent
plugins = {path.name for path in (package / "plugins").iterdir() if path.is_dir()}
assert {"base", "chrome", "hashes", "title", "wget"} <= plugins
PY
```

## User-Facing Inspection

Inspect the installed plugin package directly:

```bash
set -euo pipefail
uv run --no-sync --no-sources python - <<'PY'
from pathlib import Path

import abx_plugins

package = Path(abx_plugins.__file__).resolve().parent
title = package / "plugins" / "title"
assert (title / "config.json").is_file()
assert (title / "hooks/on_Snapshot__54_title.js").is_file()
PY
```

## Basic Usage

```bash
set -euo pipefail
test -d abx_plugins/plugins/title
uv run --no-sync --no-sources python -m json.tool abx_plugins/plugins/chrome/config.json >/dev/null
test -x abx_plugins/plugins/title/hooks/on_Snapshot__54_title.js
node -c abx_plugins/plugins/chrome/chrome_utils.js
```

## Verification

```bash
set -euo pipefail
uv run --no-sync --no-sources python - <<'PY'
from pathlib import Path

from abx_plugins.plugins.base.testing import get_hook_script, get_plugin_dir

plugin_dir = get_plugin_dir("abx_plugins/plugins/title/tests/test_title.py")
hook = get_hook_script(plugin_dir, "on_Snapshot__*_title.*")
assert plugin_dir.resolve() == Path("abx_plugins/plugins/title").resolve()
assert hook is not None and hook.is_file()
PY
```
