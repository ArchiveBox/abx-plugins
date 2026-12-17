"""Open a ZIP through the same browser as an ordinary snapshot folder."""


def render_file_preview(filename, output_path, *, replay_base, size=0):
    from django.template.loader import render_to_string

    return render_to_string(
        "static/directory_index.html",
        {"title": filename, "output_path": output_path, "archive_size": size},
    )
