# Templates

ArchiveBox renders a plugin's Django templates from `abx_plugins/plugins/<name>/templates/`. Each filename selects a slot in the interface.

| Template | Where it appears |
| --- | --- |
| [icon.html](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/mastodon/templates/icon.html) | Icon for a saved output |
| [card.html](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/mastodon/templates/card.html) | Thumbnail card on the snapshot detail page |
| [full.html](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/mastodon/templates/full.html) | Full card for related outputs of one snapshot |
| `previewers/<name>.html` | Previewer for one file matching `previewers.<name>` in `config.json` |
| `snapshot_files/<name>/filetypes.txt` | Selection in the file browser |
| `viewers/<name>.html` | Viewer for an authorized queryset of snapshots |

The file browser opens a directory or a selection of files. It handles navigation, layout and downloads. Most thumbnail cards open it with a file selected. Supply a full card when the files belong together, as in a media playlist or Git repository.

## Reuse a template

The Mastodon plugin passes its title to the [shared social full card](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/jsonld/templates/social.html) in `full.html`.

```django
{% load core_tags %}
{% with title="Mastodon" %}{% plugin_ui "jsonld" "social" %}{% endwith %}
```

With two arguments, [plugin_ui](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/core/templatetags/core_tags.py) selects one plugin and one slot. With one argument, it renders every plugin's contribution to that slot. The [navigation bar](https://github.com/ArchiveBox/ArchiveBox/blob/dev/archivebox/templates/core/navigation.html) uses `{% plugin_ui "navigation" %}` to collect links from plugins.

## Read saved files

The [Git card](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/git/templates/card.html) loads file manifests for several outputs on the same snapshot.

```django
{% load core_tags %}
{% snapshot_results snapshot 'git,dom,wget,singlefile' as captures %}
```

Reuse `captures` in each loop. The tag uses prefetched [archive results](django-models.md) when available. Otherwise it selects the named plugins and loads only the fields needed for their file manifests.

## Add template context

Define `template_context(slot, context)` in `cards.py`. ArchiveBox merges the returned dictionary into the current template context. [Discussions](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/discussions/cards.py) uses this function to supply saved discussion threads for static exports.
