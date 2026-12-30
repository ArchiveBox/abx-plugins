import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_storefront_rules():
    import re
    from abx_plugins.plugins.amazon.app import EXCLUSIONS

    urls = json.loads((ROOT / "amazon/config.json").read_bytes())["urls"]
    for url in urls:
        site = url.replace("*.", "www.").removesuffix("/*")
        product = site + "/dp/0140328726"
        assert re.search(
            EXCLUSIONS["Amazon-recommendations"],
            product + "/ref=pd_sbs_1",
        )
        assert re.search(EXCLUSIONS["Amazon-ads"], site + "/sspa/click?spc=123")
        for path in [
            product,
            site + "/s?k=keyboard",
            site + "/hz/wishlist/ls/1VX5X3VLU5BI0",
        ]:
            assert not any(re.search(pattern, path) for pattern in EXCLUSIONS.values())


def test_amazon_disabled(tmp_path):
    import os
    import subprocess

    from abx_plugins.plugins.base.testing import get_hook_script, parse_jsonl_output

    plugin = ROOT / "amazon"
    url = json.loads((plugin / "screenshot.json").read_bytes())["url"]
    hook = get_hook_script(plugin, "on_Snapshot__*_amazon.js")
    assert hook
    lib_dir = tmp_path / "lib"
    result = subprocess.run(
        [str(hook), "--url=" + url],
        env={
            **os.environ,
            "ABXPKG_LIB_DIR": str(lib_dir),
            "SNAP_DIR": str(tmp_path),
            "AMAZON_ENABLED": "false",
        },
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "skipped"
    assert record["output_str"] == "AMAZON_ENABLED=False"
    assert not (tmp_path / "amazon").exists()
    assert not (lib_dir / "puppeteer").exists()
    assert not (lib_dir / "pnpm").exists()
