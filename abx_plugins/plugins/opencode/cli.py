import rich_click as click
from django.conf import settings

from .archivebox.browser import get_cli_command as browser
from .archivebox.context import get_cli_command as context

cli = click.Group(
    "opencode",
    commands=[browser(settings.ARCHIVEBOX_HOST), context(settings.ARCHIVEBOX_HOST)],
)
