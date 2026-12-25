def static_preview_files(*, paths, **kwargs):
    """Include the companion files read by this viewer when opened offline."""
    return [*paths, "hashes/hashes.json", "opentimestamps/hashes.json.ots"]
