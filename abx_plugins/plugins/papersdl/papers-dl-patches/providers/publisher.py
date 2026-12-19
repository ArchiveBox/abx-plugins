"""Discover PDFs advertised by DOI destinations and publisher landing pages."""

import asyncio
import re
from urllib.parse import quote, urljoin, urlsplit

import aiohttp
from bs4 import BeautifulSoup
from loguru import logger

from parse.parse import find_pdf_url

TIMEOUT = aiohttp.ClientTimeout(total=30)
ACL_ANTHOLOGY_HOSTS = {"aclanthology.org", "www.aclanthology.org"}
# The uv-managed papers-dl process has its own modules. Keep this grammar
# aligned with is_acl_anthology_paper in the ArchiveBox plugin.
ACL_ARTICLE_PATH = re.compile(
    r"/(?:[0-9]{4}\.[a-z0-9]+-[a-z0-9]+\.[1-9][0-9]*"
    r"|[A-Z][0-9]{2}-[0-9]{2}(?:0[1-9]|[1-9][0-9]))/?",
)


def _is_acl_origin(parts) -> bool:
    return parts.scheme == "https" and parts.netloc.lower() in ACL_ANTHOLOGY_HOSTS


async def get_urls(session, identifier, headers=None, *, downloaded=None):
    identifier = identifier.strip()
    if urlsplit(identifier).scheme in ("http", "https"):
        url = identifier
    elif re.match(r"^10\.\d{4,9}/\S+$", identifier):
        url = "https://doi.org/" + quote(identifier, safe="/")
    else:
        return []

    requested = urlsplit(url)
    acl_path = (
        requested.path.rstrip("/")
        if _is_acl_origin(requested)
        and not (requested.query or requested.fragment)
        and ACL_ARTICLE_PATH.fullmatch(requested.path)
        else ""
    )
    acl_pdf = f"{acl_path}.pdf"

    logger.info("Searching publisher: {}", url)
    try:
        async with session.get(url, timeout=TIMEOUT, headers=headers) as response:
            response.raise_for_status()
            page_url = str(response.url)
            if acl_path:
                landed = urlsplit(page_url)
                if not _is_acl_origin(landed) or landed.path.rstrip("/") not in {
                    acl_path,
                    acl_pdf,
                }:
                    return []
            content = await response.read()
            if content.startswith(b"%PDF-"):
                # A DOI can resolve directly to the PDF. Reuse this exact response
                # because a second GET may expire or return a different document.
                if downloaded is not None:
                    downloaded[page_url] = content
                return [page_url]
        page = BeautifulSoup(content, "html.parser")
        base = page.find("base", href=True)
        if base:
            page_url = urljoin(page_url, base["href"])
        candidates = [
            tag.get("content")
            for tag in page.find_all(
                "meta",
                attrs={"name": re.compile(r"^citation_pdf_url$", re.IGNORECASE)},
            )
        ]
        if not acl_path:
            candidates.extend(
                tag.get("href")
                for tag in page.find_all("link", href=True)
                if tag.get("type", "").split(";")[0].lower() == "application/pdf"
            )
            candidates.append(find_pdf_url(content))
        urls = []
        for candidate in candidates:
            if candidate:
                pdf_url = urljoin(page_url, candidate.strip())
                pdf = urlsplit(pdf_url)
                if acl_path and (
                    not _is_acl_origin(pdf)
                    or pdf.path != acl_pdf
                    or pdf.query
                    or pdf.fragment
                ):
                    continue
                if pdf.scheme in ("http", "https") and pdf_url not in urls:
                    urls.append(pdf_url)
        if not urls:
            logger.info(
                "No publisher PDF metadata (host={}, HTTP {}, type={!r}, bytes={}, title={!r})",
                urlsplit(page_url).hostname,
                response.status,
                response.headers.get("Content-Type", "")[:120],
                len(content),
                page.title.get_text(strip=True)[:120] if page.title else "",
            )
        return urls
    except (aiohttp.ClientError, asyncio.TimeoutError) as error:
        if isinstance(error, aiohttp.ClientResponseError) and error.status == 404:
            return []
        raise
    except ValueError as error:
        logger.info(
            "Couldn't discover a publisher PDF: {}: {}", type(error).__name__, error
        )
        return []
