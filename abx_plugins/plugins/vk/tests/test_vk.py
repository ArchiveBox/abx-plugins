import json
import os
from pathlib import Path
import shutil

import pytest

from abx_plugins.plugins.base.social_testing import check_social_hook
from abx_plugins.plugins.base.testing import (
    get_hook_script,
    parse_jsonl_output,
    run_hook,
)

PLUGIN = Path(__file__).resolve().parents[1]


def test_vk_hook(tmp_path):
    check_social_hook(PLUGIN, tmp_path)


@pytest.mark.parametrize("layout", ["wall", "post"])
def test_vk_reply_likes(tmp_path, layout):
    # VK serves two different layouts on the same permalink and can also
    # return a rate limit challenge. Keep both captured DOM excerpts with
    # unrelated markup, scripts, styles and media URLs removed.
    url = json.loads((PLUGIN / "screenshot.json").read_text())["url"]
    (tmp_path / "dom").mkdir()
    shutil.copyfile(
        PLUGIN / f"tests/fixtures/vk-{layout}.html",
        tmp_path / "dom/output.html",
    )
    hook = get_hook_script(PLUGIN, "on_Snapshot__*_vk.py")
    assert hook
    code, stdout, stderr = run_hook(
        hook,
        url,
        None,
        cwd=tmp_path,
        env={**os.environ, "SNAP_DIR": str(tmp_path)},
        timeout=10,
    )
    assert code == 0, stderr
    record = parse_jsonl_output(stdout)
    assert record and record["status"] == "succeeded", stdout
    assert record["output_str"] == "vk/social-media-posting.jsonld"
    post = json.loads((tmp_path / "vk/social-media-posting.jsonld").read_bytes())
    assert post["@type"] == "SocialMediaPosting"
    assert post["@context"] == "https://schema.org"
    assert post["author"]["name"] == "НЬЮМ ТАСС"
    assert "108 минут полёта" in post["articleBody"]
    first, second = post["comment"]
    assert first["text"] == "Прикольно"
    assert "interactionStatistic" not in first
    assert second["text"] == "Очень интересно ."
    assert second["parentItem"]["@id"] == post["@id"]
    assert second["interactionStatistic"] == [
        {
            "@type": "InteractionCounter",
            "interactionType": "https://schema.org/LikeAction",
            "userInteractionCount": 1,
        },
    ]
