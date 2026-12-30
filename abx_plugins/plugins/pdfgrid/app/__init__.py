MEDIA_FOLDER = {"name": "📄 PDFs", "position": 4, "rules": {"viewer": "pdfgrid"}}


def paper_results(results, role_names):
    # The PDF printer generates a copy of almost every HTML page.
    return results.filter(status="succeeded").exclude(plugin="pdf")


FILETYPES = {
    "paper": {
        "filter": paper_results,
        "kind": "pdf",
        "exclude_mimetype": "text/%",
        "mimetype": "application/pdf",
    },
}
