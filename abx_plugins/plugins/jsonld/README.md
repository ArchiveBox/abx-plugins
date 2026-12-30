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
| `<plugin>/SocialMediaPosting.jsonld`, `DiscussionForumPosting.jsonld`, `Question.jsonld` | Posts, discussions and questions with nested replies. Multiple posts of the same type share an `@graph`. |
| `citationgraph/ScholarlyArticle.jsonld` | ScholarlyArticle graph with authors and references |
| `ytdlp/VideoObject.jsonld`, `AudioObject.jsonld`, `MusicRecording.jsonld`, `graph.jsonld` | Audio, video and song metadata from sanitized sidecars |
| `seo/WebPage.jsonld`, `seo/Article.jsonld` | WebPage or Article derived from Open Graph |
| `imdb/Movie.jsonld`, `mediawiki/Article.jsonld`, `huggingface/SoftwareSourceCode.jsonld` | Movie, article and model metadata |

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
