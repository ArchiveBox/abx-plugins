"""Real hooks, real TLSNotary evidence, and real OpenTimestamps calendars."""

import errno
import hashlib
import json
import os
import resource
import shutil
import socket
from pathlib import Path

from abx_plugins.plugins.base.testing import get_hook_script, run_hook_and_parse

PLUGINS = Path(__file__).resolve().parents[2]


def run_plugin(name: str, snap: Path, **config: str):
    hook = get_hook_script(PLUGINS / name, "on_Snapshot__*")
    assert hook is not None
    code, record, stderr = run_hook_and_parse(
        hook,
        "https://news.ycombinator.com/",
        None,
        cwd=snap,
        env={**os.environ, "SNAP_DIR": str(snap), **config},
        timeout=90,
    )
    assert record is not None, stderr
    return code, record, stderr


def capture_files(snap):
    shutil.copytree(
        PLUGINS / "tlsnotary/tests/fixtures/hacker-news",
        snap / "tlsnotary",
    )


def test_evidence_hooks_run_in_order():
    hooks = [
        get_hook_script(PLUGINS / name, "on_Snapshot__*")
        for name in ("tlsnotary", "hashes", "opentimestamps")
    ]
    assert all(hooks)
    names = [hook.name for hook in hooks if hook is not None]
    assert names == sorted(names)
    tlsnotary, hashes, opentimestamps = names
    assert ".bg." in tlsnotary
    # The manifest and its timestamp stay foreground: each starts only after
    # the previous evidence step has exited.
    assert ".bg." not in hashes
    assert ".bg." not in opentimestamps


def test_host_card_contains_standalone_preview():
    from jinja2 import Environment, FileSystemLoader

    templates = Environment(
        loader=FileSystemLoader(PLUGINS / "opentimestamps/templates"),
        autoescape=True,
    )
    output_path = "/archive/output/opentimestamps/hashes.json.ots"
    rendered = templates.get_template("card.html").render(output_path=output_path)
    assert f'data-output="{output_path}"' in rendered
    assert "Submission commitment mismatch" in rendered
    assert "'hashes.json'" in rendered
    assert "../hashes/hashes.json" not in rendered
    assert "submittedAt.toISOString()" in rendered
    assert "hash.after(time)" in rendered
    assert "card=1" not in rendered
    assert "<!doctype html>" in rendered


def test_proof_cards_keep_full_viewers_separate():
    for plugin in ("git", "tlsnotary", "opentimestamps"):
        card = (PLUGINS / plugin / "templates/card.html").read_text()
        full = (PLUGINS / plugin / "templates/full.html").read_text()
        assert "<!doctype html>" in card
        assert "srcdoc=" not in card
        assert not (PLUGINS / plugin / "templates/card_frame.html").exists()
        if plugin == "git":
            assert "'repository-card'" in card
            assert "'repository-card'" not in full
        assert "card=1" not in card
        assert "card-view" not in full
        assert "if(compact)" not in full
        assert "if(!compact)" not in full


def test_tlsnotary_card_keeps_complete_receipt_verification():
    from jinja2 import Environment, FileSystemLoader

    from abx_plugins.plugins.tlsnotary.cards import template_context

    verifier = (PLUGINS / "tlsnotary/hub/web/verify.mjs").read_text().strip()
    card = (PLUGINS / "tlsnotary/templates/card.html").read_text()
    assert '{% plugin_ui "tlsnotary" "verify" %}' in card
    # The card now embeds the shared verifier through its plugin template slot.
    templates = Environment(
        loader=FileSystemLoader(PLUGINS / "tlsnotary/templates"),
        autoescape=True,
    )
    rendered = templates.get_template("verify.html").render(
        template_context("verify", {}),
    )
    assert verifier in rendered


def test_hashes_publishes_completion_and_covers_tlsnotary(tmp_path):
    capture_files(tmp_path)
    code, record, stderr = run_plugin("hashes", tmp_path, HASHES_ENABLED="true")
    assert code == 0, stderr
    assert record["status"] == "succeeded"
    manifest = (tmp_path / "hashes/hashes.json").read_bytes()
    assert (tmp_path / "hashes/hashes.sha256").read_text().strip() == hashlib.sha256(
        manifest,
    ).hexdigest()
    data = json.loads(manifest)
    for item in data["files"]:
        assert (
            item["hash"]
            == hashlib.sha256((tmp_path / item["path"]).read_bytes()).hexdigest()
        )
    paths = {item["path"] for item in data["files"]}
    assert {
        "tlsnotary/receipt.json",
        "tlsnotary/response.http",
    } <= paths
    # Timestamp output must not recursively enter future Merkle trees.
    shutil.copytree(tmp_path / "tlsnotary", tmp_path / "opentimestamps", symlinks=True)
    code, record, stderr = run_plugin("hashes", tmp_path, HASHES_ENABLED="true")
    assert code == 0, stderr
    assert (
        json.loads((tmp_path / "hashes/hashes.json").read_bytes())["root_hash"]
        == data["root_hash"]
    )
    code, record, stderr = run_plugin("hashes", tmp_path, HASHES_ENABLED="false")
    assert code == 0 and record["status"] == "skipped", stderr
    assert not (tmp_path / "hashes/hashes.sha256").exists()


def test_disabled_and_missing_or_unfinished_hashes(tmp_path):
    code, record, stderr = run_plugin(
        "opentimestamps",
        tmp_path,
        OPENTIMESTAMPS_ENABLED="false",
    )
    assert code == 0 and record["status"] == "skipped", stderr
    assert not (tmp_path / "opentimestamps/hashes.json.ots").exists()
    code, record, stderr = run_plugin(
        "opentimestamps",
        tmp_path,
        OPENTIMESTAMPS_ENABLED="true",
    )
    assert code != 0 and record["status"] == "failed", stderr
    assert "hashes.sha256" in record["output_str"]
    capture_files(tmp_path)
    code, record, stderr = run_plugin("hashes", tmp_path, HASHES_ENABLED="true")
    assert code == 0, stderr
    (tmp_path / "hashes/hashes.json").write_text('{"root_hash":')
    code, record, stderr = run_plugin(
        "opentimestamps",
        tmp_path,
        OPENTIMESTAMPS_ENABLED="true",
    )
    assert code != 0 and record["status"] == "failed", stderr
    assert "completion checksum" in record["output_str"]
    assert not (tmp_path / "opentimestamps/hashes.json.ots").exists()


def test_hash_failure_invalidates_completion_and_preserves_manifest(tmp_path):
    file = tmp_path / "output.txt"
    file.write_text("real archived bytes")
    code, record, stderr = run_plugin("hashes", tmp_path, HASHES_ENABLED="true")
    assert code == 0, stderr
    manifest = (tmp_path / "hashes/hashes.json").read_bytes()
    # The hook inherits this limit, so writing the replacement manifest fails
    # even as root. Special files are deliberately excluded from the inventory.
    limits = resource.getrlimit(resource.RLIMIT_FSIZE)
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (len(manifest) // 2, limits[1]))
        code, record, stderr = run_plugin("hashes", tmp_path, HASHES_ENABLED="true")
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)
    assert code != 0 and record["status"] == "failed", stderr
    assert f"[Errno {errno.EFBIG}]" in record["output_str"]
    assert not (tmp_path / "hashes/hashes.sha256").exists()
    assert (tmp_path / "hashes/hashes.json").read_bytes() == manifest


def test_live_stamp_preserves_quorum_with_one_unavailable_calendar(tmp_path):
    from abx_plugins.plugins.base.testing import install_required_binary_from_config

    plugin = PLUGINS / "opentimestamps"
    binary = install_required_binary_from_config(plugin, "ots")
    assert binary.abspath
    defaults = json.loads((plugin / "config.json").read_text())["properties"]
    calendars = defaults["OPENTIMESTAMPS_CALENDARS"]["default"].copy()
    capture_files(tmp_path)
    code, _, stderr = run_plugin("hashes", tmp_path, HASHES_ENABLED="true")
    assert code == 0, stderr
    manifest = (tmp_path / "hashes/hashes.json").read_bytes()

    # A closed loopback port produces a real refused connection. Replacing
    # one default endpoint proves redundancy without reducing the proof quorum
    # or depending on a public calendar being broken during the test.
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        calendars[0] = f"http://127.0.0.1:{unavailable.getsockname()[1]}"
    code, record, stderr = run_plugin(
        "opentimestamps",
        tmp_path,
        OPENTIMESTAMPS_ENABLED="true",
        OPENTIMESTAMPS_BINARY=str(binary.abspath),
        OPENTIMESTAMPS_CALENDARS=json.dumps(calendars),
        HASHES_ENABLED="true",
    )
    assert code == 0 and record["status"] == "succeeded", stderr
    assert "Connection refused" in stderr
    output = tmp_path / "opentimestamps"
    assert (output / "hashes.json").read_bytes() == manifest
    submission = json.loads((output / "submission.json").read_text())
    assert submission["required_calendar_replies"] == 2
    assert submission["manifest_sha256"] == hashlib.sha256(manifest).hexdigest()
    assert len(set(submission["pending_attestations"])) >= 2
    assert all("127.0.0.1" not in uri for uri in submission["pending_attestations"])
    info = (output / "proof-info.txt").read_text()
    assert f"File sha256 hash: {hashlib.sha256(manifest).hexdigest()}" in info
    assert (output / "hashes.json.ots").stat().st_size > 0


def test_live_stamp_and_failed_rerun_preserves_evidence(tmp_path):
    import subprocess

    from abx_plugins.plugins.base.testing import install_required_binary_from_config

    binary = install_required_binary_from_config(PLUGINS / "opentimestamps", "ots")
    assert binary.abspath
    config = {
        "OPENTIMESTAMPS_ENABLED": "true",
        "OPENTIMESTAMPS_BINARY": str(binary.abspath),
        "HASHES_ENABLED": "true",
    }
    capture_files(tmp_path)
    code, record, stderr = run_plugin("hashes", tmp_path, HASHES_ENABLED="true")
    assert code == 0, stderr
    manifest = (tmp_path / "hashes/hashes.json").read_bytes()
    code, record, stderr = run_plugin("opentimestamps", tmp_path, **config)
    assert code == 0 and record["status"] == "succeeded", stderr
    current = tmp_path / "opentimestamps"
    assert (current / "hashes.json").read_bytes() == manifest
    proof = (current / "hashes.json.ots").read_bytes()
    info = subprocess.run(
        [str(binary.abspath), "info", str(current / "hashes.json.ots")],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert info.returncode == 0, info.stderr
    assert f"File sha256 hash: {hashlib.sha256(manifest).hexdigest()}" in info.stdout
    assert "PendingAttestation" in info.stdout
    assert record["output_str"] == "opentimestamps/hashes.json.ots"
    assert {path.name for path in current.iterdir()} == {
        "hashes.json",
        "hashes.json.ots",
        "submission.json",
        "proof-info.txt",
    }

    submission = json.loads((current / "submission.json").read_text())
    assert submission["manifest_sha256"] == hashlib.sha256(manifest).hexdigest()
    assert (
        submission["submitted_digest"]
        == hashlib.sha256(
            bytes.fromhex(submission["manifest_sha256"] + submission["nonce_hex"]),
        ).hexdigest()
    )
    assert f"append {submission['nonce_hex']}" in info.stdout
    assert len(submission["pending_attestations"]) >= 2
    assert not (current / "hashes.json").is_symlink()
    assert not any(path.is_dir() for path in current.iterdir())
    # A successful second invocation silently replaces the fixed proof path.
    code, record, stderr = run_plugin("opentimestamps", tmp_path, **config)
    assert code == 0 and record["status"] == "succeeded", stderr
    replacement = (current / "hashes.json.ots").read_bytes()
    assert replacement != proof  # The real client generates a fresh random nonce.
    proof = replacement

    # The real client must reject altered manifest bytes before network verification.
    altered = tmp_path / "altered.json"
    altered.write_bytes(manifest + b"\n")
    verify = subprocess.run(
        [
            str(binary.abspath),
            "verify",
            "-f",
            str(altered),
            str(current / "hashes.json.ots"),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert verify.returncode != 0
    assert "does not match" in verify.stderr

    # A fresh manifest must not silently retarget the saved proof if stamping fails.
    code, record, stderr = run_plugin("hashes", tmp_path, HASHES_ENABLED="True")
    assert code == 0 and record["status"] == "succeeded", stderr
    assert (tmp_path / "hashes/hashes.json").read_bytes() != manifest

    # A real unavailable loopback endpoint, without a fake calendar server.
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        config.update(
            OPENTIMESTAMPS_CALENDARS=json.dumps(
                [f"http://127.0.0.1:{unavailable.getsockname()[1]}"],
            ),
            OPENTIMESTAMPS_REQUIRED_CALENDARS="1",
            OPENTIMESTAMPS_TIMEOUT="5",
        )
        code, record, stderr = run_plugin("opentimestamps", tmp_path, **config)
    assert code != 0 and record["status"] == "failed", stderr
    assert (current / "hashes.json.ots").read_bytes() == proof
    assert (current / "hashes.json").read_bytes() == manifest
    assert not any(path.is_dir() for path in current.iterdir())
    assert not (current / "hashes.json").is_symlink()
