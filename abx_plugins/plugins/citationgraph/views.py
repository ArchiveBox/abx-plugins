"""Collection lookups for the trusted, signed-in Citation Graph previewer."""

import json
import re
import time
from hashlib import sha256
from http.client import HTTPException
from pathlib import Path
from uuid import UUID

from django.http import (
    Http404,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseNotAllowed,
    JsonResponse,
)
from django.template import Context, Engine
from django.urls import reverse
from django.views.decorators.cache import never_cache

from abx_plugins.plugins.citationgraph import (
    MAX_WORKS,
    byline_for,
    institutions,
    lookup,
    paper_doi,
)


def identifier(url):
    if doi := paper_doi(url):
        return "https://doi.org/" + doi
    if isinstance(url, str) and re.fullmatch(r"https?://openalex\.org/W\d+", url, re.I):
        return "https://openalex.org/" + url.rsplit("/", 1)[1].upper()
    return ""


def papers(document):
    """Project the fields used for collection matching from the saved graph."""
    if not isinstance(document, dict) or not isinstance(document.get("@graph"), list):
        raise ValueError("Missing paper graph")
    nodes = {
        item["@id"]: item
        for item in document["@graph"]
        if isinstance(item, dict) and item.get("@id")
    }
    rows = []
    incoming = {}
    for item in nodes.values():
        for ref in item.get("citation", []):
            incoming.setdefault(ref["@id"], []).append(item["@id"])
    for key, item in nodes.items():
        if not item.get("url"):
            continue
        authors = []
        for person in item.get("author", []):
            authors.append(
                {
                    "author": {
                        "id": person.get("@id"),
                        "display_name": person.get("name"),
                        "orcid": person.get("identifier") or person.get("sameAs"),
                    },
                    "institutions": [
                        {"id": org.get("@id"), "display_name": org["name"]}
                        for org in person.get("affiliation", [])
                    ],
                },
            )
        refs = [ref["@id"] for ref in item.get("citation", [])]
        date = item.get("datePublished", "")
        rows.append(
            {
                "id": item.get("sameAs", key),
                "doi": item.get("identifier"),
                "title": item.get("headline"),
                "publication_year": int(date[:4]) if date[:4].isdigit() else None,
                "authorships": authors,
                "references": [r for r in refs if r.startswith("https://doi.org/")],
                "referenced_works": [
                    nodes.get(r, {}).get("sameAs", r)
                    for r in refs
                    if nodes.get(r, {})
                    .get("sameAs", r)
                    .startswith("https://openalex.org/")
                ],
                "citations": incoming.get(key, []),
                "related_works": [
                    r["@id"] for r in item.get("http://purl.org/dc/terms/relation", [])
                ],
                "reference_titles": {
                    k: n["headline"] for k, n in nodes.items() if n.get("headline")
                },
            },
        )
    return rows


def author_search(paper):
    terms = []
    authors = set()
    orcids = set()
    for entry in paper.get("authorships", []):
        author = entry.get("author") or {}
        if author.get("id"):
            authors.add(author["id"])
        if orcid := entry.get("raw_orcid") or author.get("orcid"):
            orcids.add(orcid)
        # Only lowercase words participate in the fast index pass. Discard
        # initials and punctuation so a byline cannot inject search operators.
        name = author.get("display_name") or entry.get("raw_author_name") or ""
        words = [
            w
            for w in re.findall(r"[^\W\d_]+", name.casefold())
            if 2 <= len(w) <= 48 and w not in {"or", "and", "not"}
        ]
        if len(words) >= 2 and len(terms) < 6:
            term = f"({words[-1]} {words[0]})"
            if term not in terms:
                terms.append(term)
    if doi := identifier(paper.get("doi") or ""):
        terms.append("linksto:" + json.dumps(doi))
    return " OR ".join(terms), authors, orcids


def neighbors(host, request, paper, pk):
    """Check identifiers together, then spend a single search pass on the authors."""
    urls = {}
    for field in ("references", "citations", "related_works", "referenced_works"):
        for value in paper.get(field) or []:
            if not isinstance(value, str) or len(value) > 512:
                continue
            key = identifier(value)
            if not key or key in urls:
                continue
            if key.startswith("https://doi.org/"):
                doi = key[16:]
                urls[key] = [
                    f"{scheme}://{domain}/{suffix}"
                    for suffix in dict.fromkeys([doi, doi.upper()])
                    for domain in ("doi.org", "dx.doi.org")
                    for scheme in ("https", "http")
                ]
            else:
                urls[key] = [key]
            if len(urls) == 128:
                break
        if len(urls) >= 128:
            break
    candidates = [u for variants in urls.values() for u in variants]
    rows = {}
    for start in range(0, len(candidates), 512):
        for row in host.collection_records(
            request,
            urls=candidates[start : start + 512],
            outputs=("citationgraph",),
            limit=512,
        )["records"]:
            rows[str(row["id"])] = row

    query, authors, orcids = author_search(paper)
    doi = identifier(paper.get("doi") or "")
    hits = []
    if query:
        for row in host.collection_records(
            request,
            query=query,
            outputs=("citationgraph",),
            limit=32,
        )["records"]:
            key = str(row["id"])
            if key.replace("-", "") != pk and (
                not doi or identifier(row["url"]) != doi
            ):
                rows[key] = row
                hits.append(key)

    # Only inspect a short list of actual saved works. A mention in a
    # bibliography is not evidence that someone wrote the citing paper.
    ids = [key for key in hits if identifier(rows[key]["url"])]
    ids.extend(key for key in hits if key not in ids)
    ids.extend(key for key in rows if key not in hits)
    ids = [key for key in ids if "citationgraph" in rows[key]["outputs"]]
    files = (
        host.snapshot_output_files(
            request,
            ids=ids[:8],
            paths=["citationgraph/scholarly-article.jsonld"],
        )
        if ids
        else {}
    )
    references = set(paper.get("referenced_works") or [])
    results = []
    for key, row in rows.items():
        url = identifier(row["url"])
        item = {
            "id": key.replace("-", ""),
            "url": url,
            "title": row["title"][:240] or url or row["domain"],
            "archived": row["status"] == "sealed" and row["size"] > 0,
            "match": "mention" if key in hits else "",
            "has_paper": "citationgraph" in row["outputs"],
        }
        if key in files:
            try:
                work = papers(json.loads(files[key][1]))[0]
                if not isinstance(work, dict) or not isinstance(
                    work.get("authorships"),
                    list,
                ):
                    raise ValueError("Invalid saved work")
                # A saved bibliography alone doesn't identify its containing article.
                if url:
                    matches = url in (identifier(work.get("doi") or ""), work.get("id"))
                else:
                    matches = (
                        row["title"]
                        and row["title"].casefold()
                        == (work.get("title") or "").casefold()
                    )
                if not matches:
                    raise ValueError("Different paper")
                shared = [
                    a["author"].get("display_name")
                    for a in work["authorships"]
                    if a["author"].get("id") in authors
                    or (a.get("raw_orcid") or a["author"].get("orcid")) in orcids
                ]
                shared_refs = len(
                    references.intersection(work.get("referenced_works", [])),
                )
                item.update(
                    title=work.get("title") or item["title"],
                    work=work.get("id"),
                    year=work.get("publication_year"),
                    # Reuse only the works already read in this user's scope.
                    # The graph needs overlap, not the entire bibliography.
                    referenced_works=(work.get("referenced_works") or [])[:64],
                    authorships=[
                        {
                            "institutions": institutions(a),
                            "author": {
                                k: a["author"][k]
                                for k in ("id", "display_name", "orcid")
                                if a["author"].get(k)
                            },
                        }
                        for a in work["authorships"][:32]
                        if a["author"].get("display_name")
                    ],
                )
                if shared:
                    item.update(match="author", authors=shared)
                elif shared_refs:
                    item.update(match="references", shared=shared_refs)
            except (TypeError, ValueError, KeyError, IndexError, AttributeError):
                pass
        results.append(item)
    return {
        "records": results,
        "checked": list(urls) if request.user.has_perm("crawls.add_crawl") else [],
    }


def paper_titles(request, paper, config):
    from django.core.cache import cache

    # Accept positions in the authorized bibliography, never a client-supplied
    # list of identifiers or a provider URL. One click is at most one batch.
    field = request.GET["titles"]
    if field not in ("references", "referenced_works", "citations", "related_works"):
        raise Http404
    links = paper.get(field) or []
    indices = request.GET.get("indices", "").split(",")
    if len(indices) > MAX_WORKS:
        raise Http404
    keys = {}
    for value in indices:
        if not value.isdecimal() or len(value) > 9 or int(value) >= len(links):
            raise Http404
        url = links[int(value)]
        if (
            not isinstance(url, str)
            or len(url) > 160
            or url in paper.get("reference_titles", {})
        ):
            continue
        key = identifier(url)
        if key:
            keys[key] = url
    if not keys:
        return JsonResponse({})
    prefix = (
        "https://doi.org/"
        if next(iter(keys)).startswith("https://doi.org/")
        else "https://openalex.org/"
    )
    ttl = config.get("CITATIONGRAPH_CACHE_TTL", 7776000)
    cache_keys = {
        key: f"citationgraph:{request.user.pk}:" + sha256(key.encode()).hexdigest()
        for key in keys
    }
    found = cache.get_many(cache_keys.values()) if ttl else {}
    missing = [
        key.removeprefix(prefix)
        for key in keys
        if key.startswith(prefix) and cache_keys[key] not in found
    ]
    if missing:
        try:
            results = lookup(
                "doi" if prefix == "https://doi.org/" else "openalex",
                missing,
                time.monotonic() + config.get("CITATIONGRAPH_TIMEOUT", 8),
                config=config,
                compact=True,
            )
        except (OSError, HTTPException, ValueError, KeyError):
            return JsonResponse({}, status=502)
        for work in results:
            for raw in (work.get("doi"), work.get("id")):
                key = identifier(raw or "")
                if key in keys and work.get("title"):
                    found[cache_keys[key]] = [work["title"], byline_for(work)]
        if ttl:
            cache.set_many(found, timeout=None if ttl < 0 else ttl)
    return JsonResponse(
        {keys[k]: found[v] for k, v in cache_keys.items() if v in found},
    )


@never_cache
def view(request, pk, *, host):
    from django.contrib.auth.views import redirect_to_login

    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    user = host.authenticate(request)
    if not user or not user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if not user.is_active or not host.can_view_snapshots(request):
        return HttpResponseForbidden()
    try:
        pk = UUID(pk).hex
    except ValueError:
        raise Http404
    # Never grant a snapshot origin access to a signed-in viewer's library.
    # Read only the fixed output under the current user's collection scope.
    files = host.snapshot_output_files(
        request,
        ids=[pk],
        paths=["citationgraph/scholarly-article.jsonld"],
    )
    if not files:
        raise Http404
    try:
        document = json.loads(next(iter(files.values()))[1])
        works = papers(document)
        index = int(request.GET.get("previewer_paper", 0))
        if (
            not isinstance(works, list)
            or not 0 <= index < len(works)
            or not isinstance(works[index], dict)
        ):
            raise Http404
    except (ValueError, TypeError, KeyError, AttributeError):
        raise Http404
    if "neighbors" in request.GET:
        return JsonResponse(neighbors(host, request, works[index], pk))
    config = host.request_config(request)
    enabled = config.get("CITATIONGRAPH_ENABLED", True)
    if "titles" in request.GET:
        # A disabled hook can still display its saved output offline.
        # Only an enabled plugin may make a new provider request.
        if not enabled:
            return HttpResponseForbidden()
        return paper_titles(request, works[index], config)
    engine = Engine.get_default()
    template = Engine(
        dirs=[str(Path(__file__).parent), *engine.dirs],
        libraries=engine.libraries,
    ).get_template("templates/previewers/citations.html")
    return HttpResponse(
        template.render(
            Context(
                {
                    "request": request,
                    "collection": True,
                    "enabled": enabled,
                    "works": document,
                    "paper_index": index,
                    "neighbors": neighbors(host, request, works[index], pk),
                    "snapshot_details_url": reverse("Snapshot", args=[pk]),
                },
            ),
        ),
    )
