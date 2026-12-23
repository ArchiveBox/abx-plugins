from pathlib import Path

from abx_plugins.plugins.base.social_testing import check_social_hook


def test_xiaohongshu_hook(tmp_path):
    check_social_hook(Path(__file__).resolve().parents[1], tmp_path)
