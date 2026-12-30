"""OpenCode WebSockets and CLI commands."""


def get_cli_commands(host):
    from .archivebox.browser import get_cli_command as browser_command
    from .archivebox.context import get_cli_command as context_command

    return [browser_command(host), context_command(host)]


def get_websocket_views(host):
    from functools import partial

    from .views import websocket_view

    return {"opencode-proxy": partial(websocket_view, host=host)}
