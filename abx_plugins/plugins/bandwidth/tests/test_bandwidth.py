from abx_plugins.plugins.bandwidth.limits import _rules, get_snapshot_admission


def test_disabled_admission():
    assert get_snapshot_admission(None, {"BANDWIDTH_ENABLED": False}, None) is None


def test_domain_limits_without_default():
    limits = {"sqlite.org": {"day:global": 100}}
    assert _rules(limits, "sqlite.org") == {"day:global": 100}
    assert _rules(limits, "archivebox.io") == {}
    assert _rules(limits, "sqlite.org", {"*": {"min:global": 3}}) == {
        "day:global": 100,
        "min:global": 3,
    }
