# JSON-LD

The JSON-LD hook saves valid embedded scripts from the navigated HTML page as
`jsonld/page.jsonld`. It flattens top-level arrays and keeps contexts and named
graphs intact. A malformed script does not discard other blocks. No contexts,
profiles, media or links are downloaded by the viewer.

Any producer can save a JSON-LD object or array under its own directory. The
snapshot browser selects `*.jsonld` paths from successful output records and
opens only the selected document. No separate index or migration is needed.

| Path | Contents |
| --- | --- |
| `<provider>/thread.jsonld` | A post, discussion or ItemList with nested replies |
| `citationgraph/papers.jsonld` | Primary ScholarlyArticle, alongside works.json |
| `ytdlp/media.jsonld` | Audio, video and song metadata from sanitized sidecars |
| `seo/post.jsonld` | Article derived from Open Graph |
| `imdb/movie.jsonld`, `mediawiki/article.jsonld`, `huggingface/model.jsonld` | Provider-specific records |

Set a thread producer's `default_output_path` to `thread.jsonld` for Social Media
and PDF Grid discovery. Raw API responses remain separate. The shared social
writers do not invoke SEO or the JSON-LD hook. They can read optional saved
metadata, including local pointers into `../jsonld/page.jsonld#/<index>`.
Recipes reuse identical saved instructions from that graph. Missing or invalid
graphs leave the recipe scraper's own instructions intact.

`JSONLD_ENABLED` controls page extraction only. SEO, provider outputs and file
previews work independently. The viewer handles common Schema.org fields and
local IDs, with expandable properties for other vocabularies. It does not
expand remote contexts or perform RDF inference.
