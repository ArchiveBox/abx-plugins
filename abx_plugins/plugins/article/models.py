"""Prefer the longest extracted prose, then the formatted copy from the same directory."""


def select_files(files):
    # HTML can be mostly markup. Use the sibling plain text length when
    # available so a larger wrapper cannot displace a more complete article.
    lengths = {}
    for item in files:
        if item["name"].lower().endswith(".txt"):
            folder = item["path"].rpartition("/")[0]
            lengths[folder] = max(lengths.get(folder, 0), item["size"])

    def score(item):
        folder = item["path"].rpartition("/")[0]
        html = item["name"].lower().endswith(".html")
        # A whole-page text dump includes menus and footers and can easily
        # outweigh every article. Keep it selectable as a fallback.
        return (
            item["name"].lower() != "htmltotext.txt",
            lengths.get(folder, item["size"]),
            html,
            item["size"],
        )

    return sorted(files, key=score, reverse=True)
