"""Schema.org documents shared by the saved article readers."""


def article_document(url, metadata):
    # Keep the native extraction alongside a portable article. Point to
    # the saved body so a grid never needs to parse the full text.
    article = {
        "@context": "https://schema.org",
        "@type": "Article",
        "url": url,
        "encoding": {
            "@type": "MediaObject",
            "contentUrl": "content.html",
            "encodingFormat": "text/html",
        },
    }
    for key, field in (
        ("title", "headline"),
        ("excerpt", "description"),
        ("description", "description"),
        ("lang", "inLanguage"),
        ("publishedTime", "datePublished"),
        ("published", "datePublished"),
        ("image", "image"),
        ("byline", "author"),
        ("author", "author"),
    ):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            article[field] = (
                {"@type": "Person", "name": value} if field == "author" else value
            )
    return article
