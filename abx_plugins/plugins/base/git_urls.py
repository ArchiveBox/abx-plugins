from urllib.parse import urlsplit, urlunsplit


def normalize_git_url(url: str, domains: str) -> str | None:
    """Normalize common repository page URLs to a repo clone URL."""
    lower_url = url.lower()
    if (
        lower_url.startswith("git://")
        or lower_url.startswith("ssh://git@")
        or lower_url.startswith("git@")
    ):
        return url
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.path.lower().endswith(".git"):
        return url

    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host.removeprefix("www.")

    git_domains = {
        domain.strip().lower() for domain in domains.split(",") if domain.strip()
    }
    if host not in git_domains and parsed.netloc.lower() not in git_domains:
        return None

    path_parts = [part for part in parsed.path.split("/") if part]
    if len(path_parts) < 2:
        return None

    if host == "gitlab.com":
        # GitLab allows nested namespaces. Its web UI marks the start of a
        # file, commit or issue route with a separate dash component.
        if "-" in path_parts:
            path_parts = path_parts[: path_parts.index("-")]
        if len(path_parts) < 2:
            return None
        return urlunsplit(
            (parsed.scheme, parsed.netloc, "/" + "/".join(path_parts), "", ""),
        )

    owner = path_parts[0]
    repo = path_parts[1]
    # GitHub's site routes can have two path components without naming a repo.
    if host == "github.com" and owner.lower() in {
        "sponsors",
        "topics",
        "orgs",
        "marketplace",
        "features",
        "settings",
        "collections",
        "explore",
    }:
        return None
    if not owner or not repo:
        return None

    return urlunsplit((parsed.scheme, parsed.netloc, f"/{owner}/{repo}", "", ""))
