# Django models

A [Crawl](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/crawls/models.py) groups the URLs being archived. Each [Snapshot](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/core/models.py) records one URL in that crawl. An `ArchiveResult` links a snapshot to the plugin and hook that produced an output.

## Inspect a plugin's results

In the ArchiveBox Python shell, use `snapshot.archiveresult_set` to inspect the results for a snapshot. A single plugin can run several hooks, so include `hook_name` when checking which one produced a file.

<!-- Run the example in a real collection without installing Django in the plugin environment.
```bash
set -eu
collection="$(mktemp -d)"
trap 'rm -rf "$collection"' EXIT
cd "$collection"
app=(uv run --no-project --with 'archivebox>=0.9.80rc1' archivebox)
"${app[@]}" init --quick
"${app[@]}" manage shell <<'PYTHON'
```
-->
<!--pytest-codeblocks:cont-->
```python
from archivebox.core.models import Snapshot

snapshot = Snapshot.objects.filter(archiveresult__plugin="mastodon", archiveresult__status="succeeded").first()
if snapshot:
    for result in snapshot.archiveresult_set.filter(plugin="mastodon"):
        print(result.hook_name, result.status, result.output_str)
        for path, metadata in result.output_files.items():
            print(path, metadata)
```
<!--pytest-codeblocks:cont-->
<!--
```bash
PYTHON
```
-->

`output_files` maps relative paths to file metadata. `output_json` holds structured data such as headers or redirects. In [templates](templates.md), use `snapshot_results` to load the file manifests for selected plugins.

## Register a Django app

ArchiveBox [imports each plugin's app_module](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/plugins/discovery.py) from `config.json` and adds its `AppConfig` to [INSTALLED_APPS](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/core/settings.py) at startup. Give the app a unique label. Keep module imports independent of Django setup so standalone hooks can run outside ArchiveBox.

The [2Captcha app](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/twocaptcha/app/__init__.py) uses the label `abx_twocaptcha`. Its [data migration](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/twocaptcha/app/migrations/0001_default_rules.py) looks up the historical `Rule` model with `apps.get_model("api", "Rule")` to install default rules once per collection.

App registration is independent of hook enable flags. The [Sentry app](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/sentry/app.py) reads `settings.CONFIG` in `ready()` and checks `SENTRY_ENABLED` before loading its runtime.
