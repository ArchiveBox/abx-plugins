from . import paper_doi


def cache_key(config, url, *, dois=None, primary=None):
    # A moving article can cite different works on the next visit. Only
    # direct paper URLs can nominate an older capture before discovery.
    options = (bool(config.get("CITATIONGRAPH_INCLUDE_REFERENCES")),)
    if paper_doi(url):
        return url, options
    if not dois:
        return None, ()
    return url, (*options, dois, primary)
