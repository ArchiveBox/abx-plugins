import re
from urllib.parse import unquote, urlsplit

ARXIV_ID = r"(?:\d{4}\.\d{4,5}|[a-z-]+(?:\.[a-z]+)?/\d{7})(?:v\d+)?"


def extract_doi_from_url(url: str) -> str | None:
    """Extract DOI from common paper URLs."""
    # Match DOI pattern in URL
    doi_pattern = r"10\.\d{4,}/[^\s]+"
    match = re.search(doi_pattern, unquote(urlsplit(url).path))
    if match:
        return match.group(0)
    return None


def extract_arxiv_id_from_doi(doi: str) -> str | None:
    """Extract arXiv identifier from arXiv DOI format."""
    match = re.fullmatch(rf"10\.48550/arXiv\.({ARXIV_ID})", doi, re.IGNORECASE)
    if not match:
        return None
    return match.group(1)


def extract_arxiv_id_from_url(url: str) -> str | None:
    """Extract arXiv identifier from common arxiv.org URL paths."""
    match = re.search(
        rf"arxiv\.org/(?:abs|pdf|html)/({ARXIV_ID})",
        unquote(url),
        re.IGNORECASE,
    )
    if not match:
        return None
    return match.group(1)


def normalize_identifier(identifier: str) -> str:
    """Remove citation punctuation and unify arXiv DOI/URL/text references."""
    identifier = identifier.strip().rstrip(".,;:")
    while identifier.endswith(")") and identifier.count(")") > identifier.count("("):
        identifier = identifier[:-1].rstrip(".,;:")
    # Publisher links embed DOIs inside asset and navigation URLs. Strip
    # only known routes: slashes, dots, parentheses and version numbers
    # can all be part of a real DOI (including a distinct cited work).
    identifier = re.sub(
        r"/(?:MediaObjects/[^/]+|-/DCSupplemental)$",
        "",
        identifier,
        flags=re.IGNORECASE,
    )
    identifier = re.sub(
        r"^(10\.5281/zenodo\.\d+)\.svg$",
        r"\1",
        identifier,
        flags=re.IGNORECASE,
    )
    identifier = re.sub(
        r"^(10\.(?:1101|64898)/(?:\d{4}\.\d{2}\.\d{2}\.)?\d+(?:v\d+)?)"
        r"\.(?:abstract|full(?:\.(?:pdf|txt)|-text)?|ppt|article-(?:info|metrics)|supplementary-material)$",
        r"\1",
        identifier,
        flags=re.IGNORECASE,
    )
    # bioRxiv pager links can end in v1-0. A bare -0 without the
    # version marker may instead be part of the original identifier.
    identifier = re.sub(
        r"^(10\.(?:1101|64898)/[\d.]+v\d+)-0$",
        r"\1",
        identifier,
        flags=re.IGNORECASE,
    )
    arxiv_id = extract_arxiv_id_from_doi(identifier)
    if arxiv_id:
        return f"arXiv:{arxiv_id.lower()}"
    return identifier.lower()


def is_acl_anthology_paper(url: str) -> bool:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc.lower() not in {"aclanthology.org", "www.aclanthology.org"}
        or parts.query
        or parts.fragment
    ):
        return False
    # Volume URLs and front matter are not individual papers.
    return (
        re.fullmatch(
            r"/(?:[0-9]{4}\.[a-z0-9]+-[a-z0-9]+\.[1-9][0-9]*"
            r"|[A-Z][0-9]{2}-[0-9]{2}(?:0[1-9]|[1-9][0-9]))/?",
            parts.path,
        )
        is not None
    )


def direct_paper_identifier(url: str) -> str | None:
    if is_acl_anthology_paper(url):
        return url
    # Preserve an explicitly requested bioRxiv/medRxiv version in its URL.
    if (urlsplit(url).hostname or "").removeprefix("www.") in {
        "biorxiv.org",
        "medrxiv.org",
    }:
        if extract_doi_from_url(url):
            return url
    doi = extract_doi_from_url(url)
    arxiv_id = extract_arxiv_id_from_url(url)
    if doi or arxiv_id:
        return normalize_identifier(doi or f"arXiv:{arxiv_id}")
    return None
