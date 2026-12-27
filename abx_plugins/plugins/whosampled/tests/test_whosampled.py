import json
from pathlib import Path

from abx_plugins.plugins.whosampled.samples import sample_sources, same_track


def test_sample_direction():
    # Selected MusicBrainz fields from /ws/2/isrc/GBDUW0000059 with
    # artist-credits and recording-rels. This ISRC also returns Hard Work.
    path = Path(__file__).with_name("fixtures") / "GBDUW0000059.json"
    recordings = json.loads(path.read_text())
    track = {"title": "Harder Better Faster Stronger", "artist": "Daft Punk"}
    assert sample_sources(track, recordings) == [
        {
            "artist": "Edwin Birdsong",
            "title": "Cola Bottle Baby",
            "url": "https://musicbrainz.org/recording/40c14d4c-ed39-4c3f-8183-b93d62a7e460",
        },
    ]
    assert sample_sources(track, recordings[:1]) is None
    assert same_track(track, "Daft Punk", recordings[1]["title"])
    assert not same_track(track, "Kanye West", "Stronger")
