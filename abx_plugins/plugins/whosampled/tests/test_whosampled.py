import json
import os
import subprocess
import time
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "on_Snapshot__92_whosampled.js"


def catalog_assertions(code):
    subprocess.run(
        [
            "node",
            "-e",
            """
            const assert = require("node:assert/strict");
            const {sameTrack, sampleSources, confirmedSamples} = require(process.argv[1]);
            const recordings = require("./fixtures/GBDUW0000059.json");
            """
            + code,
            str(HOOK),
        ],
        cwd=Path(__file__).parent,
        check=True,
    )


def test_cancel_lookup_closes_only_its_tab(tmp_path, ensure_chrome_test_prereqs):
    from abx_plugins.plugins.base.testing import install_required_binary_from_config
    from abx_plugins.plugins.chrome.tests.chrome_test_helpers import (
        chrome_session,
        fetch_devtools_targets,
    )

    # A cold ffmpeg install can outlast the tab deadline before Node starts.
    # Resolve the hook's dependencies before timing browser behavior.
    for name in ("ffprobe", "node-html-parser"):
        assert install_required_binary_from_config(HOOK.parent, name).abspath

    # Cancel on tab creation so this checks ownership independently of
    # catalog availability. The crawl browser and snapshot must survive.
    with chrome_session(tmp_path, test_url="https://archivebox.io/") as (_, _, _, env):
        crawl = Path(env["CRAWL_DIR"])
        cdp = (crawl / "chrome" / "cdp_url.txt").read_text().strip()

        def pages():
            return {t["id"] for t in fetch_devtools_targets(cdp) if t["type"] == "page"}

        before = pages()
        assert before
        # Use the actual hook entry point: killing a detached helper cannot
        # prove that the worker can cancel a lookup and reclaim its own tab.
        url = "https://tomlehrersongs.com/wp-content/uploads/2021/10/4-The-Elements.mp3"
        subprocess.run(
            [
                "curl",
                "-fsSL",
                url,
                "-o",
                str(Path(env["SNAP_DIR"]) / "4-The-Elements.mp3"),
            ],
            check=True,
            timeout=45,
        )
        with subprocess.Popen(
            [str(HOOK), f"--url={url}"],
            env=env | {"WHOSAMPLED_ENABLED": "true"},
            cwd=env["SNAP_DIR"],
            stdout=subprocess.PIPE,
            text=True,
        ) as process:
            deadline = time.monotonic() + 60
            while not pages() - before:
                assert process.poll() is None
                assert time.monotonic() < deadline
                time.sleep(0.01)
            process.terminate()
            assert process.wait(timeout=5) == 1
            assert process.stdout
            record = json.load(process.stdout)
            assert record["status"] == "failed"
            assert "WhoSampled" in record["output_str"]
            assert not (Path(env["SNAP_DIR"]) / "whosampled/whosampled.json").exists()
            assert pages() == before


def test_signed_in_sample_page(tmp_path):
    from abx_plugins.plugins.base.testing import run_hook

    # Public metadata from the signed-in extension capture. The second table
    # lists songs sampling Bring It On, the opposite direction to our credits.
    page = Path(__file__).with_name("fixtures") / "1571689.html"
    url = "https://www.whosampled.com/sample/1571689/Jay-Z-Jaz-Sauce-Money-Bring-It-On-Jeff-Todd-Car-Tune/"
    document = tmp_path / "chrome_extension_singlefile" / "singlefile.html"
    document.parent.mkdir()
    document.write_bytes(page.read_bytes())
    code, output, errors = run_hook(
        HOOK,
        url,
        None,
        cwd=tmp_path,
        env=dict(os.environ, SNAP_DIR=str(tmp_path), WHOSAMPLED_ENABLED="true"),
    )
    assert code == 0, errors
    assert json.loads(output)["status"] == "succeeded"
    result = json.loads((tmp_path / "whosampled" / "whosampled.json").read_text())
    [file] = result["files"]
    [track] = file["tracks"]
    assert track["artist"] == "Jay-Z feat. Jaz and Sauce Money"
    assert track["title"] == "Bring It On"
    assert track["album"] == "Reasonable Doubt"
    assert track["whosampled_url"] == "https://www.whosampled.com/Jay-Z/Bring-It-On/"
    assert [(s["artist"], s["title"]) for s in track["samples"]] == [
        ("Jeff Todd", "Car-Tune"),
        ("D&D All-Stars", "1, 2 Pass It"),
    ]
    assert track["samples"][0]["whosampled"] == url
    assert track["samples"][1]["whosampled"].startswith(
        "https://www.whosampled.com/sample/18640/",
    )


def test_sample_direction():
    # Selected MusicBrainz fields from /ws/2/isrc/GBDUW0000059 with
    # artist-credits and recording-rels. This ISRC also returns Hard Work.
    catalog_assertions("""
        const track = {title: "Harder Better Faster Stronger", artist: "Daft Punk"};
        assert.deepEqual(sampleSources(track, recordings), [{
            artist: "Edwin Birdsong",
            title: "Cola Bottle Baby",
            url: "https://musicbrainz.org/recording/40c14d4c-ed39-4c3f-8183-b93d62a7e460",
        }]);
        assert.equal(sampleSources(track, recordings.slice(0, 1)), null);
        assert.ok(sameTrack(track, "Daft Punk", recordings[1].title));
        assert.ok(!sameTrack(track, "Kanye West", "Stronger"));
    """)


def test_disabled_hook(tmp_path):
    from abx_plugins.plugins.base.testing import run_hook

    directory = Path(__file__).resolve().parents[1]
    code, output, errors = run_hook(
        HOOK,
        json.loads((directory / "screenshot.json").read_text())["url"],
        None,
        cwd=tmp_path,
        env=dict(os.environ, SNAP_DIR=str(tmp_path), WHOSAMPLED_ENABLED="false"),
    )
    assert code == 0, errors
    assert json.loads(output)["status"] == "skipped"
    assert not (tmp_path / "whosampled" / "whosampled.json").exists()


def test_failed_sample_lookup_cannot_use_an_apple_match():
    catalog_assertions("""
        const track = require("./fixtures/USJ3V2105912.json");
        assert.equal(track.apple.trackId, 1604508178);
        assert.throws(() => confirmedSamples(track.whosampled, track.musicbrainz), /WhoSampled.*HTTP 403/);
    """)


def test_missing_and_empty_credits():
    catalog_assertions("""
        const recording = recordings[0];
        const unrelated = sampleSources({
            artist: recording["artist-credit"][0].name, title: recording.title
        }, recordings);
        assert.deepEqual(unrelated, []);
        assert.deepEqual(confirmedSamples(null, unrelated), []);
        assert.deepEqual(confirmedSamples(unrelated, null), []);
    """)
