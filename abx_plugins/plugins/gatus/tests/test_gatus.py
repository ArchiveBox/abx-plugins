# ci-runner: hosted-linux
# Docker Compose is available on the hosted Linux image.
import json
import subprocess
from pathlib import Path

from abx_plugins.plugins.gatus.hub.configure import configure


def test_localai_health_uses_service_target(tmp_path):
    compose = Path(__file__).resolve().parents[2] / "localai/hub/docker-compose.yml"
    result = subprocess.run(
        ["docker", "compose", "-f", str(compose), "config", "--format", "json"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    [port] = json.loads(result.stdout)["services"]["localai"]["ports"]
    base = "https://hub.archivebox.io"
    output = tmp_path / "config.yaml"
    configure(
        [
            {
                "name": port["name"],
                "plugin": "localai",
                "title": "LocalAI",
                "target": port["target"],
                "port": port["published"],
                "http": True,
                "url": f"{base}:{port['published']}",
            },
        ],
        base,
        output,
    )
    [probe] = json.loads(output.read_text())["endpoints"]
    assert probe["url"] == "tcp://localai:8080"
    assert probe["conditions"] == ["[CONNECTED] == true"]
