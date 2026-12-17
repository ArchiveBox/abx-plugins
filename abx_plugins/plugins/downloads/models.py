"""Keep each exported file once even if several captures reference its digest."""


def select_files(files):
    seen = set()
    result = []
    for file in files:
        digest = file.get("sha256")
        if digest and digest in seen:
            continue
        if digest:
            seen.add(digest)
        result.append(file)
    return sorted(
        result,
        key=lambda file: (
            file["name"] == "downloads.json",
            not file["name"].lower().endswith(".pdf"),
        ),
    )
