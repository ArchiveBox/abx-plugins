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
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if host != "arxiv.org" and not host.endswith(".arxiv.org"):
        return None
    match = re.fullmatch(
        rf"/(?:abs|pdf|html)/({ARXIV_ID})(?:\.pdf)?/?",
        unquote(parsed.path),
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
    arxiv_id = extract_arxiv_id_from_doi(identifier)
    if arxiv_id:
        return f"arxiv:{arxiv_id.lower()}"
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
