"""Match files from any producer without opening archives on the list page."""


def book_results(results, role_names):
    return results.filter(status="succeeded")


def is_book(path):
    from django.db.models import Q, Value
    from django.db.models.lookups import IRegex

    # OPDS can identify a PDF as a book. Including every PDF printout
    # from a webpage would put almost every snapshot on the Books shelf.
    return IRegex(path, Value(r"\.(epub|mobi|azw3?|fb2|fb2\.zip|fbz|cbz)$")) | (
        Q(plugin="ebooks") & IRegex(path, Value(r"\.pdf$"))
    )


FILETYPES = {
    "ebook": {
        "filter": book_results,
        "kind": "ebook",
        "mimetype": "%",
        "exclude_mimetype": "text/html%",
        "match": is_book,
    },
}
