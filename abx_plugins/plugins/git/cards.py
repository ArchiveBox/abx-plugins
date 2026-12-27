def static_preview_files(*, files, **kwargs):
    """The repository tree can contain thousands of unrelated source files."""
    yield "git/README.md"
    if "git/repository.zip" in files:
        return
    # The legacy directory viewer derives its description from one saved page.
    for plugin in ("dom", "wget", "singlefile"):
        for name in files:
            if name.startswith(plugin + "/") and name.lower().endswith(
                (".html", ".htm"),
            ):
                yield name
                return
