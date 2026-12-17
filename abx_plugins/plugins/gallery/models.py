"""Show identical images once even when captured by several hooks."""

from abx_plugins.plugins.base.hash_inventory import unique_files


def select_files(files):
    return unique_files(files)
