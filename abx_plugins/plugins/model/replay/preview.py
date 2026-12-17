"""Present saved CAD files from any extractor using the local Three.js player."""

from html import escape
from pathlib import Path
from string import Template


def render_file_preview(filename, output_path, *, replay_base, size=0):
    template = Path(__file__).parents[1] / "templates" / "model" / "model_viewer.html"
    values = {
        "title": filename,
        "model_format": Path(filename).suffix.lower()[1:],
        "output_path": output_path,
        "viewer_script_url": f"{replay_base.rstrip('/')}/model-viewer/viewer.js",
    }
    return Template(template.read_text(encoding="utf-8")).substitute(
        {name: escape(value, quote=True) for name, value in values.items()},
    )
