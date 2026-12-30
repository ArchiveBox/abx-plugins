def has_file_card(filename):
    # The full card opens the extracted text even on alternate formats.
    # Keep those files directly accessible in the file browser.
    return not filename.lower().endswith((".md", ".markdown", ".txt"))
