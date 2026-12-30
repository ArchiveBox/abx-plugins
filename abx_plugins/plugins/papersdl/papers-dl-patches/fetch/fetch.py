import asyncio
import hashlib
import json
import os
from typing import Iterable
from urllib.parse import urlsplit

import aiohttp
from bs4 import BeautifulSoup
from loguru import logger
from parse.parse import parse_ids_from_text

from providers import (
    TIMEOUT,
    arxiv,
    biorxiv,
    medrxiv,
    unpaywall,
    europepmc,
    figshare,
    hal,
    ntrs,
    osti,
    pmc,
    publisher,
    scihub,
    zenodo,
)

# Try the common sources individually. On a miss, overlap independent
# metadata requests, but still prefer PDFs in provider order and keep
# mirror discovery last. Four citation workers share the host with Chrome.
provider_groups = [
    ["unpaywall"],
    ["publisher"],
    ["pmc", "europepmc"],
    ["biorxiv", "medrxiv", "zenodo", "figshare"],
    ["ntrs", "osti", "hal"],
    ["scihub"],
    ["arxiv"],
]
all_providers = [provider for group in provider_groups for provider in group]


def match_available_providers(
    providers, available_providers: Iterable[str] | None = None
) -> list[str]:
    "Find the providers that are included in available_providers"
    if available_providers is None:
        return [provider for provider in providers if provider in all_providers]
    # Custom mirrors may be specified as hostnames without their scheme.
    matching_providers = []
    for provider in providers:
        if not provider:
            raise ValueError("Empty provider")
        for mirror in available_providers:
            if provider == mirror or provider == urlsplit(mirror).hostname:
                matching_providers.append(mirror)
    return matching_providers


async def get_urls(session, identifier, providers, *, downloaded=None):
    urls = []
    if providers == "all":
        providers = all_providers
    else:
        providers = [provider.strip() for provider in providers.split(",")]
    logger.info(f"given providers: {providers}")

    matching_providers = match_available_providers(providers)
    logger.info(f"matching providers: {matching_providers}")
    for mp in matching_providers:
        if mp == "unpaywall":
            urls.extend(await unpaywall.get_urls(session, identifier))
        if mp == "europepmc":
            urls.extend(await europepmc.get_urls(session, identifier))
        if mp == "biorxiv":
            urls.extend(await biorxiv.get_urls(session, identifier))
        if mp == "medrxiv":
            urls.extend(await medrxiv.get_urls(session, identifier))
        if mp == "publisher":
            urls.extend(
                await publisher.get_urls(session, identifier, downloaded=downloaded)
            )
        if mp == "pmc":
            urls.extend(await pmc.get_urls(session, identifier))
        if mp == "zenodo":
            urls.extend(await zenodo.get_urls(session, identifier))
        if mp == "figshare":
            urls.extend(await figshare.get_urls(session, identifier))
        if mp == "ntrs":
            urls.extend(await ntrs.get_urls(session, identifier))
        if mp == "osti":
            urls.extend(await osti.get_urls(session, identifier))
        if mp == "hal":
            urls.extend(await hal.get_urls(session, identifier))
        if mp == "scihub":
            urls.extend(await scihub.get_direct_urls(session, identifier))
        if mp == "arxiv":
            urls.append(await arxiv.get_url(identifier))

    # if the catch-all "scihub" provider isn't given, we look for
    # specific Sci-Hub urls. if we find specific Sci-Hub URLs in the
    # user input, we only use those
    # Retired provider names must never trigger a mirror directory request.
    specific_providers = [
        p
        for p in providers
        if p and p not in matching_providers and p.casefold() != "scidb"
    ]
    if "scihub" not in providers and specific_providers:
        matching_scihub_urls = match_available_providers(
            specific_providers, await scihub.get_available_scihub_urls()
        )
        logger.info(f"matching scihub urls: {matching_scihub_urls}")
        if len(matching_scihub_urls) > 0:
            urls.extend(
                await scihub.get_direct_urls(
                    session, identifier, base_urls=matching_scihub_urls
                )
            )

    return urls


async def fetch(session, identifier, providers) -> tuple | None:
    errors = []

    # catch exceptions so that they don't cancel the task group
    async def get_wrapper(url):
        try:
            headers = None
            if urlsplit(url).hostname in {
                "pmc.ncbi.nlm.nih.gov",
                "www.biorxiv.org",
                "www.medrxiv.org",
            }:
                # These public download servers reject the generic aiohttp UA.
                # Keep other providers' existing defaults and honor -A overrides.
                headers = {
                    "User-Agent": session.headers.get("User-Agent", pmc.USER_AGENT)
                }
            async with session.get(url, timeout=TIMEOUT, headers=headers) as response:
                response.raise_for_status()
                content = await response.read()
                source = str(response.url)
                if not content.startswith(b"%PDF-"):
                    completed = await pmc.complete_pdf_download(
                        session, response.url, content, headers
                    )
                    if completed:
                        content, source = completed
                # Repositories may serve PDFs as application/octet-stream;
                # conversely a PDF content type alone does not prove a PDF.
                if content.startswith(b"%PDF-"):
                    return content, source
                logger.info(
                    "No PDF returned (host={}, HTTP {}, type={!r}, bytes={})",
                    urlsplit(source).hostname,
                    response.status,
                    response.headers.get("Content-Type", "")[:120],
                    len(content),
                )
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.error("error: {}: {}", type(e).__name__, e)
            if not isinstance(e, aiohttp.ClientResponseError) or e.status != 404:
                errors.append(e)
        return None

    selected = (
        all_providers
        if providers == "all"
        else [p.strip() for p in providers.split(",")]
    )
    # Validate the entire selection before starting any provider lookup.
    for provider in selected:
        if provider in all_providers or provider.casefold() == "scidb":
            continue
        mirror = urlsplit(provider if "://" in provider else "//" + provider)
        if not mirror.hostname or "." not in mirror.hostname:
            raise ValueError(f"Unknown provider: {provider!r}")
    if any(p.casefold() == "scidb" for p in selected):
        logger.warning("scidb is disabled")
        selected = [p for p in selected if p and p.casefold() != "scidb"]
        if not selected:
            raise ValueError("scidb is disabled")
    seen = set()

    async def download(urls):
        urls = list(dict.fromkeys(url for url in urls if url and url not in seen))
        seen.update(urls)
        tasks = [asyncio.create_task(get_wrapper(url)) for url in urls]
        try:
            for task in asyncio.as_completed(tasks):
                result = await task
                if result is not None:
                    return result
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return None

    # Explicit selections are strictly sequential, including custom mirrors.
    groups = provider_groups if providers == "all" else [[p] for p in selected]
    for group in groups:
        downloaded = {}
        lookups = {
            provider: asyncio.create_task(
                get_urls(session, identifier, provider, downloaded=downloaded)
            )
            for provider in group
        }
        try:
            for provider, lookup in lookups.items():
                try:
                    urls = await lookup
                except (aiohttp.ClientError, asyncio.TimeoutError) as error:
                    logger.error(
                        "{} discovery failed: {}: {}",
                        provider,
                        type(error).__name__,
                        error,
                    )
                    errors.append(error)
                    continue
                # Publisher discovery can itself return a PDF. Reuse those
                # bytes without bypassing the CLI's identity checks.
                for url in urls:
                    if url in downloaded:
                        return downloaded[url], url
                result = await download(urls)
                if result is not None:
                    return result
        finally:
            # A successful earlier provider owns the result. Do not leave
            # sibling requests running after closing their shared session.
            for lookup in lookups.values():
                lookup.cancel()
            await asyncio.gather(*lookups.values(), return_exceptions=True)
    if errors:
        kinds = ", ".join(dict.fromkeys(type(error).__name__ for error in errors))
        raise RuntimeError(
            f"No PDF downloaded; {len(errors)} provider request(s) failed ({kinds})"
        ) from errors[0]
    return None


def save(data, path):
    """
    Save a file give data and a path.
    """
    try:
        logger.info(f"Saving file to {path}")

        with open(path, "wb") as f:
            f.write(data)
    except Exception as e:
        logger.error(f"Failed to write to {path} {e}")
        raise e


def generate_name(content):
    "Generate unique filename for paper"

    pdf_hash = hashlib.md5(content).hexdigest()
    return f"{pdf_hash}" + ".pdf"


def rename(out_dir, path, name=None, identifier=None) -> str:
    """
    Renames a PDF to either the given name or its appropriate title, if
    possible. Adds the PDF extension. Returns the new path if renaming was
    successful, or the original path if not.
    """

    # Each citation runs in its own process. Failed searches have no PDF
    # to name and should never load the metadata extraction libraries.
    import pdf2doi

    logger.info("Finding paper title")
    pdf2doi.config.set("verbose", False)

    try:
        if name is None:
            # The query already identifies the paper. Rediscovering an identity
            # from PDF text can resolve a bibliography DOI and name these bytes
            # after a cited work. Unavailable/ambiguous metadata must keep the
            # content-hash name, not start another identity search.
            identifiers = parse_ids_from_text(identifier or "", ["doi"])
            if len(identifiers) != 1:
                return path
            known = identifiers[0]
            raw_validation_info = pdf2doi.finders.validate(known["id"], known["type"])
            if not raw_validation_info:
                return path
            if isinstance(raw_validation_info, (str, bytes, bytearray)):
                validation_info = json.loads(raw_validation_info)
            else:
                validation_info = raw_validation_info
            name = validation_info.get("title")

        if name:
            name = BeautifulSoup(name, "html.parser").get_text()
            name = name.replace("/", "_").replace("\\", "_")
            encoded_name = name.encode("utf-8")
            suffix = ".pdf"
            if len(encoded_name) + len(suffix) > 255:
                # Object stores may accept names that a local VFS cache cannot.
                # Keep complete UTF-8 characters and distinguish shared prefixes.
                suffix = f"-{hashlib.sha256(encoded_name).hexdigest()[:12]}.pdf"
                name = encoded_name[: 255 - len(suffix)].decode(
                    "utf-8", errors="ignore"
                )
            name += suffix
            new_path = os.path.join(out_dir, name)
            os.rename(path, new_path)
            logger.info(f"File renamed to {new_path}")
            return new_path
        else:
            return path
    except Exception as e:
        logger.error(f"Couldn't get paper title from PDF at {path}: {e}")
        return path
