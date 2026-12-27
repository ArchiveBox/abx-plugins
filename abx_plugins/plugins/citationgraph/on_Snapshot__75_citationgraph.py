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
WORKS_FILE = OUTPUT_DIR / "works.json"
POST_FILE = OUTPUT_DIR / "citationgraph.json"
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
        for authorship in work["authorships"]:
            author = authorship["author"]
            # OpenAlex can infer an ORCID from other works. Only emit an
            # ORCID supplied for this authorship, never a name-based guess.
            urls = []
            if match := re.fullmatch(
                r"https://openalex.org/(A\d+)",
                author.get("id") or "",
            ):
                urls.append("https://openalex.org/authors/" + match[1])
            orcid = authorship.get("raw_orcid") or ""
            if re.fullmatch(r"https://orcid.org/(?:\d{4}-){3}\d{3}[\dX]", orcid):
                urls.append(orcid)
            for profile in urls:
                # Keep all edges in works.json, but queue a shared author
                # only once even when they wrote several cited papers.
                records.setdefault(
                    profile,
                    {
                        "type": "Snapshot",
                        "plugin": "citationgraph",
                        "url": profile,
                        "title": author.get("display_name")
                        or authorship.get("raw_author_name")
                        or "",
                        "source_url": work.get("doi") or work["id"],
                        "depth": depth + 1,
                    },
                )
    return list(records.values())


def paper_post(paper, url):
    """Publish the primary paper in the same JSON-LD form as other posts."""
    authors = []
    for entry in paper["authorships"]:
        author = entry["author"]
        if name := author.get("display_name") or entry.get("raw_author_name"):
            person = {"@type": "Person", "name": name}
            if (
                profile := entry.get("raw_orcid")
                or author.get("orcid")
                or author.get("id")
            ):
                person["url"] = profile
            authors.append(person)
    post = {
        "@context": "https://schema.org",
        "@type": "ScholarlyArticle",
        "url": paper.get("doi") or url,
        "headline": paper.get("title"),
        "author": authors,
        "description": paper.get("abstract"),
        "datePublished": paper.get("publication_date"),
    }
    # The PDF and its preview belong to this capture, even when the paper
    # came from cache. Never assign an arbitrary attachment as its cover.
    previews = SNAP_DIR / "pdftoppm" / "papersdl"
    if not previews.parent.is_symlink() and not previews.is_symlink():
        images = [
            p for p in previews.glob("*.pdf.png") if not p.is_symlink() and p.is_file()
        ]
        if len(images) == 1:
            post["image"] = "../" + quote(images[0].relative_to(SNAP_DIR).as_posix())
    return {key: value for key, value in post.items() if value}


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
        cache = None
        cached = False
        if dois:
            from abx_plugins.plugins.base.download_cache import DownloadCache

            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            # The host supplies owner/persona/visibility-checked candidates.
            # A moving page can point at a different DOI on its next capture.
            options = [CONFIG.CITATIONGRAPH_INCLUDE_REFERENCES]
            if not paper_doi(url):
                options.extend((dois, primary))
            cache = DownloadCache(
                OUTPUT_DIR,
                CONFIG.CITATIONGRAPH_CACHE_TTL,
                url,
                *options,
            )
            if WORKS_FILE in cache.restore():
                try:
                    works = json.loads(WORKS_FILE.read_bytes())
                    cached = (
                        isinstance(works, list)
                        and bool(works)
                        and all(
                            isinstance(work, dict)
                            and isinstance(work.get("authorships"), list)
                            for work in works
                        )
                    )
                except (OSError, ValueError):
                    pass
            if not cached:
                works = (
                    paper_works(dois[0], deadline)
                    if primary
                    else lookup("doi", dois, deadline, config=CONFIG.model_dump())
                )
        if primary and works and (not cached or "reference_authors" not in works[0]):
            # Upgrade older cached metadata without repeating its provider
            # lookups or expanding the list of authors queued for capture.
            resolve_references(
                works,
                deadline,
                not cached and CONFIG.CITATIONGRAPH_INCLUDE_REFERENCES,
            )
            cached = False
        records = profiles(works, depth)
        # A page listing DOIs is not itself the first paper it references.
        if primary and works:
            write_text_atomic(
                POST_FILE,
                json.dumps(paper_post(works[0], url), ensure_ascii=False) + "\n",
            )
        elif OUTPUT_DIR.is_dir():
            POST_FILE.unlink(missing_ok=True)
        if not works:
            if OUTPUT_DIR.is_dir():
                WORKS_FILE.unlink(missing_ok=True)
                URLS_FILE.unlink(missing_ok=True)
            emit_archive_result_record("noresults", "No matching papers")
            return
        if cache and not cached:
            write_text_atomic(WORKS_FILE, json.dumps(works, ensure_ascii=False) + "\n")
            cache.remember([WORKS_FILE])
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
