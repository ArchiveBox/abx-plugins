"""Present saved CAD files from any extractor using the local Three.js player."""

from html import escape
from pathlib import Path
from string import Template


def render_file_preview(filename, output_path, *, static_base):
    template = Path(__file__).parent / "templates" / "previewers" / "model.html"
    values = {
        "title": filename,
        "model_format": Path(filename).suffix.lower()[1:],
        "output_path": output_path,
        "viewer_script_url": f"{static_base.rstrip('/')}/model-viewer/viewer.js",
    }
    return Template(template.read_text(encoding="utf-8")).substitute(
        {name: escape(value, quote=True) for name, value in values.items()},
    )
