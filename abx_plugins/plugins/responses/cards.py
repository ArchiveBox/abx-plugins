def static_preview_files(*, files, **kwargs):
    """Only the response index and LiteParse documents affect tile ordering."""
    yield "responses/index.jsonl"
    for name in files:
        if name.startswith("liteparse/") and name.lower().endswith(
            (".json", ".txt", ".md"),
        ):
            yield name
