# ci-environment: provider-public
"""Check the public WeChat article saved from the gallery permalink."""

from abx_plugins.plugins.discussions.tests.test_posts_public import capture_post


def test_saved_post(tmp_path, ensure_chrome_test_prereqs):
    post, recipe, final_url = capture_post("wechat", tmp_path)
    assert post["@type"] == "SocialMediaPosting"
    assert post["articleBody"]
    assert post["author"]["name"] == "智源研究院"
    assert post["url"] == final_url == recipe["url"]
    assert recipe["wait_for_text"] in post["articleBody"] + post.get("headline", "")
