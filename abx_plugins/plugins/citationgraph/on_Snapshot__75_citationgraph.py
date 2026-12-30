#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Save paper metadata and citations and emit authors' profile URLs as Snapshots."""

import json
import re
import sys
import time
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlsplit

import click

from abx_plugins.plugins.base.filesystem import resolve_contained_file
from abx_plugins.plugins.base.utils import (
    emit_archive_result_record,
    emit_snapshot_record,
    load_config,
    write_text_atomic,
)
from abx_plugins.plugins.citationgraph import (
    DOI,
    MAX_WORKS,
    paper_doi,
    byline_for,
    lookup,
    request_json,
)

# Metadata checks need no binary discovery or Chrome persona file reads.
CONFIG = load_config(hydrate_binaries=False, hydrate_user_agent=False)
SNAP_DIR = Path(CONFIG.SNAP_DIR or ".").resolve()
OUTPUT_DIR = SNAP_DIR / "citationgraph"
PAPERS_FILE = OUTPUT_DIR / "ScholarlyArticle.jsonld"
URLS_FILE = OUTPUT_DIR / "urls.jsonl"


class PaperMetadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.doi = ""
        self.links: dict[str, None] = {}

    def handle_starttag(self, tag, attrs):
        if tag not in {"meta", "a"}:
            return
        fields = dict(attrs)
        if tag == "meta":
            name = (fields.get("name") or fields.get("property") or "").lower()
            if name in {
                "citation_doi",
                "dc.identifier",
                "dc.identifier.doi",
                "prism.doi",
            }:
                self.doi = self.doi or paper_doi(fields.get("content") or "")
        elif CONFIG.CITATIONGRAPH_INCLUDE_REFERENCES and len(self.links) < MAX_WORKS:
            if doi := paper_doi(fields.get("href") or ""):
                self.links[doi] = None

    def handle_data(self, data):
        # Match each text node separately so adjacent SVG titles and footnote
        # numbers cannot become part of a DOI. Script and style are raw data.
        if not CONFIG.CITATIONGRAPH_INCLUDE_REFERENCES or self.cdata_elem:
            return
        for match in DOI.finditer(data):
            if len(self.links) >= MAX_WORKS:
                break
            if doi := paper_doi(match[0]):
                self.links[doi] = None


def discover(url: str) -> tuple[list[str], bool]:
    if doi := paper_doi(url):
        return [doi], True

    # This runs for every snapshot. Probe known files directly so a miss on a
    # remote mount never walks the capture tree or downloads the page again.
    sources = [(SNAP_DIR, "dom/output.html"), (SNAP_DIR, "singlefile/singlefile.html")]
    if url.startswith("file://"):
        parsed = urlsplit(url)
        if parsed.netloc in ("", "localhost"):
            path = Path(unquote(parsed.path))
            sources.append((path.parent, path.name))

    # SingleFile can embed megabytes of media. The paper's own DOI belongs
    # in the HTML head. Only bibliography searches need body text.
    limit = 4 * 1024 * 1024 if CONFIG.CITATIONGRAPH_INCLUDE_REFERENCES else 256 * 1024
    for root, relative in sources:
        try:
            with resolve_contained_file(root, relative) as (source, _info):
                with source.open("rb") as stream:
                    html = stream.read(limit)
        except (OSError, ValueError):
            continue
        if not html:
            continue
        if not CONFIG.CITATIONGRAPH_INCLUDE_REFERENCES:
            html = html.partition(b"</head>")[0]
            if b"10." not in html or not re.search(
                rb"citation_doi|dc\.identifier|prism\.doi",
                html,
                re.I,
            ):
                continue
        page = PaperMetadata()
        page.feed(html.decode("utf-8", errors="replace"))
        page.close()
        if page.doi:
            return [page.doi], True
        # A bibliography identifies cited works, never the author of this page.
        if page.links:
            return list(page.links), False
    return [], False


def paper_works(doi: str, deadline: float) -> list[dict]:
    from concurrent.futures import ThreadPoolExecutor

    # One request per provider, only for the primary paper. A bibliography
    # still uses one batched lookup, never three calls per cited paper.
    path = quote(doi)
    config = CONFIG.model_dump()
    with ThreadPoolExecutor(max_workers=3) as pool:
        alex = pool.submit(lookup, "doi", [doi], deadline, config=config)
        crossref = pool.submit(
            request_json,
            "https://api.crossref.org/works/" + path,
            deadline,
            config=config,
        )
        incoming = pool.submit(
            request_json,
            "https://api.opencitations.net/index/v2/citations/doi:" + path,
            deadline,
            config=config,
        )
        works: list[dict] = alex.result()
        metadata = (crossref.result() or {}).get("message", {})
        citations = incoming.result() or []

    # Keep the existing work/author representation even when only Crossref
    # knows this DOI. Missing identifiers must never be inferred from names.
    if not works and metadata.get("DOI"):
        identifier = "https://doi.org/" + doi
        works = [
            {
                "id": identifier,
                "doi": identifier,
                "title": (metadata.get("title") or [doi])[0],
                "authorships": [
                    {
                        "author": {
                            "display_name": author.get("name")
                            or " ".join(
                                filter(
                                    None,
                                    [author.get("given"), author.get("family")],
                                ),
                            ),
                        },
                        "raw_orcid": author.get("ORCID"),
                    }
                    for author in metadata.get("author", [])
                ],
                "referenced_works": [],
            },
        ]
    if works:
        paper = works[0]
        paper["reference_titles"] = {}
        for ref in metadata.get("reference", []):
            title = ref.get("article-title")
            if ref.get("DOI") and title:
                paper["reference_titles"]["https://doi.org/" + ref["DOI"].lower()] = (
                    title
                )
        # Crossref already supplied the references. Keep publication details
        # from the same record, including conference names missing in OpenAlex.
        for field in (
            "container-title",
            "event",
            "page",
            "published",
            "publisher",
            "type",
            "volume",
            "issue",
            "URL",
        ):
            if metadata.get(field):
                paper[field] = metadata[field]
        if index := paper.pop("abstract_inverted_index", None):
            paper["abstract"] = " ".join(
                word
                for _, word in sorted(
                    (position, word)
                    for word, positions in index.items()
                    for position in positions
                )
            )
        elif metadata.get("abstract"):
            from html import unescape

            paper["abstract"] = unescape(
                re.sub(r"<[^>]+>", " ", metadata["abstract"]),
            ).strip()
        # Source objects include institution trees and full license records.
        # Store just the links and names needed to find alternative copies.
        if paper.get("locations"):
            paper["locations"] = [
                {
                    "landing_page_url": loc.get("landing_page_url"),
                    "pdf_url": loc.get("pdf_url"),
                    "source": (loc.get("source") or {}).get("display_name"),
                    "is_oa": loc.get("is_oa"),
                }
                for loc in paper["locations"]
                if loc.get("landing_page_url") or loc.get("pdf_url")
            ]
        for authorship, author in zip(paper["authorships"], metadata.get("author", [])):
            # Do not associate an ORCID by author order alone.
            if (
                name := " ".join(
                    filter(None, (author.get("given"), author.get("family"))),
                )
            ) and name.casefold() == (
                authorship["author"].get("display_name") or ""
            ).casefold():
                if not authorship.get("raw_orcid") and author.get("ORCID"):
                    authorship["raw_orcid"] = author["ORCID"]
                if not authorship.get("institutions"):
                    authorship["institutions"] = [
                        {"display_name": org["name"]}
                        for org in author.get("affiliation", [])
                        if org.get("name")
                    ]
        # Keep resolvable DOIs separate from OpenAlex IDs: the two sources
        # overlap, so summing their counts would double-count papers.
        for field, values in (
            (
                "references",
                (ref.get("DOI", "") for ref in metadata.get("reference", [])),
            ),
            (
                "citations",
                (
                    pid[4:]
                    for row in citations
                    for pid in row["citing"].split()
                    if pid.startswith("doi:")
                ),
            ),
        ):
            works[0][field] = list(
                dict.fromkeys(
                    "https://doi.org/" + value.lower()
                    for value in values
                    if value and DOI.fullmatch(value) and value.lower() != doi.lower()
                ),
            )
    return works


def resolve_references(works, deadline, include_references):
    """Resolve a neighborhood in at most one batch per identifier type."""
    paper = works[0]
    titles = paper.setdefault("reference_titles", {})
    authors = paper.setdefault("reference_authors", {})

    def remember(work):
        # Compact references still identify the same paper when the response
        # includes both its OpenAlex ID and DOI.
        if work.get("id") and work.get("doi"):
            paper.setdefault("reference_aliases", {})[work["id"]] = work["doi"]
        byline = byline_for(work)
        if title := work.get("title"):
            if key := work.get("id"):
                titles[key] = title
                authors[key] = byline
            if doi := work.get("doi"):
                titles[doi.lower()] = title
                authors[doi.lower()] = byline

    for work in works[1:]:
        remember(work)
    # OpenAlex returns both identifiers. Resolve these first so the DOI
    # batch only needs citing papers and gaps in the saved bibliography.
    refs = paper.get("referenced_works") or []
    related = paper.get("related_works") or []
    urls = refs + related if include_references else related + refs
    ids = [
        u.rsplit("/", 1)[1]
        for u in dict.fromkeys(urls)
        if re.fullmatch(r"https://openalex.org/W\d+", u)
        and u != paper.get("id")
        and (u not in authors or include_references)
    ][:MAX_WORKS]
    if ids:
        for work in lookup(
            "openalex",
            ids,
            deadline,
            config=CONFIG.model_dump(),
            compact=not include_references,
        ):
            remember(work)
            # Related works are labels, never new capture targets.
            if include_references and work.get("id") in refs:
                works.append(work)
    missing = []
    for urls in (paper.get("citations", []), paper.get("references", [])):
        for url in urls:
            doi = url.removeprefix("https://doi.org/")
            if url not in authors and DOI.fullmatch(doi) and len(doi) <= 128:
                missing.append(doi)
            if len(missing) == MAX_WORKS:
                break
        if len(missing) == MAX_WORKS:
            break
    if missing:
        for work in lookup(
            "doi",
            missing,
            deadline,
            config=CONFIG.model_dump(),
            compact=True,
        ):
            remember(work)


def profiles(works: list[dict], depth: int) -> list[dict]:
    records = {}
    for work in works:
        for author in work.get("author", []):
            # OpenAlex can infer an ORCID from other works. Only emit an
            # ORCID supplied for this authorship, never a name-based guess.
            urls = []
            if match := re.fullmatch(
                r"https://openalex.org/(A\d+)",
                author.get("@id") or "",
            ):
                urls.append("https://openalex.org/authors/" + match[1])
            orcid = author.get("identifier") or ""
            if re.fullmatch(r"https://orcid.org/(?:\d{4}-){3}\d{3}[\dX]", orcid):
                urls.append(orcid)
            for profile in urls:
                # Keep all edges in ScholarlyArticle.jsonld, but queue a shared author
                # only once even when they wrote several cited papers.
                records.setdefault(
                    profile,
                    {
                        "type": "Snapshot",
                        "plugin": "citationgraph",
                        "url": profile,
                        "title": author.get("name") or "",
                        "source_url": work["@id"],
                        "depth": depth + 1,
                    },
                )
    return list(records.values())


def paper_graph(works, url, primary):
    """Publish both directions of every saved citation without repeating whole papers."""

    def clean(**values):
        return {
            k: v for k, v in values.items() if v is not None and v != "" and v != []
        }

    def person(entry):
        author = entry.get("author", entry)
        identifier = author.get("id") or entry.get("raw_orcid") or author.get("orcid")
        return clean(
            **{"@type": "Person", "@id": identifier},
            url=identifier,
            identifier=entry.get("raw_orcid"),
            sameAs=author.get("orcid"),
            name=author.get("display_name") or entry.get("raw_author_name"),
            affiliation=[
                clean(
                    **{"@type": "Organization", "@id": org.get("id")},
                    name=org["display_name"],
                    sameAs=org.get("ror"),
                )
                for org in entry.get("institutions") or []
                if org.get("display_name")
            ]
            or [
                {"@type": "Organization", "name": s}
                for s in entry.get("raw_affiliation_strings") or []
            ],
        )

    # A reference may use OpenAlex while Crossref identifies the same work by DOI.
    # Only collapse aliases explicitly supplied by the provider.
    aliases = {w["id"]: w["doi"] for w in works if w.get("id") and w.get("doi")}
    aliases.update(works[0].get("reference_aliases", {}))
    graph = {}

    def article(key):
        key = aliases.get(key, key)
        return graph.setdefault(key, {"@id": key, "@type": "ScholarlyArticle"})

    for work in works:
        post = article(work.get("doi") or work["id"])
        source = work.get("primary_location") or {}
        journal = (work.get("container-title") or [None])[0] or (
            source.get("source") or {}
        ).get("display_name")
        biblio = work.get("biblio") or {}
        post.update(
            clean(
                url=post["@id"],
                headline=work.get("title"),
                author=[person(a) for a in work.get("authorships") or []],
                description=work.get("abstract"),
                datePublished=work.get("publication_date")
                or str(work.get("publication_year") or ""),
                identifier=work.get("doi"),
                sameAs=work.get("id") if work.get("doi") else None,
                isPartOf=clean(
                    **{"@type": "PublicationIssue"},
                    name=journal,
                    issueNumber=work.get("issue") or biblio.get("issue"),
                    isPartOf=clean(
                        **{"@type": "PublicationVolume"},
                        volumeNumber=work.get("volume") or biblio.get("volume"),
                        isPartOf={"@type": "Periodical", "name": journal}
                        if journal
                        else None,
                    ),
                )
                if journal or biblio
                else None,
                publisher={"@type": "Organization", "name": work["publisher"]}
                if work.get("publisher")
                else None,
                pagination=work.get("page"),
                publication={
                    "@type": "PublicationEvent",
                    "name": work["event"].get("name"),
                    "location": work["event"].get("location"),
                }
                if work.get("event")
                else None,
                genre=work.get("type"),
                pageStart=biblio.get("first_page"),
                pageEnd=biblio.get("last_page"),
                keywords=[
                    t["display_name"]
                    for t in work.get("topics") or []
                    if t.get("display_name")
                ],
                encoding=[
                    clean(
                        **{"@type": "MediaObject"},
                        encodingFormat="application/pdf"
                        if loc.get("pdf_url")
                        else None,
                        contentUrl=loc.get("pdf_url"),
                        url=loc.get("landing_page_url"),
                        isAccessibleForFree=loc.get("is_oa"),
                    )
                    for loc in work.get("locations") or []
                    if loc.get("pdf_url") or loc.get("landing_page_url")
                ],
                interactionStatistic=[
                    {
                        "@type": "InteractionCounter",
                        "interactionType": "http://purl.org/spar/cito/cites",
                        "userInteractionCount": row["cited_by_count"],
                        **(
                            {
                                "startTime": f"{row['year']}-01-01",
                                "endTime": f"{row['year']}-12-31",
                            }
                            if row.get("year")
                            else {}
                        ),
                    }
                    for row in [work, *(work.get("counts_by_year") or [])]
                    if isinstance(row.get("cited_by_count"), int)
                ],
            ),
        )

    for work in works:
        post = article(work.get("doi") or work["id"])
        for field in ("references", "referenced_works", "citations", "related_works"):
            for key in work.get(field) or []:
                other = article(key)
                if other is post:
                    continue
                title = work.get("reference_titles", {}).get(key)
                if title:
                    other.setdefault("headline", title)
                authors = work.get("reference_authors", {}).get(key)
                if authors:
                    other.setdefault("author", [person(a) for a in authors])
                # Incoming citations point back to the paper. Related papers
                # are recommendations, never evidence of a citation.
                start, end = (other, post) if field == "citations" else (post, other)
                edges = start.setdefault(
                    "http://purl.org/dc/terms/relation"
                    if field == "related_works"
                    else "citation",
                    [],
                )
                edge = {"@id": end["@id"]}
                if edge not in edges:
                    edges.append(edge)

    document = {"@context": "https://schema.org", "@graph": list(graph.values())}
    if not primary:
        return document
    post = document["@graph"][0]
    post["mainEntityOfPage"] = {"@id": url}
    set_cover(post)
    return document


def set_cover(post):
    # A cache hit reuses only metadata. Attach this snapshot's exact PDF preview.
    post.pop("image", None)
    previews = SNAP_DIR / "pdftoppm" / "papersdl"
    if not previews.parent.is_symlink() and not previews.is_symlink():
        images = [
            p for p in previews.glob("*.pdf.png") if not p.is_symlink() and p.is_file()
        ]
        if len(images) == 1:
            post["image"] = "../" + quote(images[0].relative_to(SNAP_DIR).as_posix())


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True)
@click.option("--depth", type=int, default=0)
def main(url: str, depth: int):
    if not CONFIG.CITATIONGRAPH_ENABLED:
        emit_archive_result_record("skipped", "CITATIONGRAPH_ENABLED=False")
        return
    deadline = time.monotonic() + min(CONFIG.TIMEOUT, CONFIG.CITATIONGRAPH_TIMEOUT)
    try:
        dois, primary = discover(url)
        works = []
        document = {}
        cache = None
        cached = False
        if dois:
            from abx_plugins.plugins.citationgraph.download_cache import cache_key
            from abx_plugins.plugins.base.download_cache import DownloadCache

            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            # The host supplies owner/persona/visibility-checked candidates.
            # A moving page can point at a different DOI on its next capture.
            key, options = cache_key(
                CONFIG.model_dump(),
                url,
                dois=dois,
                primary=primary,
            )
            if not key:
                raise ValueError("Missing paper cache identifier")
            cache = DownloadCache(
                OUTPUT_DIR,
                CONFIG.CITATIONGRAPH_CACHE_TTL,
                key,
                *options,
            )
            if PAPERS_FILE in cache.restore():
                try:
                    document = json.loads(PAPERS_FILE.read_bytes())
                    works = [work for work in document["@graph"] if work.get("url")]
                    cached = bool(works) and all(
                        work.get("@type") == "ScholarlyArticle" and work.get("@id")
                        for work in works
                    )
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    TypeError,
                    AttributeError,
                    RecursionError,
                ):
                    cached = False
            if not cached:
                raw = (
                    paper_works(dois[0], deadline)
                    if primary
                    else lookup("doi", dois, deadline, config=CONFIG.model_dump())
                )
                if primary and raw:
                    resolve_references(
                        raw,
                        deadline,
                        CONFIG.CITATIONGRAPH_INCLUDE_REFERENCES,
                    )
                document = paper_graph(raw, url, primary) if raw else {}
                works = [item for item in document.get("@graph", []) if item.get("url")]
            elif primary:
                set_cover(works[0])
        if not works:
            if OUTPUT_DIR.is_dir():
                PAPERS_FILE.unlink(missing_ok=True)
                URLS_FILE.unlink(missing_ok=True)
            emit_archive_result_record("noresults", "No matching papers")
            return
        records = profiles(works, depth)
        write_text_atomic(PAPERS_FILE, json.dumps(document, ensure_ascii=False) + "\n")
        if cache and not cached:
            cache.remember([PAPERS_FILE])
        # Discovery depth belongs to this crawl, even on a cache hit.
        write_text_atomic(URLS_FILE, "".join(json.dumps(row) + "\n" for row in records))
        for record in records:
            emit_snapshot_record(record)
        emit_archive_result_record(
            "succeeded",
            f"{len(works)} paper{'s' if len(works) != 1 else ''}, {len(records)} author profile{'s' if len(records) != 1 else ''}",
        )
    except HTTPError as error:
        # A quota failure at either stage leaves the requested graph incomplete.
        # Keep OpenAlex's deadline separate from retry_at, which throttles
        # the captured site's host across crawls, not the metadata provider.
        details: dict[str, int | str] = {"status": error.code}
        if error.code == 429:
            for name in (
                "Retry-After",
                "X-RateLimit-Remaining-USD",
                "X-RateLimit-Reset",
            ):
                if value := error.headers.get(name):
                    details[name] = value[:64]
            # Error bodies can include account details. Only keep the reason code.
            try:
                body = json.loads(error.read(4096))
            except (OSError, ValueError, HTTPException, RecursionError):
                body = {}
            reason = body.get("reason") if isinstance(body, dict) else None
            if isinstance(reason, str) and re.fullmatch(r"[a-z_]{1,64}", reason):
                details["reason"] = reason
        emit_archive_result_record(
            "failed",
            f"HTTP {error.code}: {urlsplit(error.url).hostname} {details.get('reason', error.reason)}",
            output_json=details,
        )
        sys.exit(1)
    except (OSError, ValueError, KeyError, TypeError, HTTPException) as error:
        emit_archive_result_record("failed", f"{type(error).__name__}: {error}")
        sys.exit(1)


if __name__ == "__main__":
    main()
