# Runtime configuration

Each plugin’s `config.json` defines its settings, types and defaults. The [Title schema](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/title/config.json) declares two settings and lists Chrome in `required_plugins` because Title reads the rendered page.

## Set a timeout for one plugin

This command gives Title 15 seconds. Hooks that inherit the shared timeout get 60 seconds.

```sh
TIMEOUT=60 TITLE_TIMEOUT=15 abx-dl --plugins=title https://archivebox.io/
```

The [Python](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/base/utils.py) and [JavaScript](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/base/utils.js) config loaders use the schema to resolve each setting.

| Schema field | How Title uses it |
| --- | --- |
| `x-aliases` | `SAVE_TITLE` and `USE_TITLE` are older names for `TITLE_ENABLED`. In the same environment, the canonical key takes precedence. |
| `x-fallback` | If `TITLE_TIMEOUT` is unset, an explicit `TIMEOUT=60` gives Title 60 seconds. |
| `default` | With neither timeout set, Title uses 30 seconds. |

## ArchiveBox settings

[ArchiveBox](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/config/common.py) reads settings from the current Machine, using the configuration file when the Machine is unavailable. It applies Persona, Crawl and Snapshot settings according to each key’s scope. An explicit plugin setting in the worker’s environment takes precedence at execution time.

A queued crawl keeps its saved `PLUGINS` selection even if the Machine’s default selection changes. Configure server plugins such as [Sentry](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/sentry/config.json) in Machine settings. Their enable flags declare `x-scope: server`.

At execution time, ArchiveBox supplies [runtime paths](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/config/schema.py) such as `CRAWL_DIR` and `SNAP_DIR`. See [Lifecycle and hooks](lifecycle-and-hooks.md) for where each hook writes its files.
