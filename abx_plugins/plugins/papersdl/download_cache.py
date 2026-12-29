from . import direct_paper_identifier


def cache_key(config, url, *, identifier=None):
    # An article may cite multiple papers. The hook supplies each identifier
    # after discovery, while a URL alone can only identify a direct paper.
    return identifier or direct_paper_identifier(url), (
        config["PAPERSDL_ARGS"],
        config["PAPERSDL_ARGS_EXTRA"],
    )
