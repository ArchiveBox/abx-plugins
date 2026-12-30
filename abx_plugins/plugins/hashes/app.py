"""Expose saved hash inventories to the host."""

from pathlib import Path

from abx_plugins.plugins.base.hash_inventory import read_inventory


def read_snapshot_inventory(snapshot_dir, *, verify=False):
    return read_inventory(Path(snapshot_dir) / "hashes" / "hashes.json", verify=verify)
