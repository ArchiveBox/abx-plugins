import json

from abx_plugins.plugins.base.testing import get_plugin_dir
from abx_plugins.plugins.base.utils import load_config


def test_domain_limits_without_default():
    limits = {"sqlite.org": {"day:global": 1}}
    config = load_config(
        get_plugin_dir(__file__) / "config.json",
        environ={
            "BANDWIDTH_ENABLED": "false",
            "BANDWIDTH_PER_DOMAIN": json.dumps(limits),
        },
    )
    assert config.BANDWIDTH_ENABLED is False
    assert config.BANDWIDTH_PER_DOMAIN == limits
    # Collections from released versions may still use the previous key.
    previous = load_config(
        get_plugin_dir(__file__) / "config.json",
        environ={"DOMAIN_RATE_LIMITS": json.dumps(limits)},
    )
    assert previous.BANDWIDTH_PER_DOMAIN == limits


def test_storage_transfer_limits(tmp_path):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from abx_plugins.plugins.bandwidth.limits import get_transfer_limits

    source = get_plugin_dir(__file__) / "config.json"
    domain = "storage.googleapis.com"
    rules = {
        "*": {"upload:machine": 4, "download:machine": 4},
        domain: {"download:machine": 0},
    }
    config = {
        "DATA_DIR": str(tmp_path),
        "TMP_DIR": str(tmp_path),
        "BANDWIDTH_PER_DOMAIN": rules,
    }
    assert get_transfer_limits({**config, "BANDWIDTH_ENABLED": False}, domain) is None
    assert get_transfer_limits(config, "") is None
    limits = get_transfer_limits(config, domain)
    assert limits is not None
    assert limits.sample()["download"] == {"bytes": 0, "rate": 0, "limit": 0}

    def upload():
        # Independent transfers share one budget even when they open the file
        # at the same time, as happens for multipart uploads.
        worker = get_transfer_limits(config, domain)
        assert worker is not None
        with source.open("rb") as stream:
            while chunk := stream.read(worker.chunk_size("upload")):
                worker.record("upload", len(chunk))

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(upload) for _ in range(2)]
        for job in jobs:
            job.result()
    size = source.stat().st_size * 2
    assert time.monotonic() - started >= size / 4096
    sample = limits.sample()
    assert sample["upload"]["bytes"] == size
    assert sample["upload"]["rate"] > 0
    assert sample["download"]["bytes"] == 0
