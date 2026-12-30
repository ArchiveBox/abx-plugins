import json
import os
import subprocess
from pathlib import Path


def test_tailscale_exit_node(tmp_path):
    compose = Path(__file__).resolve().parents[1] / "hub/docker-compose.yml"
    result = subprocess.run(
        ["docker", "compose", "-f", str(compose), "config", "--format", "json"],
        env={**os.environ, "HUB_DATA_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    node = json.loads(result.stdout)["services"]["tailscale"]
    env = node["environment"]
    assert "--advertise-exit-node" in env["TS_EXTRA_ARGS"].split()
    assert env["TS_USERSPACE"] == "false"
    assert "NET_ADMIN" in node["cap_add"]
    assert any(device["target"] == "/dev/net/tun" for device in node["devices"])
    assert node["sysctls"]["net.ipv4.ip_forward"] == "1"
    assert node["sysctls"]["net.ipv6.conf.all.forwarding"] == "1"
    [state] = [v for v in node["volumes"] if v["target"] == env["TS_STATE_DIR"]]
    assert Path(state["source"]) == tmp_path / "tailscale"
