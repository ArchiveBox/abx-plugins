# JSON-LD

The JSON-LD hook saves valid embedded scripts from the navigated HTML page as
`jsonld/graph.jsonld`. It flattens top-level arrays and keeps contexts and named
graphs intact. A malformed script does not discard other blocks. No contexts,
profiles, media or links are downloaded by the viewer.

Any producer can save a JSON-LD object or array under its own directory. The
snapshot browser selects `*.jsonld` paths from successful output records and
opens only the selected document. No separate index or migration is needed.

| Path | Contents |
| --- | --- |
| `<plugin>/social-media-posting.jsonld`, `discussion-forum-posting.jsonld`, `question.jsonld` | Posts, discussions and questions with nested replies. Lists use `.item-list.jsonld` after the item type. |
| `citationgraph/scholarly-article.jsonld` | ScholarlyArticle graph with authors and references |
| `ytdlp/video-object.jsonld`, `audio-object.jsonld`, `music-recording.jsonld`, `graph.jsonld` | Audio, video and song metadata from sanitized sidecars |
| `seo/web-page.jsonld`, `seo/article.jsonld` | WebPage or Article derived from Open Graph |
| `imdb/movie.jsonld`, `mediawiki/article.jsonld`, `huggingface/software-source-code.jsonld` | Movie, article and model metadata |

Declare `application/ld+json` in `output_mimetypes` for discovery by Discussions,
Article Grid and PDF Grid. The shared social
writers do not invoke SEO or the JSON-LD hook. They can read optional saved
metadata, including local pointers into `../jsonld/graph.jsonld#/<index>`.
Recipes reuse identical saved instructions from that graph. Missing or invalid
graphs leave the recipe scraper's own instructions intact.

`JSONLD_ENABLED` controls page extraction only. SEO, other plugins and file
previews work independently. The viewer handles common Schema.org fields and
local IDs, with expandable properties for other vocabularies. It does not
expand remote contexts or perform RDF inference.
