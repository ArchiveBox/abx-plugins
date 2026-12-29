"""Start one discovery worker alongside the web server, including with no tabs open."""

import os
import shlex
import sys
from functools import partial


def prepare(directory, bind, base, registry):
    return {
        "name": "worker_peers",
        "command": shlex.join(
            [
                sys.executable,
                "-m",
                __name__.rsplit(".", 1)[0] + ".app.discovery",
                directory,
                bind,
                base,
                registry,
            ],
        ),
        "environment": f'DJANGO_SETTINGS_MODULE="{os.environ["DJANGO_SETTINGS_MODULE"]}"',
        "autostart": "true",
        "autorestart": "true",
        "stopasgroup": "true",
        "killasgroup": "true",
        "stdout_logfile": "logs/worker_peers.log",
        "redirect_stderr": "true",
    }


def get_services(host, config):
    values = config if isinstance(config, dict) else vars(config)
    if not values.get("PEERS_ENABLED", True):
        return ()
    return (
        {
            "name": "worker_peers",
            "label": "Peers",
            "contexts": ("server",),
            "prepare": partial(
                prepare,
                str(host.request_config()["DATA_DIR"]),
                str(values.get("BIND_ADDR", "127.0.0.1:5797")),
                str(values.get("BASE_URL") or ""),
                values.get(
                    "PEERS_REGISTRY_URL",
                    "https://peers.archivebox.io/v1/peers",
                ),
            ),
        },
    )
