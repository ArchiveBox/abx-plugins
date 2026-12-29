"""Generate Gatus checks from the hub's discovered service URLs."""

import json
import os
from pathlib import Path
from urllib.parse import urlsplit


def configure(endpoints: list[dict], base: str, output: Path) -> None:
    checks = []
    for item in endpoints:
        # An unauthenticated UDP probe cannot establish WireGuard health.
        # Keep its link on the homepage; verify it with a real enrolled peer.
        if item.get("protocol") == "udp" or not item.get("port"):
            continue
        public = urlsplit(item["url"])
        # Authenticated APIs and native TCP services need a connection check,
        # while public HTTP services are checked through their advertised URL.
        if not item["http"] or item["plugin"] == "localai":
            url = (
                f"tcp://{public.hostname}:{public.port or (443 if public.scheme == 'https' else 80)}"
                if item["http"]
                else f"tcp://{item['name']}:{item['target']}"
            )
            conditions = ["[CONNECTED] == true"]
        else:
            url, conditions = item["url"], ["[STATUS] == 200"]
        checks.append(
            {
                "name": item["title"],
                "group": "Hub",
                "url": url,
                "interval": "1m",
                "conditions": conditions,
            },
        )
    gatus = {
        "storage": {
            "type": "sqlite",
            "path": "/data/gatus.db",
            "maximum-number-of-results": 100,
            "maximum-number-of-events": 500,
        },
        "ui": {
            "title": "ArchiveBox Hub",
            "header": "Service status",
            "link": base,
            "dashboard-heading": "Service status",
            "dashboard-subheading": "Availability and response times",
            "buttons": [
                {
                    "name": "GitHub",
                    "link": "https://github.com/ArchiveBox/archivebox-hub",
                },
            ],
        },
        "endpoints": checks,
    }
    # Gatus merges endpoint lists across YAML files, but rejects duplicate
    # scalar settings. A mounted site config owns the UI and storage settings.
    if output.with_name("custom.yaml").is_file():
        gatus = {"endpoints": checks}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(gatus, indent=2) + "\n")


if __name__ == "__main__":
    configure(
        json.loads(
            Path(os.environ.get("HUB_SERVICES", "/hub/services.json")).read_text(),
        ),
        os.environ["HUB_BASE_URL"],
        Path(os.environ.get("GATUS_CONFIG_PATH", "/data/config.yaml")),
    )
