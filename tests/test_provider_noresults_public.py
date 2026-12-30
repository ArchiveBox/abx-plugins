# ci-environment: provider-public
"""Every provider hook must quickly ignore a real unrelated Chrome page."""

import json
import subprocess
import time
from urllib.parse import urlsplit

import pytest

from abx_plugins.plugins.base.testing import parse_jsonl_output
from abx_plugins.plugins.base.utils import matches_url, read_source_navigation
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    CHROME_NAVIGATE_HOOK,
    chrome_session,
)
from tests.test_provider_noresults import (
    NAVIGATION_GATED_PROVIDERS,
    PLUGINS,
    PROVIDERS,
    run_provider_without_browser,
)


# Provider hooks own these messages. The URL rules only decide whether to run.
NORESULTS = {
    "onedrive": "Not a shared OneDrive item",
    "microsoft365": "Not a Microsoft 365 document URL",
    "notion": "Not a Notion document page",
    "figma": "Not a Figma document",
    "tldraw": "Not a tldraw board",
    "excalidraw": "Not an Excalidraw shared scene",
    "drawio": "Not a shared draw.io diagram",
    "miro": "Not a Miro board",
    "canva": "Not a Canva design",
    "box": "Not a Box share",
    "wetransfer": "Not a WeTransfer download",
    "mega": "Not a MEGA public file or folder share",
    "protondrive": "Not a Proton Drive public share",
    "protondocs": "Not a Proton document",
    "iclouddrive": "Not an iCloud Drive public share",
    "iwork": "Not a public iWork document",
}

UNRELATED_URLS = (
    "https://example.com",
    # Provider names/document URLs in another site's query are not shares.
    "https://example.com/?url=https%3A%2F%2Fwww.figma.com%2Fdesign%2F0YpAEiii3cM0l3xidTbWPk&canva=design&miro=board",
    "https://www.figma.com/",
    "https://www.canva.com/",
    "https://miro.com/",
    "https://unrelated.invalid/",
    # A self-hosted share-looking path alone does not establish Nextcloud.
    "https://unrelated.invalid/s/shared-file",
)


@pytest.fixture(scope="module", params=UNRELATED_URLS)
def unrelated_page(request, tmp_path_factory, ensure_chrome_test_prereqs):
    root = tmp_path_factory.mktemp("provider_noresults")
    url = request.param
    failed_navigation = url.startswith("https://unrelated.invalid/")
    with chrome_session(
        root,
        test_url=url,
        navigate=False,
        timeout=60,
        env_overrides={"AUTH_STORAGE_FILE": ""},
    ) as (_, _, chrome, env):
        # Run the remaining hooks after either navigation outcome, as the
        # runner does. URL-scoped hooks can reject an unrelated URL even when
        # its server returns an HTTP error or an access challenge.
        result = subprocess.run(
            [str(CHROME_NAVIGATE_HOOK), f"--url={url}"],
            cwd=chrome,
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        navigation = json.loads((chrome / "navigation.json").read_text())
        record = parse_jsonl_output(result.stdout)
        assert record is not None, result.stdout + result.stderr
        assert navigation["url"] == url, navigation
        if failed_navigation:
            assert navigation["error"], navigation
        if navigation.get("error"):
            assert result.returncode == 1, result.stdout + result.stderr
            assert record["status"] == "failed", record
            assert record["output_str"] == navigation["error"], record
        else:
            assert result.returncode == 0, result.stdout + result.stderr
            assert record["status"] == "succeeded", record
            assert 200 <= navigation["status"] < 400, navigation
        yield url, chrome.parent, env


@pytest.mark.parametrize("provider", PROVIDERS)
def test_provider_noresults(provider, unrelated_page):
    url, snapshot, env = unrelated_page
    hooks = list((PLUGINS / provider).glob("on_Snapshot__*"))
    assert len(hooks) == 1, f"{provider}: expected one snapshot hook, found {hooks}"
    output = snapshot / provider
    assert not output.exists(), f"{provider}: unexpected pre-existing output"
    started = time.monotonic()
    try:
        result = subprocess.run(
            [str(hooks[0]), f"--url={url}"],
            cwd=snapshot,
            env={**env, f"{provider.upper()}_ENABLED": "true"},
            capture_output=True,
            text=True,
            timeout=10,
        )
    finally:
        print(f"{provider}: {time.monotonic() - started:.3f}s")
    record = parse_jsonl_output(result.stdout)
    assert record is not None, result.stdout
    navigation = json.loads((snapshot / "chrome/navigation.json").read_text())
    if provider == "calendar" and navigation.get("error"):
        # Calendar discovery applies to every page, unlike URL-scoped
        # providers. A failed navigation cannot establish absence of a feed.
        assert result.returncode == 1, result.stdout
        assert record["status"] == "failed", result.stdout
        assert record["output_str"] == navigation["error"]
    else:
        assert result.returncode == 0, result.stderr
        assert record["status"] == "noresults", result.stdout
    if provider not in {"calendar", "nextcloud"}:
        # Only the provider homepages in this set match the host rules.
        # Direct execution must still reject those pages as non-documents.
        config = json.loads((PLUGINS / provider / "config.json").read_text())
        homepage = {
            "https://www.figma.com/": "figma",
            "https://www.canva.com/": "canva",
            "https://miro.com/": "miro",
        }.get(url)
        assert matches_url(urlsplit(url), config["urls"]) is (provider == homepage)
        assert read_source_navigation(url, snapshot) == navigation
        assert record["output_str"] == NORESULTS[provider]
    assert result.stderr.strip() == record["output_str"]
    assert "\n" not in record["output_str"] and len(record["output_str"]) <= 70
    assert not output.exists(), f"{provider}: irrelevant page created output"


@pytest.mark.parametrize("provider", NAVIGATION_GATED_PROVIDERS)
def test_provider_rules_out_navigated_url_without_connecting(
    provider,
    unrelated_page,
    tmp_path,
):
    """A recorded unrelated navigation is enough to return noresults.

    The snapshot gets the real navigation.json from chrome_navigate but no
    cdp_url.txt or target_id.txt, so any CDP connection attempt fails.
    """
    url, source_snapshot, env = unrelated_page
    navigation_json = (source_snapshot / "chrome/navigation.json").read_text()
    snapshot = tmp_path / "snapshot"
    (snapshot / "chrome").mkdir(parents=True)
    (snapshot / "chrome/navigation.json").write_text(navigation_json)

    result = run_provider_without_browser(provider, url, snapshot, env)
    record = parse_jsonl_output(result.stdout)
    assert record is not None, result.stdout + result.stderr
    if provider == "nextcloud" and url.endswith("/s/shared-file"):
        # A share-looking path still needs the live page to identify its server.
        assert result.returncode == 1, result.stdout
        assert record["status"] == "failed", result.stdout
        assert "No Chrome session found" in record["output_str"], result.stdout
    else:
        assert result.returncode == 0, result.stderr
        assert record["status"] == "noresults", result.stdout
        assert result.stderr.strip() == record["output_str"]
    assert not (snapshot / provider).exists()
