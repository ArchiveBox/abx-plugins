# ci-runner: hosted-linux
# Docker Compose is available on the hosted Linux image.
import json
import subprocess
from pathlib import Path


def test_proxy_cache_directories():
    compose = Path(__file__).resolve().parents[1] / "hub/docker-compose.yml"
    result = subprocess.run(
        ["docker", "compose", "-f", str(compose), "config", "--format", "json"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    services = json.loads(result.stdout)["services"]
    directories = set()
    for name in ("proxy", "proxy-wireguard"):
        [volume] = [v for v in services[name]["volumes"] if v["target"] == "/data"]
        directories.add(volume["source"])
    assert len(directories) == 2
