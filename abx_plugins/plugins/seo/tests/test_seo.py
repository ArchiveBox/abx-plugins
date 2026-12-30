"""
Tests for the SEO plugin.

Tests deterministic SEO extraction via local pytest-httpserver fixtures.
"""

import json
import subprocess
import tempfile
import shutil
import socket
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from pytest_httpserver import HTTPServer

from abx_plugins.plugins.base.testing import (
    get_hook_script,
    get_plugin_dir,
    parse_jsonl_output,
)
from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
    CHROME_NAVIGATE_HOOK,
    chrome_session,
)

pytestmark = pytest.mark.usefixtures("ensure_chrome_test_prereqs")


# Get the path to the SEO hook
PLUGIN_DIR = get_plugin_dir(__file__)
SEO_HOOK = get_hook_script(PLUGIN_DIR, "on_Snapshot__*_seo.*")
CHROME_STARTUP_TIMEOUT_SECONDS = 45


@pytest.fixture(scope="module")
def make_httpserver():
    """Serve Chromium and the hook concurrently, including idle browser sockets."""
    with HTTPServer(threaded=True) as server:
        yield server


@pytest.fixture
def seo_test_url(httpserver):
    """Serve a deterministic page with known SEO tags."""
    image = Path(__file__).resolve().parents[4] / "docs/assets/social-card.png"
    httpserver.expect_request("/featured.png").respond_with_data(
        image.read_bytes(),
        content_type="image/png",
    )
    httpserver.expect_request("/seo").respond_with_data(
        """
        <!doctype html>
        <html lang="en">
          <head>
            <meta charset="utf-8" />
            <title>Deterministic SEO Title</title>
            <meta name="description" content="SEO fixture description" />
            <meta name="author" content="Peter Saxton" />
            <meta name="keywords" content="archivebox,seo,fixture" />
            <meta property="og:image" content="/featured.png" />
            <meta property="og:image" content="/second.png" />
            <script type="application/ld+json">{</script>
            <script type="application/ld+json">{"@type":"Article","mainEntityOfPage":{"url":"/canonical-target"},"headline":"Testing"}</script>
            <script type="application/ld+json">[{"@type":"WebPage","author":{"name":"Nick Sweeting"},"datePublished":"2021-12-01"}]</script>
            <script type="application/ld+json">{"@type":"Article","headline":"Testing"}</script>
            <link rel="alternate" type="application/json+oembed" href="/embed.json">
            <link rel="alternate" type="text/xml+oembed" href="/embed.xml">
            <meta property="og:title" content="Deterministic OG Title" />
            <meta property="og:description" content="Deterministic OG Description" />
            <meta name="twitter:title" content="Deterministic Twitter Title" />
            <link rel="canonical" href="/canonical-target" />
          </head>
          <body>
            <h1>SEO Fixture</h1>
          </body>
        </html>
        """.strip(),
        content_type="text/html; charset=utf-8",
    )
    return httpserver.url_for("/seo")


class TestSEOPlugin:
    """Test the SEO plugin."""

    def test_seo_hook_exists(self):
        """SEO hook script should exist."""
        assert SEO_HOOK is not None, "SEO hook not found in plugin directory"
        assert SEO_HOOK.exists(), f"Hook not found: {SEO_HOOK}"


class TestSEOWithChrome:
    """Integration tests for SEO plugin with Chrome."""

    def setup_method(self, _method=None):
        """Set up test environment."""
        self.temp_dir = Path(tempfile.mkdtemp())

    def teardown_method(self, _method=None):
        """Clean up."""
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    @pytest.mark.parametrize("idle_connection", [False, True])
    def test_seo_extracts_meta_tags(self, seo_test_url, idle_connection):
        """SEO hook should extract known meta tags from deterministic fixture."""
        test_url = seo_test_url
        snapshot_id = "test-seo-snapshot"

        with chrome_session(
            self.temp_dir,
            crawl_id="test-seo-crawl",
            snapshot_id=snapshot_id,
            test_url=test_url,
            navigate=False,
            timeout=CHROME_STARTUP_TIMEOUT_SECONDS,
        ) as (chrome_process, chrome_pid, snapshot_chrome_dir, env):
            seo_dir = snapshot_chrome_dir.parent / "seo"
            seo_dir.mkdir(exist_ok=True)

            nav_result = subprocess.run(
                [
                    str(CHROME_NAVIGATE_HOOK),
                    f"--url={test_url}",
                    f"--snapshot-id={snapshot_id}",
                ],
                cwd=str(snapshot_chrome_dir),
                capture_output=True,
                text=True,
                timeout=120,
                env=env,
            )
            assert nav_result.returncode == 0, f"Navigation failed: {nav_result.stderr}"

            # Run SEO hook with the active Chrome session
            # Browsers can pre-open an idle socket while the hook fetches the image.
            address = urlsplit(test_url)
            assert address.hostname is not None and address.port is not None
            connection = (
                socket.create_connection((address.hostname, address.port))
                if idle_connection
                else nullcontext()
            )
            with connection:
                result = subprocess.run(
                    [
                        str(SEO_HOOK),
                        f"--url={test_url}",
                        f"--snapshot-id={snapshot_id}",
                    ],
                    cwd=str(seo_dir),
                    capture_output=True,
                    text=True,
                    timeout=60,
                    env=env,
                )

            # Check for output file
            seo_output = seo_dir / "seo.json"

            # Verify hook ran successfully
            assert result.returncode == 0, f"Hook failed: {result.stderr}"
            assert "Traceback" not in result.stderr
            assert "Error:" not in result.stderr
            result_json = parse_jsonl_output(result.stdout)
            assert result_json is not None, (
                f"Expected ArchiveResult JSONL. stdout: {result.stdout}"
            )
            assert result_json["output_str"] == "seo/seo.json", result_json

            assert seo_output.exists(), "No seo.json produced"
            featured_image = seo_dir / "featured-image.png"
            assert featured_image.is_file(), (
                f"Featured image was not archived. stdout: {result.stdout}; stderr: {result.stderr}"
            )
            assert (
                featured_image.read_bytes()
                == (
                    Path(__file__).resolve().parents[4] / "docs/assets/social-card.png"
                ).read_bytes()
            )
            seo_data = json.loads(seo_output.read_text())
            assert seo_data["og:image"] == ["/featured.png", "/second.png"]
            assert not (seo_dir / "social.json").exists()
            assert not (seo_dir / "jsonld.json").exists()
            hook = get_hook_script(
                PLUGIN_DIR.parent / "jsonld",
                "on_Snapshot__*_jsonld.js",
            )
            assert hook
            directory = seo_dir.parent / "jsonld"
            directory.mkdir(exist_ok=True)
            capture = subprocess.run(
                [str(hook), f"--url={test_url}", f"--snapshot-id={snapshot_id}"],
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=60,
                env={**env, "SEO_ENABLED": "false"},
            )
            assert capture.returncode == 0, capture.stderr
            graph_result = parse_jsonl_output(capture.stdout)
            assert graph_result and graph_result["status"] == "succeeded"
            assert graph_result["output_str"] == "jsonld/graph.jsonld"
            graphs = json.loads((directory / "graph.jsonld").read_text())
            assert graphs == [
                {
                    "@type": "Article",
                    "mainEntityOfPage": {"url": "/canonical-target"},
                    "headline": "Testing",
                },
                {
                    "@type": "WebPage",
                    "author": {"name": "Nick Sweeting"},
                    "datePublished": "2021-12-01",
                },
                {"@type": "Article", "headline": "Testing"},
            ]
            embeds = json.loads((seo_dir / "embeds.json").read_text())
            assert [(item["type"], item["url"]) for item in embeds] == [
                (
                    "application/json+oembed",
                    test_url.removesuffix("/seo") + "/embed.json",
                ),
                ("text/xml+oembed", test_url.removesuffix("/seo") + "/embed.xml"),
            ]
            assert seo_data["author"] == "Peter Saxton"
            assert seo_data["title"] == "Deterministic SEO Title"
            assert seo_data["description"] == "SEO fixture description"
            assert seo_data["keywords"] == "archivebox,seo,fixture"
            assert seo_data["og:title"] == "Deterministic OG Title"
            assert seo_data["@graph"][0]["author"] == "Nick Sweeting"
            assert seo_data["@graph"][0]["datePublished"] == "2021-12-01"
            assert seo_data["og:description"] == "Deterministic OG Description"
            document = json.loads((seo_dir / "WebPage.jsonld").read_text())
            assert document["author"]["name"] == "Nick Sweeting"
            assert document["@type"] == "WebPage"
            assert document["name"] == "Deterministic OG Title"
            assert document["description"] == "Deterministic OG Description"
            assert document["image"]["contentUrl"].startswith("featured-image.")
            assert seo_data["twitter:title"] == "Deterministic Twitter Title"
            assert seo_data["canonical"] == "/canonical-target"
            assert seo_data["language"] == "en"
            assert seo_data["url"] == test_url


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
