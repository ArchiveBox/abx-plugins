from . import normalize_git_url


def cache_key(config, url):
    # Match the arguments used by this downloader when it records the file.
    return normalize_git_url(url, config["GIT_DOMAINS"]), ()
