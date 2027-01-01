"""Concurrent browser capture limits."""


def get_max_concurrent_snapshots(config):
    # The capturing machine owns tab concurrency. Automatic admission also
    # counts non-browser work, so keep the two-tab default in that mode.
    return int(config["CRAWL_MAX_CONCURRENT_SNAPSHOTS"]) or None


def get_browser_isolation(config):
    return str(config.get("CHROME_ISOLATION") or "crawl").lower()


def refresh_cookies(directory, root, env, timeout, config):
    import subprocess
    from pathlib import Path

    # A remote session can belong to someone else. Only the live, local
    # browser started for this crawl may receive the updated cookie jar.
    session = directory / "chrome"
    if not config.get("CHROME_ENABLED", True) or not config.get(
        "CHROME_IS_LOCAL",
        True,
    ):
        return
    if (
        config.get("CHROME_CDP_URL")
        or env.get("CHROME_CDP_URL")
        or not (session / "cdp_url.txt").is_file()
    ):
        return
    # A worker can replace or opt out of either staged file. Reuse the
    # resolved launch settings, including an explicit empty path.
    files = [
        str(config[key])
        for key in ("COOKIES_FILE", "AUTH_STORAGE_FILE")
        if config.get(key)
    ]
    if not files:
        return
    script = Path(__file__).parent.parent / "refresh_cookies.js"
    subprocess.run(
        [env["NODE_BINARY"], script, session, root, *files],
        env=env,
        check=True,
        timeout=timeout,
    )
