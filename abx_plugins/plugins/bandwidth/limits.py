"""Best-effort spacing between captures from the same public IP."""

import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

# One small read per active runner, independent of the number of URLs or
# crawls. A slow DB or another worker starting concurrently can allow a burst.
_reader = ThreadPoolExecutor(max_workers=1)
_refresh = None
_checked = 0.0
_recent = {}
_local = {}


def _read(host):
    from django.db import DatabaseError, connections

    try:
        recent = {}
        for ip, domain, started, retry in host.recent_snapshot_starts():
            last, until = recent.get((ip, domain), (0, 0))
            recent[ip, domain] = max(last, started), max(until, retry)
        return recent
    except DatabaseError:
        return {}
    finally:
        connections.close_all()


def get_snapshot_admission(host, config, ip_public):
    limits = config.get("BANDWIDTH_RATE_LIMITS")
    if not limits or not any(limits.values()):
        return None

    def refresh(now):
        global _refresh, _checked, _recent
        if _refresh is not None and _refresh.done():
            _recent = _refresh.result()
            _refresh = None
        if _refresh is None and now - _checked >= 2:
            _checked = now
            _refresh = _reader.submit(_read, host)

    # Start reading while the crawl prepares its browser. The scheduler's
    # initial configuration check has no interface and starts no DB work.
    if ip_public:
        refresh(time.time())

    def admit(domain, now):
        refresh(now)
        interval = limits.get(domain, limits.get("*", 0))
        key = ip_public, domain
        started, retry = _recent.get(key, (0, 0))
        due = max(retry, max(_local.get(key, 0), started) + interval)
        if due > now:
            return due
        if interval:
            if len(_local) >= 512:
                _local.pop(next(iter(_local)))
            _local[key] = now
        return None

    return admit


def site_limits(host, config):
    if not hasattr(host, "recent_snapshot_starts"):
        return []
    now = time.time()
    groups, counts, latest = {}, Counter(), {}
    for ip, domain, started, retry, persona, overrides in host.recent_snapshot_starts(
        display=True
    ):
        limits = dict(config.get("BANDWIDTH_RATE_LIMITS") or {})
        if isinstance(overrides, dict):
            limits.update(overrides)
        interval = limits.get(domain, limits.get("*", 0))
        if not isinstance(interval, (int, float)):
            continue
        key = ip, domain
        counts[key] += int(started > now - 60)
        last, until = latest.get(key, (0, 0))
        latest[key] = max(last, started), max(until, retry)
        if interval or retry > now:
            groups[ip, domain, persona] = interval
    rows = []
    for (ip, domain, persona), interval in groups.items():
        last, until = latest[ip, domain]
        rows.append(
            dict(
                ip=ip,
                domain=domain,
                persona=persona,
                interval=interval,
                count=counts[ip, domain],
                retry=max(last + interval, until),
            )
        )
    return rows
