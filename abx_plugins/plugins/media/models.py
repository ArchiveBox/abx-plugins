"""Open a complete stream first, retaining partial downloads and metadata."""


def select_files(files):
    return sorted(
        files,
        key=lambda file: (
            file["name"].endswith(".info.json"),
            file["name"].endswith(".part"),
        ),
    )
