"""Instapaper bookmark updates use tag names for additions and IDs for removals."""

from abx_plugins.plugins.peers.app import instapaper


def test_instapaper_tag_changes():
    # The remote-only tag must survive a local tag replacement.
    assert instapaper.tag_changes(
        {"linux", "networking"},
        {"linux", "drivers"},
        {"linux": 10, "drivers": 9, "kernel": 12},
    ) == {"add_tags": [{"name": "networking"}], "remove_tags": [{"id": 9}]}


def test_instapaper_tag_removal():
    # An independent remote deletion must not be undone by a local title edit.
    assert instapaper.tag_changes({"linux"}, {"linux"}, {}) == {}
    assert instapaper.tag_changes(set(), {"linux"}, {"linux": 10}) == {
        "remove_tags": [{"id": 10}],
    }
