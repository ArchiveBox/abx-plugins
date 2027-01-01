"""Domain Rate Limits use hook starts as a proxy for requests."""

import time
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


def _read(host, window, personas=None):
    # Fold subdomains and Personas sharing a public IP into a single count.
    # Global counts use the same rows, including nodes without a known IP.
    counts = {}
    setting = "DOMAIN_RATE_LIMITS" if personas is not None else None
    for ip, domain, n, first, retry, *details in host.recent_hook_starts(
        WINDOWS[window],
        persona_setting=setting,
    ):
        if personas is not None:
            persona, overrides, *details = details
            personas[ip, domain, persona] = overrides or {}
        for network in {ip, None}:
            total, oldest, deadlines = counts.get((domain, network), (0, first, {}))
            # Quotas cover the whole site, but Retry-After comes from one
            # server. A sibling host need not share its maintenance window.
            if retry and network:
                authority = details[0] if details else domain
                deadlines[authority] = max(deadlines.get(authority, 0), retry)
            counts[domain, network] = [total + n, min(first, oldest), deadlines]
    return counts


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
    if window not in _pending and now - _checked.get(window, 0) >= (
        2 if window == "min" else 60
    ):
        _checked[window] = now
        _pending[window] = _reader.submit(_read, host, window), {}
    return _counts.setdefault(window, {})


def _rules(limits, domain, overrides=None):
    overrides = overrides or {}
    return {
        **limits.get("*", {}),
        **overrides.get("*", {}),
        **limits.get(domain, {}),
        **overrides.get(domain, {}),
    }


def _usage(rules, ip, domain, windows, now, authority=None):
    for scope, limit in rules.items():
        if scope not in SCOPES:
            continue
        window, group = scope.split(":")
        key = domain, None if group == "global" else ip
        bucket = windows[window].setdefault(key, [0, now, {}])
        count, first, deadlines = bucket
        retry = (
            deadlines.get(authority, 0)
            if authority
            else max(deadlines.values(), default=0)
        )
        due = first + WINDOWS[window] if limit and count >= limit else 0
        yield scope, limit, bucket, max(retry, due), key


def get_snapshot_admission(host, config, ip_public):
    if not config.get("BANDWIDTH_ENABLED", True):
        return None
    limits = config["DOMAIN_RATE_LIMITS"]
    enabled = {
        k.split(":")[0]
        for rule in limits.values()
        for k, v in rule.items()
        if k in SCOPES and v
    }
    if not enabled:
        return None
    if ip_public:
        for window in enabled:
            _refresh(host, window, time.time())

    batch = None
    windows = {}

    def admit(domain, now, *, authority=None):
        nonlocal batch
        # Every candidate in a batch shares a timestamp. A background read
        # finishing mid-batch must not erase reservations for earlier URLs.
        if batch != now:
            batch = now
            for window in WINDOWS:
                windows[window] = (
                    _refresh(host, window, now) if window in enabled else {}
                )
        usage = list(
            _usage(
                _rules(limits, domain),
                ip_public or "",
                domain,
                windows,
                now,
                authority,
            ),
        )
        due = max((row[3] for row in usage), default=0)
        if due > now:
            return due
        # Reserve one start until the next sample replaces the estimate. A
        # rejected URL must not consume a slot in any other window.
        for scope, limit, bucket, _, key in usage:
            if limit:
                bucket[0] += 1
                if pending := _pending.get(scope.split(":")[0]):
                    pending[1][key] = bucket
        return None

    return admit


def site_limits(host, config):
    now, personas, rows = time.time(), {}, []
    windows = {"min": _read(host, "min", personas)}
    for (ip, domain, persona), overrides in personas.items():
        rules = _rules(config["DOMAIN_RATE_LIMITS"], domain, overrides)
        if any(key.startswith("day:") and value for key, value in rules.items()):
            windows["day"] = _refresh(host, "day", now)
        windows.setdefault("day", {})
        usage = [
            {"scope": scope, "limit": limit, "count": bucket[0], "retry": due}
            for scope, limit, bucket, due, _ in _usage(
                rules,
                ip or "",
                domain,
                windows,
                now,
            )
            if limit or due > now
        ]
        if usage:
            rows.append(dict(ip=ip, domain=domain, persona=persona, usage=usage))
    return rows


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
        self.rules = _rules(config["DOMAIN_RATE_LIMITS"], domain)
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

    def record(self, direction, size):
        # Scratch space is best effort. A missing or full cache must never
        # abort an archive upload or prevent replay of an existing object.
        import fcntl
        import os

        path = self.directory / direction
        limit = self.limit(direction)
        try:
            if not self.directory.exists():
                self.directory.mkdir(parents=True, exist_ok=True)
            # Share the schedule across SDK threads and processes, but release
            # the lock before sleeping so another reader can reserve its turn.
            with open(
                os.open(path, os.O_RDWR | os.O_CREAT, 0o600),
                "r+b",
                buffering=0,
            ) as state:
                fcntl.flock(state, fcntl.LOCK_EX)
                now = time.monotonic()
                due, total, second, current, previous = _sample(state, now)
                due = max(now, due) + size / (limit * 1024) if limit else now
                state.seek(0)
                state.write(
                    _STATE.pack(due, total + size, second, current + size, previous),
                )
        except OSError:
            return
        if (delay := due - time.monotonic()) > 0:
            time.sleep(delay)

    def sample(self):
        import fcntl

        result = {"domain": self.domain}
        for direction in ("download", "upload"):
            try:
                with (self.directory / direction).open("rb") as state:
                    fcntl.flock(state, fcntl.LOCK_SH)
                    now = time.monotonic()
                    _, total, second, current, previous = _sample(state, now)
                    rate = current + round(previous * (1 - (now - second)))
            except OSError:
                total = rate = 0
            result[direction] = dict(
                bytes=total,
                rate=rate,
                limit=self.limit(direction),
            )
        return result


def _sample(state, now):
    # Keep only two seconds for an immediate rolling rate on first paint,
    # plus a cumulative byte count for deltas between dashboard polls.
    second = int(now)
    raw = state.read(_STATE.size)
    if len(raw) != _STATE.size:
        return 0, 0, second, 0, 0
    due, total, last, current, previous = _STATE.unpack(raw)
    if last == second:
        return due, total, last, current, previous
    return (
        due if last < second else 0,
        total,
        second,
        0,
        current if last == second - 1 else 0,
    )
