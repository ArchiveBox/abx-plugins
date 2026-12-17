"""Keep each exported file once even if several captures reference its digest."""

from abx_plugins.plugins.base.hash_inventory import unique_files


def select_files(files):
    return sorted(
        unique_files(files),
        key=lambda file: (
            file["name"] == "downloads.json",
            not file["name"].lower().endswith(".pdf"),
        ),
    )
