"""Provider hooks retain their browser requirement without navigation metadata."""

import subprocess
import time
from pathlib import Path

import pytest

from abx_plugins.plugins.base.testing import parse_jsonl_output
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import get_test_env


PROVIDERS = (
    "calendar",
    "onedrive",
    "microsoft365",
    "notion",
    "figma",
    "tldraw",
    "excalidraw",
    "drawio",
    "miro",
    "canva",
    "box",
    "nextcloud",
    "wetransfer",
    "mega",
    "protondrive",
    "protondocs",
    "iclouddrive",
    "iwork",
)

PLUGINS = Path(__file__).resolve().parents[1] / "abx_plugins/plugins"


# calendar scans the live page for feed links, so it must always connect.
NAVIGATION_GATED_PROVIDERS = tuple(p for p in PROVIDERS if p != "calendar")


def run_provider_without_browser(provider, url, snapshot, env):
    """Run a provider hook in a snapshot whose chrome dir has no live session."""
    hooks = list((PLUGINS / provider).glob("hooks/on_Snapshot__*"))
    assert len(hooks) == 1, f"{provider}: expected one snapshot hook, found {hooks}"
    assert not (snapshot / "chrome/cdp_url.txt").exists()
    assert not (snapshot / "chrome/target_id.txt").exists()
    started = time.monotonic()
    try:
        return subprocess.run(
            [str(hooks[0]), f"--url={url}"],
            cwd=snapshot,
            env={
                **env,
                "SNAP_DIR": str(snapshot),
                "CRAWL_DIR": str(snapshot.parent / "crawl"),
                f"{provider.upper()}_ENABLED": "true",
            },
            capture_output=True,
            text=True,
            timeout=10,
        )
    finally:
        print(f"{provider}: {time.monotonic() - started:.3f}s without browser")


@pytest.mark.parametrize("provider", NAVIGATION_GATED_PROVIDERS)
def test_provider_without_navigation_record_inspects_live_page(
    provider,
    tmp_path,
    ensure_chrome_test_prereqs,
):
    """Without navigation.json, hooks keep connecting to check the live page."""
    snapshot = tmp_path / "snapshot"
    (snapshot / "chrome").mkdir(parents=True)
    result = run_provider_without_browser(
        provider,
        "https://example.com",
        snapshot,
        get_test_env(),
    )
    record = parse_jsonl_output(result.stdout)
    assert result.returncode == 1, result.stdout
    assert record is not None and record["status"] == "failed", result.stdout
    assert "No Chrome session found" in record["output_str"], result.stdout
    assert not (snapshot / provider).exists()
