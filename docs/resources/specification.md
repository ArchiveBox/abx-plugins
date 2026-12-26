# Plugin specification

Each plugin lives in `abx_plugins/plugins/<name>/`. Its directory name identifies it in commands, saved output paths and dependencies. Its `config.json` describes what the host can load.

## Two plugin layouts

[Title](https://github.com/ArchiveBox/abx-plugins/tree/main/abx_plugins/plugins/title) extracts a page title. [SocialList](https://github.com/ArchiveBox/abx-plugins/tree/main/abx_plugins/plugins/sociallist) displays saved posts and discussions. Both appear in the plugin catalog.

| File | Title | SocialList |
| --- | --- | --- |
| `config.json` | Declares the Chrome dependency, settings and text output | Registers the app and presentation modules |
| [Hook scripts](lifecycle-and-hooks.md) | `on_Snapshot__54_title.js` runs for a snapshot | — |
| [Templates](templates.md) | Displays the saved title | Renders lists and discussion threads |
| Python modules | — | `presentation.py` prepares template data for saved discussions |

## Read a manifest

In [Title’s config.json](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/title/config.json), the fields below describe how to run the hook and interpret its result.

- `properties` defines the types, defaults and validation rules for [runtime configuration](runtime-configuration.md).
- `required_plugins` lists plugin dependencies. `required_binaries` declares the external programs a plugin needs.
- `output_str_type` is `text` for Title. The result string contains the title itself. `default_output_path` identifies the saved file, `title.txt`.
- `snapshot_title_source` lets ArchiveBox use that value as the snapshot title.

The [plugin contract](https://github.com/ArchiveBox/abx-plugins#metadata-and-modules) lists the available registration fields. Keep plugin code independent of ArchiveBox and abx-dl. Use [app_module](django-models.md) for Django integration.
