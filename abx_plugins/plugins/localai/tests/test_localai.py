# ci-runner: hosted-linux
# Docker Compose is available on the hosted Linux image.
"""Check the LocalAI Hub service shipped with this plugin."""

import json
import subprocess

from abx_plugins.plugins.base.testing import get_plugin_dir


def test_localai_service():
    plugin = get_plugin_dir(__file__)
    config = json.loads((plugin / "config.json").read_text())
    assert config["hidden"] is True
    assert config["x-auto-run"] is False

    compose = json.loads(
        subprocess.check_output(
            ["docker", "compose", "config", "--format", "json"],
            cwd=plugin / "hub",
        ),
    )
    service = compose["services"][config["name"]]
    assert service["labels"]["org.opencontainers.image.title"] == config["title"]
    (port,) = service["ports"]
    assert port["name"] == config["name"]
    assert port["app_protocol"] == "http"
    assert port["target"] == 8080
    assert port["published"] == "5784"
    assert service["environment"]["LOCALAI_MODELS_PATH"] == "/data/models"
    (volume,) = service["volumes"]
    assert volume["target"] == "/data"
    assert volume["source"].endswith("/localai")
