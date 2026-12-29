def cache_key(config, url):
    # Match the arguments used by this downloader when it records the file.
    return url, ([*config["GALLERYDL_ARGS"], *config["GALLERYDL_ARGS_EXTRA"]],)
