from functools import cache
from pathlib import Path


@cache
def _verifier():
    return Path(__file__).with_name("hub").joinpath("web", "verify.mjs").read_text()


def template_context(slot, context):
    # The card runs offline too. Its shared template engine cannot resolve
    # the plugin-local include used by the full viewer.
    return {"verifier": _verifier()} if slot == "verify" else {}


def static_preview_files(*, paths, **kwargs):
    """Include the companion files read by this viewer when opened offline."""
    return [*paths, "chrome/navigation.json"]
