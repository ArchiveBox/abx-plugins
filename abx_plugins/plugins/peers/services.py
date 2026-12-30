"""Publish the server’s configured DNS-SD advertisements."""

import os
import shlex
import sys


def get_services(host, config):
    values = config if isinstance(config, dict) else vars(config)
    if not values.get("PEERS_ENABLED", True):
        return
    bind = values.get("BIND_ADDR", "127.0.0.1:5797")
    base = values.get("BASE_URL") or ""
    module = __name__.rsplit(".", 1)[0] + ".app.discovery"

    def prepare():
        # With subdomain routing the base site can be a separate website.
        # Discovery clients contact the advertised API origin without redirects.
        urls = str(base)
        if urls:
            api = host.route_urls(None)["api"].removesuffix("/api/")
            if api.startswith("https://"):
                urls = ",".join(dict.fromkeys([api, *urls.split(",")]))
        return {
            "name": "worker_peers",
            "command": shlex.join([sys.executable, "-m", module, str(bind), urls]),
            "environment": f'DJANGO_SETTINGS_MODULE="{os.environ["DJANGO_SETTINGS_MODULE"]}"',
            "autostart": "true",
            "autorestart": "true",
            "stopasgroup": "true",
            "killasgroup": "true",
            "stdout_logfile": "logs/worker_peers.log",
            "redirect_stderr": "true",
        }

    yield {
        "name": "worker_peers",
        "label": "Peers",
        "contexts": ("server",),
        "prepare": prepare,
    }
