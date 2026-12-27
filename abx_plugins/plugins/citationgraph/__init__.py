import json
import re
import time
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode, urlsplit

from abx_plugins.plugins.base.utils import build_request, resolve_user_agent

MAX_WORKS = 100
DOI = re.compile(r"10\.\d{4,9}/[-._;()/:a-z0-9]+", re.I | re.ASCII)


def paper_doi(value: str) -> str:
    """Use the same paper identifier for capture and collection matches."""
    try:
        url = urlsplit(value)
        path = unquote(url.path).lower()
        if (url.hostname or "").removeprefix("www.") == "arxiv.org":
            arxiv = re.fullmatch(
                r"/(?:abs|pdf|html)/(\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z]+)?/\d{7})(?:v\d+)?(?:\.pdf)?/?",
                path,
            )
            if arxiv:
                return "10.48550/arxiv." + arxiv[1]
    except (TypeError, ValueError, AttributeError):
        return ""
    match = re.search(r"10\.\d{4,9}/\S+", path)
    if not match:
        return ""
    # Preserve punctuation inside a DOI but strip enclosing citation marks.
    doi = match[0].rstrip(".,;:")
    while doi.endswith(")") and doi.count(")") > doi.count("("):
        doi = doi[:-1].rstrip(".,;:")
    doi = re.sub(r"/(?:mediaobjects/[^/]+|-/dcsupplemental)$", "", doi)
    if doi.startswith("10.48550/arxiv."):
        doi = re.sub(r"v\d+$", "", doi)
    elif doi.startswith("10.5281/zenodo."):
        doi = doi.removesuffix(".svg")
    elif doi.startswith(("10.1101/", "10.64898/")):
        doi = re.sub(
            r"(?:v\d+(?:-0)?|\.abstract|\.full(?:\.pdf|\.txt)?|\.supplementary-material|\.article-info|\.article-metrics)+$",
            "",
            doi,
        )
    # Commas and pipes are OpenAlex filter operators even when URL-encoded.
    return doi if len(doi) <= 256 and DOI.fullmatch(doi) else ""


def institutions(entry):
    """Keep publication affiliations small even for large collaborations."""
    return [
        {k: org[k] for k in ("id", "display_name") if org.get(k)}
        for org in (entry.get("institutions") or [])[:3]
        if isinstance(org, dict) and org.get("display_name")
    ]


def byline_for(work):
    # Keep affiliations from the same batched response. Never query
    # researchers separately or substitute their current employer.
    byline = []
    for entry in (work.get("authorships") or [])[:32]:
        a = entry.get("author")
        if not a or not a.get("display_name"):
            continue
        author = {k: a[k] for k in ("id", "display_name", "orcid") if a.get(k)}
        if places := institutions(entry):
            author["institutions"] = places
        byline.append(author)
    return byline


def remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("Citation discovery timed out")
    return seconds


def request_json(url: str, deadline: float, *, config, singleton: bool = True):
    from urllib.request import urlopen

    req = build_request(
        url,
        headers={"User-Agent": resolve_user_agent(config)},
    )
    # The other metadata providers must never receive the OpenAlex key.
    if urlsplit(url).hostname == "api.openalex.org" and config.get(
        "CITATIONGRAPH_OPENALEX_API_KEY",
    ):
        req.add_unredirected_header(
            "Authorization",
            "Bearer " + config.get("CITATIONGRAPH_OPENALEX_API_KEY"),
        )
    try:
        with urlopen(req, timeout=remaining(deadline)) as response:
            return json.load(response)
    except HTTPError as error:
        if singleton and error.code == 404:
            return None
        raise


def lookup(
    field: str,
    ids: list[str],
    deadline: float,
    *,
    config,
    compact=False,
) -> list[dict]:
    # A paper already has a unique identifier. Avoid spending a list query
    # on every capture, but keep bibliographies batched in a single request.
    endpoint = "https://api.openalex.org/works"
    params = {"select": "id,doi,title,authorships"}
    if not compact:
        params["select"] += ",referenced_works,publication_year"
    if len(ids) == 1:
        # A full paper replaces a second lookup in the viewer. Keep the
        # bibliography projection small even for a hundred references.
        if not compact:
            params["select"] += (
                ",publication_date,abstract_inverted_index,primary_location,locations,"
                "topics,counts_by_year,cited_by_count,biblio,related_works"
            )
        prefix = "https://doi.org/" if field == "doi" else ""
        endpoint += "/" + prefix + quote(ids[0])
    else:
        # OpenAlex omits some exact IDs from list results unless the
        # expanded index is included, even when /works/<id> returns a title.
        params["include_xpac"] = "true"
        params.update(filter=field + ":" + "|".join(ids), per_page=str(MAX_WORKS))
    payload = request_json(
        endpoint + "?" + urlencode(params),
        deadline,
        config=config,
        singleton=len(ids) == 1,
    )
    if payload is None:
        return []
    works = [payload] if len(ids) == 1 else payload["results"]
    if not isinstance(works, list):
        raise ValueError("Invalid OpenAlex results")
    return works
