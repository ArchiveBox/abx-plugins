def static_preview_files(*, paths, **kwargs):
    """Include the companion files read by this viewer when opened offline."""
    return [
        *paths,
        "opentimestamps/hashes.json",
        "opentimestamps/submission.json",
        "opentimestamps/hashes.json.ots",
    ]
