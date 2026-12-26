# Templates

ArchiveBox renders a plugin's Django templates from `abx_plugins/plugins/<name>/templates/`. Each filename selects a slot in the interface.

| Template | Where it appears |
| --- | --- |
| [icon.html](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/mastodon/templates/icon.html) | Icon for a saved output |
| [card.html](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/mastodon/templates/card.html) | Compact preview of the output |
| [full.html](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/mastodon/templates/full.html) | Full snapshot viewer |

## Reuse a template

The Mastodon plugin passes its title to the [shared social viewer](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/base/templates/social.html) in `full.html`.

```django
{% load core_tags %}
{% with title="Mastodon" %}{% plugin_ui "base" "social" %}{% endwith %}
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

Set `presentation_module` in `config.json` to the Python module that defines `template_context(slot, context)`. ArchiveBox merges the returned dictionary into the current template context. [SocialList](https://github.com/ArchiveBox/abx-plugins/blob/main/abx_plugins/plugins/sociallist/presentation.py) uses this function to supply saved discussion threads for static exports.
