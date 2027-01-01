"""Domain Rate Limits use hook starts as a proxy for requests."""

import time
from functools import lru_cache
from struct import Struct
from concurrent.futures import ThreadPoolExecutor

SCOPES = {
    "min:iface__ip_public": "Req / per minute / per ArchiveBox IP",
    "min:global": "Req / per minute / global",
    "day:iface__ip_public": "Req / per day / per ArchiveBox IP",
    "day:global": "Req / per day / global",
}
WINDOWS = {"min": 60, "day": 86400}
_reader = ThreadPoolExecutor(max_workers=1)
_pending, _checked, _counts = {}, {}, {}


def _read(host, window):
    # Fold subdomains and Personas sharing a public IP into a single count.
    # Global counts use the same rows, including nodes without a known IP.
    counts = {}
    rows = host.recent_hook_starts(WINDOWS[window])
    for ip, domain, n, first, retry, authority in rows:
        for network in {ip, None}:
            total, oldest, deadlines = counts.get((domain, network), (0, first, {}))
            # Quotas cover the whole site, but Retry-After comes from one
            # server. A sibling host need not share its maintenance window.
            if retry and network:
                deadlines[authority] = max(deadlines.get(authority, 0), retry)
            counts[domain, network] = [total + n, min(first, oldest), deadlines]
    return counts


# All candidates in a batch share one timestamp. Reuse the same two
# windows so a background read cannot replace reservations mid-batch.
@lru_cache(maxsize=2)
def _refresh(host, window, now):
    # Never block admission. Swap in completed reads between batches and
    # sample the larger 24h window at most once a minute, only when enabled.
    future, reserved = _pending.get(window, (None, None))
    if future and future.done() and now != _checked[window]:
        # A failed sample must leave the next admission free to schedule a new one.
        _pending.pop(window)
        counts = future.result()
        # The query may predate starts admitted while it ran. Keep those
        # reservations until a newer sample, without counting a start twice
        # if the query already saw it. Retry-After still comes from the query.
        for key, bucket in reserved.items():
            current = counts.setdefault(key, [0, bucket[1], {}])
            current[0] = max(current[0], bucket[0])
            current[1] = min(current[1], bucket[1])
        _counts[window] = counts
    interval = 2 if window == "min" else 60
    if window not in _pending and now - _checked.get(window, 0) >= interval:
        _checked[window] = now
        _pending[window] = _reader.submit(_read, host, window), {}
    return _counts.setdefault(window, {})


def _rules(limits, domain):
    return {**limits.get("*", {}), **limits.get(domain, {})}


def get_snapshot_admission(host, config, ip_public):
    if not config.get("BANDWIDTH_ENABLED", True):
        return None
    limits = config["BANDWIDTH_PER_DOMAIN"]
    active = {k for rule in limits.values() for k, v in rule.items() if v}
    enabled = {k.split(":")[0] for k in active & SCOPES.keys()}
    if not enabled:
        return None
    if ip_public:
        for window in enabled:
            _refresh(host, window, time.time())

    def admit(domain, now, *, authority=None):
        reservations = []
        due = 0
        rules = _rules(limits, domain)
        for scope in rules.keys() & SCOPES.keys():
            window, group = scope.split(":")
            if window not in enabled:
                continue
            network = None if group == "global" else ip_public or ""
            counts = _refresh(host, window, now)
            bucket = counts.setdefault((domain, network), [0, now, {}])
            count, first, deadlines = bucket
            if deadlines:
                retry = deadlines.get(authority, 0)
                due = max(due, retry if authority else max(deadlines.values()))
            if limit := rules[scope]:
                reservations.append((window, (domain, network), bucket))
                if count >= limit:
                    due = max(due, first + WINDOWS[window])
        if due > now:
            return due
        # A rejected candidate must not consume a slot in another scope.
        for window, key, bucket in reservations:
            bucket[0] += 1
            if pending := _pending.get(window):
                pending[1][key] = bucket
        return None

    return admit


_STATE = Struct("dQQQQ")
TRANSFER_SCOPES = {
    "download:machine": "Download (KiB/s)",
    "upload:machine": "Upload (KiB/s)",
}


def get_transfer_limits(config, domain):
    if domain and config.get("BANDWIDTH_ENABLED", True):
        return TransferLimits(config, domain)


class TransferLimits:
    def __init__(self, config, domain):
        from hashlib import sha256
        from pathlib import Path

        self.domain = domain
        self.rules = _rules(config["BANDWIDTH_PER_DOMAIN"], domain)
        # The machine's scratch directory is shared by web, CLI and storage
        # workers. A collection may override it with the same path as a peer.
        key = sha256(f"{config['DATA_DIR']}:{domain}".encode()).hexdigest()
        self.directory = Path(config["TMP_DIR"]) / "bandwidth" / key

    def limit(self, direction):
        return self.rules.get(f"{direction}:machine", 0)

    def chunk_size(self, direction):
        # Bound outstanding reservations even with dozens of concurrent PUTs.
        limit = self.limit(direction)
        return min(65536, limit * 1024 // 64) if limit else 65536

    def record(self, direction, size=0):
        # Each direction shares one schedule across all SDK workers. A zero
        # size reads its current rate without reserving or waiting for a slot.
        import fcntl
        import os

        path = self.directory / direction
        limit = self.limit(direction)
        try:
            if size and not self.directory.exists():
                self.directory.mkdir(parents=True, exist_ok=True)
            flags = os.O_RDWR | os.O_CREAT if size else os.O_RDONLY
            with open(os.open(path, flags, 0o600), "r+b" if size else "rb") as state:
                fcntl.flock(state, fcntl.LOCK_EX if size else fcntl.LOCK_SH)
                now = time.monotonic()
                second = int(now)
                raw = state.read(_STATE.size)
                if len(raw) != _STATE.size:
                    raw = bytes(_STATE.size)
                due, total, last, current, previous = _STATE.unpack(raw)
                if last != second:
                    previous = current if last == second - 1 else 0
                    current = 0
                    if last > second:  # A reboot resets the monotonic clock.
                        due = 0
                rate = current + size + round(previous * (1 - now + second))
                if not size:
                    return total, rate
                due = max(now, due) + size / (limit * 1024) if limit else now
                state.seek(0)
                raw = _STATE.pack(due, total + size, second, current + size, previous)
                state.write(raw)
        except OSError:
            # Missing scratch space must never break an archive transfer.
            return 0, 0
        if (delay := due - time.monotonic()) > 0:
            time.sleep(delay)
        return total + size, rate

    def sample(self):
        result = {"domain": self.domain}
        for direction in ("download", "upload"):
            total, rate = self.record(direction)
            limit = self.limit(direction)
            result[direction] = dict(bytes=total, rate=rate, limit=limit)
        return result
