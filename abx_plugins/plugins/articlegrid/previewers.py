"""Use reader navigation only for HTML saved by article extractors."""

from abx_plugins.plugins.base.previewers import is_text


def matches_file(name, *, path, mimetype, read_prefix):
    return is_text(read_prefix())


def use_reader(manifest, mimetype):
    # Other HTML and Markdown documents still have a sandboxed document
    # view alongside Source, without the extractor's reader navigation.
    return (
        manifest.get("snapshot_output_group") == "article_text"
        and mimetype == "text/html"
    )


DOCUMENT_PREVIEWERS = {"article": use_reader}
