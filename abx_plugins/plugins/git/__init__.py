from urllib.parse import urlsplit, urlunsplit


def normalize_git_url(url: str, domains: str) -> str | None:
    """Resolve a repository page or a page inside it to the repository root."""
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
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host.removeprefix("www.")

    git_domains = {
        domain.strip().lower() for domain in domains.split(",") if domain.strip()
    }
    path_parts = [part for part in parsed.path.split("/") if part]
    # Explicit clone URLs also work on unlisted servers. A file ending in
    # .git inside a tree/blob view is still a page inside the repository.
    if host not in git_domains or len(path_parts) < 2:
        return url if parsed.path.lower().endswith(".git") else None
    if parsed.username is not None or any(part in {".", ".."} for part in path_parts):
        return None
    # GitLab separates nested project paths from its own routes with /-/.
    # Never guess that the first subgroup is a project.
    if host == "gitlab.com":
        if path_parts[0] in {"groups", "users", "explore", "-"}:
            return None
        if "-" in path_parts:
            path_parts = path_parts[: path_parts.index("-")]
        elif len(path_parts) > 2 and path_parts[2] in {
            "issues",
            "merge_requests",
            "work_items",
        }:
            path_parts = path_parts[:2]
    else:
        path_parts = path_parts[:2]
    if len(path_parts) < 2:
        return None

    owner = path_parts[0]
    repo = path_parts[1]
    # GitHub's site routes can have two path components without naming a repo.
    if host == "github.com" and owner.lower() in {"sponsors", "topics", "orgs"}:
        return None
    if host == "bitbucket.org" and (owner == "workspace" or repo == "workspace"):
        return None
    # Only these public forges accept the bare project page as a clone URL.
    # A self-hosted Git server may require the explicit .git suffix.
    if host in {"github.com", "gitlab.com", "bitbucket.org"}:
        path_parts[-1] = path_parts[-1].removesuffix(".git")
        if path_parts[-1] in {"", ".", ".."}:
            return None
        return urlunsplit(("https", host, "/" + "/".join(path_parts), "", ""))

    return urlunsplit(
        (parsed.scheme, parsed.netloc, "/" + "/".join(path_parts), "", ""),
    )
