def cache_key(config, url):
    # Match the arguments used by this downloader when it records the file.
    return url, (
        [*config["YTDLP_ARGS"], *config["YTDLP_ARGS_EXTRA"]],
        config["YTDLP_MAX_SIZE"],
    )
