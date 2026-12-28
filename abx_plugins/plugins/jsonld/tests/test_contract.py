"""Check installed declarations, including plugins outside the Discussions list."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_jsonld_outputs():
    from abx_plugins.plugins.jsonld.cards import documents

    for name, stem in {
        "facebook": "social-media-posting",
        "instagram": "social-media-posting",
        "whatsapp": "social-media-posting",
        "github": "discussion-forum-posting",
        "comments": "social-media-posting",
        "stackexchange": "question",
        "citationgraph": "scholarly-article",
        "jsonld": "graph",
        "huggingface": "software-source-code",
    }.items():
        config = json.loads((ROOT / name / "config.json").read_text())
        assert config["default_output_path"] == f"{stem}.jsonld"
        path = f"{name}/{stem}.jsonld"
        assert documents([path]) == [path]
    paths = [
        "citationgraph/scholarly-article.jsonld",
        "amazon/review.item-list.jsonld",
        "amazon/product.item-list.jsonld",
        "amazon/product.jsonld",
        "seo/web-page.jsonld",
        "seo/article.jsonld",
        "forumdl/discussion-forum-posting.jsonld",
        "ytdlp/video-object.jsonld",
    ]
    assert (
        documents(
            paths + ["citationgraph/works.json", "seo/jsonld.json", "wget/data.jsonld"],
        )
        == paths
    )


def test_independent_capture():
    config = json.loads((ROOT / "jsonld/config.json").read_text())
    assert config["required_plugins"] == ["chrome"]
    assert config["previewers"]["jsonld"] == [".jsonld", "application/ld+json"]
    assert (
        "jsonld"
        not in json.loads((ROOT / "seo/config.json").read_text())["required_plugins"]
    )


# The shebang resolves Chrome dependencies before JS can read JSONLD_ENABLED.
# Keep package installation outside the hook timeout.
def test_jsonld_disabled(tmp_path, ensure_chrome_test_prereqs):
    import os
    import subprocess

    from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output

    plugin = ROOT / "jsonld"
    url = json.loads((plugin / "screenshot.json").read_bytes())["url"]
    hook = get_hook_script(plugin, "on_Snapshot__*_jsonld.js")
    assert hook
    result = subprocess.run(
        [str(hook), "--url=" + url],
        env={**os.environ, "SNAP_DIR": str(tmp_path), "JSONLD_ENABLED": "false"},
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "skipped"
    assert record["output_str"] == "JSONLD_ENABLED=False"
    assert not (tmp_path / "jsonld").exists()
