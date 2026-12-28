"""Concurrent browser capture limits."""

from .fixtures import PK

RULE_IDS = {PK}
RETRY_QUERY = (
    # A saved screenshot or DOM can just be the rate-limit page.
    # Chrome emits retry_at for a usable Retry-After response.
    "  (tags__name__exact:blocked AND (\n"
    '    archiveresult__chrome__on_snapshot__30_chrome_navigate__failed__output_str__iregex:"^HTTP 429(:| |$)" OR\n'
    '    archiveresult__chrome__on_snapshot__30_chrome_navigate__failed__output_json__status__regex:"^429$" OR\n'
    '    (archiveresult__chrome__on_snapshot__30_chrome_navigate__failed__output_json__status__regex:"^503$" AND\n'
    '     archiveresult__chrome__on_snapshot__30_chrome_navigate__failed__output_json__retry_at__regex:"^[0-9]{4}-")\n'
    "  )) OR\n"
)


def get_max_concurrent_snapshots(config):
    # The capturing machine owns tab concurrency. Automatic admission also
    # counts non-browser work, so keep the two-tab default in that mode.
    return int(config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"]) or None
