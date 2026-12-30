from urllib.parse import urlsplit


AUDIO_EXTENSIONS = (".mp3", ".m4a", ".ogg", ".wav", ".flac", ".aac", ".opus")


def download_args(args, url):
    # For a direct audio URL the generic extractor uses the filename as
    # the title. Writing it back destroys the artist's original ID3 title.
    # Apply this to the cache key too so we never reuse a retagged copy.
    if urlsplit(url).path.lower().endswith(AUDIO_EXTENSIONS):
        return [arg for arg in args if arg != "--add-metadata"]
    return args


def cache_key(config, url):
    # Match the arguments used by this downloader when it records the file.
    return url, (
        [*download_args(config["YTDLP_ARGS"], url), *config["YTDLP_ARGS_EXTRA"]],
        config["YTDLP_MAX_SIZE"],
    )
