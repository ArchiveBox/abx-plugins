def test_unrelated_url(capture):
    result, output = capture("https://news.ycombinator.com/")
    assert result["status"] == "noresults"
    assert not (output / "books.ldjson").exists()


def test_disabled(capture):
    result, output = capture(
        "https://www.gutenberg.org/ebooks/11.epub3.images",
        EBOOKS_ENABLED="False",
    )
    assert result["status"] == "skipped"
    assert not list(output.glob("*.epub"))
