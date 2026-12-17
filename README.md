# [ArchiveBox Plugin Marketplace](https://plugins.archivebox.io/)

> [!TIP]
> **[➡️ View The Live Gallery 🌠](https://plugins.archivebox.io/)**
> [![](https://github.com/user-attachments/assets/e1c70778-ba8b-4812-8b5a-4d8ebc461eed)](https://plugins.archivebox.io/)

ArchiveBox-compatible plugin suite (hooks and config schemas).

This package contains standalone plugin hook scripts and config schemas. A hook
can be run directly as a CLI; runners such as [`abx-dl`](https://github.com/archiveBox/abx-dl)
and [`archivebox`](https://github.com/archiveBox/ArchiveBox) add orchestration,
environment setup, and cache projection around the same scripts.

<img width="1000" height="1082" alt="Screenshot 2026-03-11 at 6 53 03 AM" src="https://github.com/user-attachments/assets/08c5f63b-05e2-4947-adca-f64e8c5ad8b3" />

## Usage

Tools like `abx-dl` and ArchiveBox can discover plugins from this package
without symlinks or environment-variable tricks.

## Plugin Contract

### Directory layout

Each plugin lives under `plugins/<name>/` and may include:

- `config.json` config schema
- optional `config.json > screenshot` points to a plugin-owned JSON recipe, such as `"screenshot": "screenshot.json"`
- optional generic catalog metadata in `config.json`: `category`, `display_order`, `hidden`, and `x-auto-run` (set false for hooks that require explicit host selection)
- optional `snapshot_thumbnail_order` on a plugin with a card of the same name sets its priority for list and grid thumbnails
- optional presentation metadata includes `snapshot_output_group`, `snapshot_output_order`, `snapshot_display_name`, `archive_result_aliases`, `default_output_path`, `icon_hidden`, `card_hidden`, `card_interactive`, `output_extension_preference`, and boolean `snapshot_<role>` declarations such as `snapshot_list_icon`, `snapshot_primary_preview`, and `snapshot_title_source`; hosts consume these declarations generically while plugin templates and replay views retain the rendering behavior
- ArchiveWeb.page replay optionally reads the sibling `chrome/navigation.json` artifact to select the recorded final navigation for the requested URL. Missing, malformed, unrelated, or unrecorded navigation metadata preserves selection from the WACZ page index alone.
- ArchiveWeb.page defaults `ARCHIVEWEBPAGE_STRIP_COOKIES=true`: the native recorder cookie policy omits request `Cookie` and its `x-wabac-preset-cookie` replay copy. A guarded pinned-extension correction removes Cookie from the actual serialized header dictionary. Policy is snapshot-local, including inherited child recorders; concurrent captures cannot change each other through global extension settings. Set it to `false` only to intentionally retain cookies. In ArchiveBox, choose this setting in the persona editor’s ArchiveWeb.page plugin settings; the stored `Persona.config` override is `{"ARCHIVEWEBPAGE_STRIP_COOKIES": false}`. Persona-owned plugin overrides remain live unless a crawl or snapshot explicitly overrides them. Standalone abx-dl accepts the same setting through its normal runtime config/environment; selecting a persona directory alone does not load ArchiveBox’s persona database settings. Live authentication and persona cookies are unchanged. This is not general secret sanitization: response `Set-Cookie`, `Authorization`, URLs, bodies and browser storage may still contain secrets. It does not clean existing archives.
- ArchiveWeb.page removes its temporary recorder collection only after the exact WACZ has finished downloading and reached the snapshot output path. Failed exports retain their recording; unrelated collections and persona state are untouched. This prevents every exported capture from remaining duplicated in the browser profile.
- ArchiveWeb.page's pinned 0.17.0 replay worker uses a hash-validated Storage proxy correction so archived pages can remove the legacy `Object.prototype.__proto__` accessor. Only served worker bytes change; installed extension and archive bytes remain intact. Updating that dependency requires reviewing the worker hash and the three exact prototype-lookup replacements in `replay/assets.py`, then passing native replay Storage tests.
- Chrome MHTML previews optionally use unambiguous saved font responses from the sibling `responses/index.jsonl` when native MHTML omits them. Native MIME parts take precedence; missing/malformed metadata or different font bodies for one URL leave the native preview unchanged. Downloaded MHTML bytes are never rewritten.
- Chrome navigation retries a temporary HTTP 429/503 GET at most once, using `Retry-After` (seconds or HTTP date), or a 60-second cooldown when that hint is absent or invalid. The existing `CHROME_TIMEOUT` still bounds the entire navigation: a cooldown that cannot fit is never shortened and the response is reported as failed. POST responses, access challenges, and other HTTP errors are not retried. Browser identity remains unchanged. `chrome/navigation.json` preserves the HTTP status, attempt count, and failure reason; completed HTTP error pages are not reported as successful navigation.
- Managed Chrome selects the IndexedDB `UseLevelDbForNewStores` rollout stage. Chromium's [SQLite key-path encoding](https://chromium.googlesource.com/chromium/src/+/157.0.8103.38/content/browser/indexed_db/instance/sqlite/database_connection.cc) turns one-element array key paths into strings after a browser restart, corrupting both object-store and index schemas. New origin databases use LevelDB; existing SQLite databases remain accessible. Disabling the rollout entirely would hide existing SQLite state in Chrome 157. This setting does not repair metadata already persisted incorrectly.
- `config.json > binaries` binary dependency declarations (optional)
- `hooks/on_CrawlSetup__...` crawl setup hook scripts (optional) - shared setup/process startup, emit no stdout JSONL records
- `hooks/on_Snapshot__...` per-snapshot hooks - emit `ArchiveResult` and may also emit `Snapshot` / `Tag`

ArchiveBox templates that need sibling output manifests should bind
`{% snapshot_results snapshot 'responses,wget' as captures %}` after
`{% load core_tags %}`, then reuse `captures` across their loops. The host selects
only the named plugins' manifests or reuses already-prefetched results; it does
not load every result's fields and files for each loop. This works in live cards
and static exports.

Hooks run with:

- **SNAP_DIR** = base snapshot directory (default: `.`)
- **CRAWL_DIR** = base crawl directory (default: `.`)
- **Snapshot hook output** = `SNAP_DIR/<plugin>/...`
- **Crawl hook output** = `CRAWL_DIR/<plugin>/...`
- **Other plugin outputs** can be read via `../<other-plugin>/...` from your own output dir

Snapshot hooks may receive `CACHE_CANDIDATES`, a JSON list of records with
`url`, `snapdir` (relative to `DATA_DIR`), and `created_at`. ArchiveBox provides
sealed captures from the same owner, persona and visibility, preferring exact
URLs and including nearby paths. Hints may be absent, stale or incomplete.
When the host supplies `PLUGIN_CACHE_DIR`, `base.download_cache.DownloadCache`
keeps references under `<PLUGIN_CACHE_DIR>/<plugin>/` and checks candidates
before reusing files. Git, papers-dl, gallery-dl and yt-dlp use
`<PLUGIN>_CACHE_TTL` in seconds (default 86400, zero disables recent reuse).
A `same_schedule` hint lets Git and papers-dl omit a duplicate on a retained
recurring root. Scheduled media feeds use native download history so each
run still checks for new items.

Git saves `git/repository.zip`, with the checkout, `.git`, shallow branch tips,
and recursive submodules. ArchiveBox can browse the ZIP without extracting it.
Git packages the checkout in `TMP_DIR` and publishes the ZIP rather than a
separate object per checkout entry. A root Markdown README is also saved as
`git/README.md` for search. A failed acquisition preserves previous output.

### Metadata and modules

Plugins may depend on other plugins through `required_plugins`. Plugin code must
not import or require `archivebox` or `abx-dl`.

| `config.json` key | Contract |
| --- | --- |
| `output_str_type` | `"path"` (default) or `"text"`; text results never identify output files. `default_output_path` identifies their saved artifact. |
| `default_output_path` | Saved filename relative to the plugin output directory. |
| `crawler_output_paths` | Exact plugin-relative `.html`/`.htm` files suitable for inexpensive crawler access; omitted means none. Hosts may allow identified crawlers to read only these stored bytes after normal authorization, without previews, rewrites, directory scans, or generated exports. This declaration does not grant access to private captures. |
| `archive_result_aliases` | List of historical ArchiveResult plugin names owned by this plugin. |
| `snapshot_output_group`, `snapshot_output_order`, `snapshot_display_name` | Card group (`html`, `article_text`, `images`, `embedded_media`, `metadata`, `other`), integer order, and label. |
| `snapshot_thumbnail_order` | Unique integer priority for list and grid thumbnails. Lower values come first. |
| `icon_hidden`, `card_hidden`, `card_interactive` | Hide icons, hide cards, or allow interactive cards respectively; booleans default to `false`. |
| `output_extension_preference` | Ordered lists of equivalent file extensions, e.g. `[[".html", ".htm"], [".txt"]]`. |
| `snapshot_<role>` / `snapshot_<role>_order` | Boolean participation and integer priority (default `0`, lower first, then plugin name). Roles include `list_icon`, `primary_preview`, `title_source`, `html_replay`, `live_preview`, `file_inventory`. |
| `snapshot_live_preview_route` | Registered Django URL name accepting `snapshot_id`. |
| `replay_assets` | Format → relative asset paths; an export uses one provider's complete bundle. |
| `replay_document_patterns` | MIME type → snapshot-relative path globs handled by `rewrite_replay_document`. |
| `search_order`, `search_fallback`, `search_scan` | Integer priority (default `1000`), fallback eligibility, filesystem-scan flag (both default `false`). |
| `agent_tools` | `{scope, binaries}` with a `commands/agent-environment` executable. |
| `agent_skills` | Section name → relative Markdown file, selected by `agent_tools.scope`. |

Presentation metadata is validated when ArchiveBox loads the plugin catalog.
ArchiveBox discovers features by path. A plugin can supply any subset of these files.

- `commands/<operation>` is an executable. The caller supplies command-specific CLI flags and stdin. Send results to stdout and diagnostics to stderr. An importer pairs `commands/import` with `importers/<feed>.json`.
- `replay/urls.py` exports Django `urlpatterns` under the snapshot's `plugins/<plugin>/` path. Its views receive an authorized `request.archivebox_snapshot`. Use a separate application URL configuration for the collection UI.
- `replay/assets.py` supplies `serve_replay_asset_response(path, config, response_factory)`. `replay/installed.py` defines `INSTALLED_REPLAY_ASSET_ROUTES`, `prepare_installed_replay_assets(config, response_factory, *, max_asset_bytes)` and `installed_replay_asset(config, path)`. `replay/preview.py` supplies `render_file_preview(filename, output_path, *, replay_base)`.
- `replay/full.py` supplies `is_replay_target(path)` and `render_full_response(filename, output_path, **kwargs)` for dynamic players and portable export. Use a fresh validator for generated HTML.
- `replay/documents.py` supplies `rewrite_replay_document(text, **kwargs)`. `replay/roots.py` supplies `replay_roots(snapshot_root, url)`.

Application functions are optional. `host` implements
[`base.host.Host`](abx_plugins/plugins/base/host.py); it supplies configuration,
authorized records, request handling, and collection CLI command arguments.
`host.capture_context(request, *, snapshot_id=None, crawl_id=None)` requires
exactly one ID and checks access before returning `output_dirs` and `tmp_dir`.
Snapshot context also includes `id`, `url`, `title`, `crawl_id`, and `tags`.
Collection UIs can stream `host.collection_records(request, after=None, limit=512)`
(primary-key pages of domain, parent domain, size and archived favicon metadata) and
`host.outlink_records(request, after=None, limit=32)` (capture directories and saved
`<plugin>/urls.jsonl` paths), or read `host.domain_records(request, cursor=None, limit=16)`,
`host.snapshot_records(request, domain=..., after=None, limit=16)`,
`host.resolve_snapshot_urls(request, urls)`, and
`host.process_records(request, after=None, ids=(), limit=128)`, and
`host.group_domains(request, hosts)` (up to 512 names, offline public suffix list). These require a collection
administrator. Domain pages return registered names, scopes, counts, and an opaque
cursor; snapshot pages return capture IDs, URLs, domains, output directories,
parent/child domains, and a primary-key cursor. URL resolution accepts at most 256
targets. Process pages contain current-machine lifecycle rows, crawl/snapshot/plugin
relationships, recorded interface/local/public IPs, a cursor, and at most 16
capture directories. Up to 128 tracked IDs refresh completed process metadata.
The host owns database queries and domain grouping;
plugins own routes, bounded artifact reads, OS sampling, and rendering.

`networkgraph` registers `/admin/graph/` and uses the vendored Three.js-based
3d-force-graph 1.80.2 bundle. Metadata streams in 512-row primary-key pages. The
overview reads saved outlinks from the newest 50,000 captures, in 32-capture
pages with a 64 KiB read budget per capture. Other captures are available from
domain selection and expansion. Targets
are grouped with captured sites by domain. Missing or malformed artifacts leave
discovery relationships available. Weighted PageRank, Louvain link communities,
and d3 layout run in a browser worker using vendored libraries. Unlinked sites
are omitted from the canvas when there are more than 200, but remain searchable.
W3C, Schema.org, Open Graph and WordPress metadata domains are excluded from nodes and edges.
XFN profile URLs and Creative Commons license deeds, legal code and badges are
also excluded from graph relationships. Other pages on those sites remain eligible.
The graph skips script, stylesheet, and font assets, along with shared CDN
endpoints, Bootstrap homepage references, and Disqus widget links.
Nodes use recorded favicons, logarithmic snapshot counts and PageRank. The
canvas draws up to 850 domains and 1,700 links, prioritizing the selected
neighborhood. The 3D view lays out
communities and their members in depth. Dragging a node pulls on springs along
its links. Nearby nodes sway and settle into new positions for the session.
Incoming and outgoing links use distinct colors and the same springs. Wheel
zoom follows the cursor. Hide removes a node and its links until reload.
Domain selection lazily loads capture details. Neither loading nor layout requires new backend workers,
models, indexes or hooks.
`bandwidth` registers `/admin/bandwidth/` and samples network I/O while the
dashboard polls. It associates runner hook processes and their descendants with
socket counters from macOS `nettop` or Linux TCP socket diagnostics. Plugins can
also supply exact completed download bytes by implementing
`completed_downloads(stderr) -> list[tuple[hostname, bytes]]` in `downloads.py`. The panel reads bounded tails of recent completed process logs and
uses these measurements for history in place of socket byte deltas from the
same plugin. Recorded DNS
observations label peers when they identify a single site. Ambiguous traffic remains
in an unattributed total. Site cards use archived favicons and show 24-hour
download history, rolling download totals, minimum observed RTT, and hit
estimates based on observed connections. History is retained in the browser
tab. Short connections can be missed by socket polling. Interface cards use
separate host interface counters for devices used by observed flows. Recorded
ArchiveResult sizes supply disk totals, and foreground CPU totals exclude
background hooks. Both plugins contribute cards through the generic admin slots.
Neither plugin has capture hooks,
background services, models, or migrations. Both stop polling in hidden tabs.

| Function | Return value |
| --- | --- |
| `urls.py` → `urlpatterns` | Django routes. Import ordinary views from `views.py`. |
| `asgi.py` → `application` | WebSocket callable for the plugin's routes. |
| `api.py` → `routers` | Pairs of URL prefix and Ninja router. |
| `cli.py` → `cli` | Click group mounted at `archivebox plugin <plugin>`. |
| `services.py` → `get_services(host, config)` | Supervisor workers with the lifecycle described below. |
| `register_eventbus(bus, config)` | `None`; register handlers, services or middleware on the supplied native `abxbus.EventBus`. |
| `wrap_asgi(application, config)` | ASGI callable; wrap the complete host application, or return it unchanged when disabled. |
| `enter_operation(name, config, *, attributes)` | Context manager for host work outside the bus, including scheduler passes and CLI commands; receives existing Process identity. |
| `get_subprocess_env(config)` | Environment mapping for a child Process, captured within the active operation; disabled plugins return `{}`. |
| `base.hash_inventory.read_snapshot_inventory(snapshot_dir, *, verify=False)` | `None` when absent, otherwise `{path: {size, hash, is_dir}}`; invalid inventories raise `ValueError`. |

`apps.py` defines one `AppConfig`, a native Django `AppConfig` subclass with a unique
label. The host installs it at startup; models, migrations, management commands,
and `ready()` use standard Django behavior. Register signals and logging filters
there. App registration is independent of hook enable flags.
ArchiveBox exposes its resolved process configuration through Django's
`settings.CONFIG`; apps can pass `settings.CONFIG.model_dump(mode="json")` to
`load_config(global_config=...)` in `ready()` without importing ArchiveBox.
Apps must check their own enable flag before loading optional dependencies or
registering external integrations. Declare `x-scope: server` on a plugin's
`<NAME>_ENABLED` property for machine/collection ownership: its settings appear
only in Machine settings, cannot be overridden by personas/crawls, and remain
independent of the crawl's `PLUGINS` selection.
The [Sentry plugin](abx_plugins/plugins/sentry/README.md) uses this hook for
opt-in Django error reporting and logging; it is disabled and has no DSN by default.

Use `templates/base/head.html` for browser setup. Load a Django tag library from `templatetags/<plugin>.py` when the fragment needs additional context. Use `json_script` for browser settings.

An `AppConfig` may implement synchronous `shutdown() -> None` to flush or close
resources during HTTP worker shutdown. It runs off the event loop; failures are
logged without skipping other apps. Disabled apps must keep cleanup a no-op.

`telemetry.py` exports synchronous `register_eventbus(bus, config) -> None`
to attach native `bus.on(...)` handlers, services or `bus.middlewares`. ArchiveBox
calls it once before dispatch on each crawl, binary-resolution and install bus,
using the operation's resolved config, including applicable crawl/persona and
runner overrides. Every application plugin is offered the bus; **the plugin
owns enable checks** and must check before importing optional dependencies.
Use `load_config(..., global_config=config, environ={})` to preserve host-resolved
settings. Registration errors fail the operation; the host owns bus teardown.
Process-wide initialization must tolerate multiple bus registrations.

`telemetry.py` exports synchronous `wrap_asgi(application, config)`. ArchiveBox
calls it once per HTTP worker after Django setup, with resolved machine/collection
configuration. Wrappers compose in catalog order (first plugin outermost), around
HTTP and WebSocket dispatch, including request-body reads, response streaming and
disconnect cleanup. A wrapper must preserve the ASGI protocol and propagate
exceptions/cancellation, with cleanup in `finally`. Plugins own enable checks;
disabled plugins return the original callable before importing optional runtime
dependencies. Registration errors fail startup. This hook does not wrap individual
views or create a second Django middleware stack.

`telemetry.py` exports `enter_operation(name, config, *, attributes)` returning
a synchronous context manager. ArchiveBox enters it around finite CLI commands,
scheduler/importer iterations and background deletion. Existing Process UUID,
parent UUID, process/worker types and any known crawl UUID are passed as attributes.
Plugins own enable checks before optional imports. Context managers must preserve
errors and clean up on exit; idle waits remain outside the operation.

ArchiveBox's `workers.runner.create_bus(config=..., **bus_options)` registers
apps immediately; crawl runners defer registration until their config is loaded.
Standalone abx-dl does not call these application hooks. No separate EventBus
metadata is needed beyond `telemetry.py`. See the [Sentry app](abx_plugins/plugins/sentry/telemetry.py)
for an opt-in example; plugins must not import ArchiveBox or abx-dl.

Call `abx_plugins.plugins.base.django.register_webhooks(model, *, events=None, status_events=None)`
from `AppConfig.ready()` to register CRUD webhooks. `events` maps event names to
options (`label`, `icon`, `color`, `section`, `blocking`);
`status_events` maps saved status values to declared events. These use the model's
`webhook_events` and `webhook_status_events` attributes. Emit an explicit event with
`webhook_event.send(sender=Model, instance=instance, event="READY", **metadata)` from the same module.
Payloads use the existing serializer and optional `model.webhook_data()` method.

Services require `name`, `label`, and `prepare() -> supervisor_worker_dict`.
Optional fields: `ready() -> bool`, `bind: (host, port)`, `process_name`,
`identity: list[str]`, and `contexts: list[str]` (default
`["server", "runner", "command"]`). The prepared worker keeps the declared name.

A file-only plugin can provide any number of collection modes and snapshot cards. The `media` plugin supplies the `audio`, `video` and `ytdlp` cards using the same player. Public names are unique per surface. Private includes live under `templates/<plugin>/` and assets under `static/<plugin>/`.

- `templates/snapshot_list/<mode>/index.html` adds an entry to the Snapshot view select. Optional siblings are `icon.svg` and `query.txt`. The template receives the authorized `page`. Wrap appendable rows in `data-snapshot-rows`. Vidgrid uses `{% snapshot_files page filetype="video" order_by="-size" per_snapshot=1 as videos %}` after loading `core_tags`.
- `templates/cards/<name>/card.html` renders the thumbnail. An empty fragment adds no card. Optional siblings are `icon.svg`, `full.html` and `filetypes.txt`. Each line matches a category, MIME type, suffix such as `.warc.gz`, or a path glob. Without a filter the template sees the entire inventory. Use `snapshot`, `files`, `all_files` and `file`. Each file has `path`, `mimetype`, `size`, `raw_url` and `preview_url`. Expanded pages run on the snapshot origin.
- `{% plugin_ui slot %}` renders `templates/<slot>.html` in plugin name order. Available slots are `base/head`, `base/navigation`, `add/actions`, `importers/actions`, `importers/sessions`, `snapshot/head`, `admin/archive_results` and `admin/environment`. Use `templates/config/actions.html` for a plugin's own settings links.

### Candidate-scoped search

A search provider supplies `commands/search` and `commands/flush`. Optional `scope.py` exposes `search_scope_sqlite(query, *, connection, sql, params, environ, timeout, limit)`. Optional `postings.py` exposes `search_word_pages` and `search_word_hits`, each taking `(word, *, environ, timeout, observe=None)`.
It can also supply `commands/search_candidates`
to evaluate content predicates against an authorized page of snapshot IDs.
For indexed providers ArchiveBox sends snapshot IDs. A provider declaring
`search_scan: true` is eligible only when the collection has no enabled index.
The host uses its candidate command exclusively, including for legacy contents
URLs. Each candidate includes its authorized snapshot path under `archive_root`.
File, byte and wall-clock budgets are shared across the query. A scanner must
treat an incomplete read as unknown, including in a connected stream.

An indexed provider's optional `postings.search_word_hits(word, *, environ, timeout)`
can return a bounded, ranked iterable of confirmed snapshot IDs for a lowercase
word. This avoids launching a command for a single cheap index lookup. It must
honor the supplied timeout, use the resolved environment, and require no archive
file reads. Missing IDs are unknown. Hosts check permissions, scope and the full
Boolean expression before displaying any hit. Providers without this adapter use
the standalone commands.

An index can additionally expose `search_word_pages(word, *, environ, timeout)`.
Yield successive pages of ranked positive IDs and finish only at end of postings.
Raise on interruption or backend failure. Each fetch observes the socket timeout.
Exhausting this iterator establishes all index positives for the word. It does
not certify coverage of an individual document or prove a negation.

Input is one JSON object on stdin. A provider flushes at most one JSON object per
candidate to stdout, in the order evidence becomes available. It may omit
unresolved candidates. Each operand in a request must have a unique key.

```json
{"candidates":[{"id":"snap-1"}],"terms":[{"key":"t0","mode":"literal","value":"Solar panel"}],"limits":{"seconds":2,"files":8,"entries":64,"bytes":131072,"per_file":65536}}
```

```json
{"id":"snap-1","matches":{"t0":true},"scores":{},"usage":{"entries":2,"files":1,"bytes":320}}
```

- `word` requests the provider's term search. `literal` requests a contiguous
  substring in indexed text. Each operand determines its own case mode. An uppercase letter in
  its value requires matching case. Only original text can establish such a
  match when a provider's token index discards case.
- `matches` contains confirmed booleans keyed by the request's opaque term
  keys. Omit a key or candidate when it is unsupported, unindexed, unreadable,
  capped or otherwise unresolved. A negative requires complete evidence.
  Optional `scores` rank confirmed matches, with larger finite values first.
- Hosts supply candidate IDs. Each page admits up to 64 candidates
  and 128 terms. Limits apply across the page. The shared command caps work at
  8 seconds, 96 file attempts, 512 directory entries, 4 MiB of source bytes
  and 512 KiB per file. `usage` gives the increment for each emitted row so
  callers can charge subsequent pages against one query budget. Hosts also
  enforce a subprocess timeout for blocked filesystem or network reads.

Connected clients may send `"streaming": true` to continue beyond the preview limits. The SQLite provider keeps a cursor and matches across chunk boundaries. For this mode the file, entry and byte allowances renew in one-second windows, and `per_file` limits an individual read. While processing a long candidate, providers may flush `{"progress":true}` to renew the inactivity timeout without reporting a match. Consumers must terminate their subprocess when the client disconnects. An unavailable source still supplies no evidence for negation.

### Configuration field templates

ArchiveBox renders the existing `config.json` properties as searchable plugin
settings on `/add/` and Persona admin. No extra manifest is needed. A field can
replace its presentation through `templates/config/<EXACT_CONFIG_KEY>.html`:

```django
{% extends "plugins/config_field.html" %}
{% block label %}Image size{% endblock %}
{% block widget %}{% include "plugins/config_resolution.html" %}{% endblock %}
{% block help %}Choose a preset or enter width,height in pixels.{% endblock %}
```

The template receives `plugin` and `field` (key, input_name, value, label,
description, minimum, maximum, options). Without an override, the shared renderer
handles booleans, enums, numbers, strings, secrets, and JSON. Keep the canonical
control's `name="{{ field.input_name }}"`, `id="id_{{ field.input_name }}"`,
`class="plugin-config-input"`, and `data-config-key="{{ field.key }}"` so existing
validation, Persona defaults, and saving continue to work. Presentation templates
do not change the schema or persisted key/value shapes.

Shared controls include `plugins/config_range.html` (pass `unit`, `low`, `high`,
and `step`), `plugins/config_resolution.html`, and `plugins/config_editor.html`.
The editor extends the field template with `language` and `snippets` blocks;
buttons with `data-config-insert` insert text at the cursor. Add
`data-config-position="start"` for a guard before existing code, or use
`data-config-wrap` with an `__SCRIPT__` placeholder to wrap the existing script.
`data-config-source` reads a sibling field into an `__VALUE__` placeholder as a
quoted string (useful for routing prompts by domain). See Puppeteer's script
and Autosummary's prompt templates for working examples. Editors submit ordinary
strings; snippets are inserted only when selected.

Command contracts:

- `browser-open`: stdin `{config, persona_dir, name?, headless?, collection_dir?}`; emits a JSON readiness record with `ready` and `browser_pid`.
- `browser-export-state`: stdin `{config, user_data_dir?, cdp_url?, profile_dir?, browser_binary?, cookies_output_file?, auth_output_file?}`; exports selected browser state.
- `browser-profile`: stdin `{action: "copy" | "import", source_dir, destination_dir, profile_dir?}` or `{action: "prepare", persona_dir, source_dir?, name?, browser_binary?}`; stdout `{path}`. Paths are absolute; `import` requires `profile_dir` and normalizes it to `Default`.
- `configure-gallery`: stdin `{model, config, data_dir}`; stdout `{configured: bool}`.
- `recover`: stdin `{config, paths}`; stdout `{processes_orphaned: nonnegative int}`. Recovery uses installed tools and preserves live owners.
- `deduplicate`: stdin `{root, files: [{path, hash, size}]}`; emits `{type: "DeduplicateResult", schema_version: 1, supported_platform, attempted_files, extent_bytes_verified, failed_files, error?}`.

### Gallery screenshots

Plugins need no screenshot registration. ArchiveBox captures the selectable outputs
of its default example snapshot at desktop, tablet, and mobile sizes. The marketplace
automatically uses `snapshot-view-<plugin-name>-<profile>.png` (underscores become
hyphens). Enabled plugins with visible output templates must appear in the gallery.

For a plugin that needs a different source, add `"screenshot": "screenshot.json"`
to its `config.json` and keep the recipe beside it:

```json
{
  "url": "https://news.ycombinator.com/item?id=41860909",
  "wait_for_text": "ArchiveBox is evolving: the future of self-hosted internet archives"
}
```

`url` overrides the default snapshot source. Every source runs the full capture
pipeline. `config_overrides` supplies plugin settings for that capture, such as a
script or agent prompt. `output_plugin` selects the saved output to photograph
(default: the recipe's plugin); preparation plugins can show the normal `screenshot`
output after their work. `wait_for_text` waits
inside that output's preview before taking the screenshots. Recipes sharing a URL
reuse one snapshot. An optional `view` selects an existing application gallery
view instead, such as `"AI agent"`. With `"config": true`, `view` names a dedicated
screenshot of the plugin's expanded settings on Add URLs (see `mobilesize`).
Set `"enabled": true` to include an optional plugin in the default capture.
Ordinary plugins need no recipe.

The yt-dlp example uses a public HTML video demo so its gallery does not depend on
YouTube allowing anonymous CI downloads. TLSNotary uses the small Example Domain
response so the gallery can show a complete verified proof within its normal
response-size budget. Both still require real successful captures.

Recipes travel in the plugin package. Neither website needs a plugin allowlist,
and adding an example requires no workflow changes or separate screenshot job.

### Key environment variables

`EXTRA_CONTEXT` is an opaque JSON object used only by shared output emitters to
reflect correlation fields unchanged into JSONL records. Hooks must never read,
branch on, or extract values from it, including IDs. Required inputs belong in
explicit CLI arguments (e.g. `--snapshot-id`, `--depth`, `--url`) or filesystem
data. Unbounded archived content such as titles and tags belongs in files, not
environment variables or shell commands. Sonic reads snapshot metadata from
`SNAP_DIR/index.jsonl`; archived title text is available in `title/title.txt`.

SQLite and Sonic first index saved plain text/Markdown (including LiteParse/OCR),
extracted article HTML from Readability, Defuddle, Mercury and Trafilatura, and
native HTML document exports published under `files/` with `downloads.json`.
Data URLs and long ASCII encoded blobs are stripped in bounded streaming reads
before any size thresholds are applied. Extracted text has a 5 MiB total budget.
If it supplies less than 10 KiB, raw HTML with less than 100 KiB of cleaned source
is used as a fallback, adding at most 256 KiB of text. HTML parsing itself is
bounded to 16 MiB of cleaned input per source and 64 MiB per snapshot. Sonic
snapshot metadata also has a 16 MiB cleaned-input bound before JSON decoding.
Search limits never modify the saved capture files.

LiteParse uses `sharepoint-to-text` for native Office, OpenDocument, CSV/TSV,
and RTF text extraction. Rendering those documents to temporary PDFs required
an entire office suite, even for plain CSV data. The small native extractor runs
under the existing per-document deadline and preserves real document units,
tables, and annotations in JSON; it does not fabricate PDF page geometry.
PDF/image parsing and ZIP-embedded image OCR continue through LiteParse.
Original files are unchanged. Legacy binary Office images are not rendered or
OCRed through this text-only path; modern ZIP-contained images retain the
existing independent OCR path.

- `SNAP_DIR` - base snapshot directory (default: `.`)
- `CRAWL_DIR` - base crawl directory (default: `.`)
- `TMP_DIR` - local runtime storage for disposable files (defaults to the host runtime's temporary directory); live screencast frames stay here, with each snapshot isolated by its `SNAP_DIR`, and only explicitly retained frames saved under `SNAP_DIR/chrome_screencast` on shutdown
- `ABXPKG_LIB_DIR` - binaries/tools root (default: `~/.config/abx/lib`)
- `PERSONAS_DIR` - persona profiles root (default: `~/.config/abx/personas`)
- `ACTIVE_PERSONA` - persona name (default: `Default`)

### Binary dependency contract

Lifecycle:

1. `config.json > binaries` declares plugin dependencies.
2. Hook config helpers hydrate `*_BINARY` values from env, known local paths, and abxpkg provider state so hooks can run as standalone CLIs.
3. Runners may perform an install preflight from the same declarations. `abx-dl` and ArchiveBox use abxpkg services/cache backends to prepare env/DB state, but hooks must not depend on those services being active.

Optional `min_version` and `max_version` are inclusive bounds on acceptable
installed binaries. Set both to the same version for an exact requirement;
provider `install_args` alone select what to install and do not reject a
different binary already present on the host.

`config.json` declaration:

```json
[
  {
    "name": "{YTDLP_BINARY}",
    "binproviders": "env,uv,brew,apt",
    "min_version": null,
    "overrides": {
      "uv": {
        "install_args": ["yt-dlp[default]"]
      }
    }
  }
]
```

Runners may project resolved binary metadata internally as `BinaryEvent` records shaped like:

```json
{"type":"Binary","name":"yt-dlp","abspath":"/abs/path","version":"2025.01.01","sha256":"<optional>","binprovider":"pip","machine_id":"<recommended>","binary_id":"<recommended>"}
```

Notes:

- Install resolution is optional runtime preflight work driven directly from `config.json > binaries`.
- Binary provider plugins are no longer part of this package; binary provider behavior lives in `abxpkg`.
- `abxpkg` owns the provider cache under `ABXPKG_LIB_DIR`; ArchiveBox may additionally project resolved binary events into DB `machine_binary` rows. Plugins and `abx-dl` stay unaware of both persistence layers.

State/OS:

- working dir: `CRAWL_DIR/<plugin>/`
- durable install root: `ABXPKG_LIB_DIR` (e.g. npm prefix, pip venv, puppeteer cache)
- built-in providers include `apt` (Debian/Ubuntu), `brew` (macOS/Linux), and language/runtime-specific installers; many hooks currently assume POSIX paths

### Plugin Hook Lifecycle

<img width="333" height="238" alt="Screenshot 2026-09-20 at 5 29 57 AM" src="https://github.com/user-attachments/assets/27af3ce7-e480-48f0-b6a0-5e445abbd792" />


Lifecycle:

- optional binary preflight can run before crawl setup, but hook scripts also resolve declared binaries through shared config helpers when run directly
- `hooks/on_CrawlSetup__*` runs before snapshot extraction; background setup hooks use their first stdout line as readiness and emit no stdout JSONL records
- Extension setup hooks can publish `CRAWL_DIR/chrome/extensions/<name>.extension.json` with `name`, matching installed `version`, and a prepared `unpacked_path`. Chrome uses that copy only when the installed extension is selected and enabled; setup must leave the shared package cache unchanged.
- Plugins whose snapshot hook owns the extension lifecycle may set `x-chrome-extension-load: on-demand` in `config.json`. Chrome keeps the installed extension available and enables CDP extension loading, but the hook loads and unloads it around each capture.
- `hooks/on_Snapshot__*` runs once per snapshot; background hooks use their first stdout line as readiness and then may emit `ArchiveResult`, `Snapshot`, and `Tag` records only
- Chrome owns the shared download directory for its lifetime and uses unique download GUIDs. Snapshot hooks observe their own downloads without changing that shared policy; a slow export must not block another snapshot. SingleFile separately serializes its temporary extension-profile changes.
- Papers download starts after DOM capture and overlaps article parsing.
- Offline article parsers run after live browser hooks and cleanup so parsing saved HTML does not keep a large renderer resident alongside another DOM.
- PDF parsers settle background downloads before scanning saved documents, just like hashes settle producers before building the final manifest. Live DOM outlink extraction runs before that cleanup.
- Final-file consumers may declare `wait_for_background_cleanup: true` to flush and stop snapshot monitors before reading their outputs. Place these hooks after all capture hooks. Direct callers must finish and clean up producers before invoking them.

State:

- output cwd is usually `SNAP_DIR/<plugin>/`
- hooks may read sibling outputs via `../<plugin>/...`

Output records:

- `hooks/on_Snapshot__*` should finish with an `ArchiveResult` record:

```json
{"type":"ArchiveResult","status":"succeeded|noresults|skipped|failed","output_str":"path-or-message"}
```

- `Snapshot` and `Tag` records may appear before the final `ArchiveResult`

Autotag includes `model` (the resolved `provider/model`) and `opencode_session`
(the native OpenCode session ID) in every Tag record, both on stdout and in
`autotag/tags.jsonl`. These identify the generating conversation in the collection's
configured OpenCode state. They describe this tagging run, not the shared Tag's
identity; consumers may ignore them. `autotag/analysis.json` retains its existing
`model` and `session_id` fields.

Semantics:

- `stdout`: for background hooks, the first line is the readiness boundary; hook JSONL records may follow
- `stderr`: diagnostics/logging
- exit `0`: succeeded, noresults, or skipped
- exit non-zero: failed

Rules:

- `hooks/on_CrawlSetup__*` hooks should communicate only through side effects such as files, sockets, long-lived processes, or the background readiness stdout line, not stdout JSONL records
- `hooks/on_Snapshot__*` hooks should not emit `Machine`, `Process`, or `Binary` records

### Base plugin utilities

The `base/` plugin provides shared Python and JS helpers that all other plugins import:

**Python** (`base/utils.py`):
```python
from abx_plugins.plugins.base.utils import (
    load_config,
    emit_archive_result_record,
    emit_snapshot_record,
)
```

- `load_config()` — load plugin `config.json` with env var + alias + fallback resolution, merged with shared base/common runtime vars like `SNAP_DIR`, `CRAWL_DIR`, `ABXPKG_LIB_DIR`, `PERSONAS_DIR`, `EXTRA_CONTEXT`, `TIMEOUT`, and `USER_AGENT`
- `emit_archive_result_record(status, output_str)` — print `{"type":"ArchiveResult",...}` JSONL to stdout
- `emit_snapshot_record(record)` — emit `{"type":"Snapshot",...}` JSONL to stdout
- `write_text_atomic(path, content)` — write file atomically (temp + rename)
- `find_html_source(snap_dir, ...)` — locate HTML from sibling plugins
- `has_staticfile_output(staticfile_dir="../staticfile")` / `hasStaticFileOutput()` — check for a successful staticfile download; pending or failed downloads do not suppress other extractors
- `is_non_html_document(navigation_path="../chrome/navigation.json")` / `isNonHtmlDocument()` — let HTML-only hooks skip a known non-HTML browser document. Chrome navigation records `document.contentType` before post-navigation hooks run; HTML and XHTML remain eligible. Missing, failed, or older navigation records leave extraction enabled. This does not depend on staticfile completion.
- `enforce_lib_permissions()` — lock down `ABXPKG_LIB_DIR` so snapshot hooks can read/execute but not write

**JS** (`base/utils.js`):
```javascript
const { loadConfig, getEnv, getEnvBool, getEnvInt, getEnvArray, emitArchiveResultRecord, emitSnapshotRecord } = require('../base/utils.js');
```

- `loadConfig()` — load plugin `config.json` merged with shared base/common runtime vars using env var + alias + fallback resolution
- `emitArchiveResultRecord(status, outputStr)` — emit `ArchiveResult` JSONL to stdout
- `emitSnapshotRecord(record)` — emit `Snapshot` JSONL to stdout

**Test helpers** (`base/test_utils.py`):

CI discovers every `test_*.py` automatically. Linux tests can use hosted or ugNAS
capacity by default. Genuine runner requirements belong in the first five lines
of the test file: `# ci-runner: hosted` keeps its normal OS assignment, while
`# ci-runner: hosted-linux` requires a hosted Linux runner (for example, Docker
integration tests). Add a comment explaining the requirement beside the header.

```python
from abx_plugins.plugins.base.testing import (
    get_hook_script,
    parse_jsonl_output,
    run_hook,
)
```

- `parse_jsonl_output(stdout)` — extract first matching JSONL record from hook stdout
- `run_hook(hook_script, url, snapshot_id=None)` — run a hook subprocess with explicit URL and optional snapshot ID arguments
- `get_hook_script(plugin_dir, pattern)` — find hook script by glob pattern

> **Note:** Use `sys.path.append()` (not `insert(0, ...)`) because the `ssl/` plugin directory would shadow Python's stdlib `ssl` module.

### Rules

- all plugins should:
  - *overwrite* existing files cleanly if re-run in the same dir, do not skip if files are already present (do not delete and then download, because if a process fails we want to leave previous output intact).
  - the exception to always overwriting files is: chrome.pid. target_id.txt, navigation.json, etc. chrome state which gets reused if it's not stale. we should detect if any of it is stale during chrome launch and tab creation, and clear all of it together if it is stale to prevent subtle drift errors / reuse of stale values.
  - status `succeeded` if they ran and produced output
  - status `noresults` if they ran but produced no meaningful output due to an expected runtime condition (e.g. git on a non-github url, ytdlp on a site with no media, paperdl on a site with no pdfs, or unavailable provider authentication/export permission)
  - status `skipped` only if config prevented execution (e.g. `YTDLP_ENABLED=False`)
  - status `failed` if any hard dependencies are missing/invalid (e.g. chrome), if the process exited non-0 / raised an unexpected exception, or for navigation, missing-control and invalid-content errors
  - return a short, meaningful `output_str` e.g. the page title, mimetype, return status code, or the relative path of the primary output file produced like `output.pdf` or `0 modals closed` or `The Page Title Verbatim` or `favicon.io` or `Not a git URL`
  - define execution order solely using lexicographic sort order of hook filenames
  - use bg hooks for either short-lived tasks that can run in parallel, or long-lived tasks that run for the whole duration of the snapshot and get killed for cleanup/final output at the end
  - treat `bg` vs `fg` as the only programmatic hook distinction; words like `daemon` and `finite` in hook filenames are human hints only
  - bg hooks must emit their first stdout line only after they are ready for the next hook to launch; move non-ready startup diagnostics to stderr
  - bg hooks that depend on other bg hook outputs must implement their own waiters internally + check that inputs are truly ready and not just that the files are present, because they may be spawned in parallel/before the earlier one's outputs are actually ready and race. e.g. html/artifact generation should usually be fg so that later bg parsing hooks can safely depend on it being finished and not just part of the file being present
  - use rich_click for cli arg parsing with a uv file header when hooks are written in python. do not depend on archivebox or django, try to only depend on chrome or the output files of other plugins instead of importing code from them. the one exception is to always use chrome_utils.js as the interface for anything involving chrome.


### Hook JSONL interface

Hooks emit plain JSONL records to stdout. The current hook families and records are:

- `hooks/on_CrawlSetup__*` → background readiness line only, no stdout JSONL records
- `hooks/on_Snapshot__*` → background readiness line when applicable, then `ArchiveResult`, `Snapshot`, `Tag`

`abx-dl` and ArchiveBox map those records into their own internal event systems. Binary request events are produced from plugin config and handled by `abxpkg`, not by plugin hook scripts. Plugins do not need to know or emit any bus envelope format.

<img width="391" height="149" alt="Screenshot 2026-09-20 at 6 17 27 AM" src="https://github.com/user-attachments/assets/bcd4f84e-09db-4f8a-9913-164823be0b79" /><img width="389" height="456" alt="Screenshot 2026-09-20 at 6 17 44 AM" src="https://github.com/user-attachments/assets/4bb945b7-2496-4d8d-b51a-9841fd700eee" />

## CI provider acceptance

`Parallel Tests` remains the required release/cascade gate. Live authenticated
Canva, Figma, Miro and Substack acceptance runs independently in `Live Provider
Tests`, scheduled every eight hours or started manually on `main`. Missing or
expired sessions and failed exports fail that workflow normally; they do not
turn into passing tests or block deterministic release checks.

Public iWork (Keynote, Pages and Numbers) acceptance also runs in that workflow,
in a separate hosted job with no provider credentials. Other public and local
plugin tests remain in `Parallel Tests`. Test files declare `ci-environment:
provider-capture` or `ci-environment: provider-public` in their first five lines;
the matrix verifies that every discovered test file is assigned exactly once.
Authenticated jobs retain the protected `provider-capture` environment and
required runner placement. Documentation checks remain their existing separate
scheduled/manual workflow.

### Archived WACZ article input

Article/text extractors can reuse `archivewebpage/archivewebpage.wacz` when no
DOM, SingleFile, or Wget HTML is available. This is offline HTTP response HTML,
not a reconstructed JavaScript DOM. Selection requires the requested URL's latest
indexed GET response, follows only recorded HTTP redirects (at most four), and
never substitutes an incidental page or iframe. Original captures are unchanged.

The bounded reader currently supports `indexes/index.cdx` or concatenated-gzip `index.cdx.gz`, ZIP-stored gzip
WARC members, and SHA-256 `recordDigest` entries. It checks selected-record digest,
gzip CRC, WARC integrity, HTTP status and HTML MIME type. Revisit records, encoded HTTP bodies, missing matching responses and unsupported/corrupt captures yield no
input, without fetching the live site. Limits: 256 MiB archive, 1024 ZIP members,
8 MiB index, 16 MiB compressed record/individual ZIP metadata read, 32 MiB expanded
record/decoded HTML, with a cooperative 10-second processing deadline. Extractors
retain their existing overall timeouts. A consumer-local hidden input file avoids
races between extractors and does not modify the archived WACZ.
