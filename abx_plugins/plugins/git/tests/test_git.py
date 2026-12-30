"""
Integration tests for git plugin

Tests verify:
1. Validate hook checks for git binary
2. Verify deps with abxpkg
3. Standalone git extractor execution
"""

import os
import socket
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
import pytest

from abx_plugins.plugins.base.testing import (
    install_required_binary_from_config,
    parse_jsonl_output,
)
from abx_plugins.plugins.git.tests.test_git_timeout import (
    restore_repository,
    stop_owned_process,
    unused_port,
    wait_for_listener,
)

PLUGIN_DIR = Path(__file__).parent.parent
_GIT_HOOK = next(PLUGIN_DIR.glob("on_Snapshot__*_git.*"), None)
if _GIT_HOOK is None:
    raise FileNotFoundError(f"Hook not found in {PLUGIN_DIR}")
GIT_HOOK = _GIT_HOOK
TEST_URL = "https://github.com/ArchiveBox/abxpkg.git"


def test_hook_script_exists():
    assert GIT_HOOK.exists()


def test_verify_deps_with_abxpkg():
    """Verify git is available via abxpkg."""
    git_loaded = install_required_binary_from_config(PLUGIN_DIR, "git")

    assert git_loaded and git_loaded.abspath, "git is required for git plugin tests"


def test_handles_non_git_url():
    with tempfile.TemporaryDirectory() as tmpdir:
        result = subprocess.run(
            [
                str(GIT_HOOK),
                "--url",
                "https://example.com",
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0

        result_json = parse_jsonl_output(result.stdout)
        assert result_json == {
            "type": "ArchiveResult",
            "status": "noresults",
            "output_str": "Not a git URL",
        }, result_json
        assert (
            "Skipping git clone for non-git URL: https://example.com" in result.stderr
        )


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("https://wicg.github.io/file-system-access/", "Not a git URL"),
        ("https://github.com/sponsors/pirate", "Not a git URL"),
        ("https://github.com/topics/python", "Not a git URL"),
        ("https://github.com/orgs/ArchiveBox/repositories", "Not a git URL"),
        (
            "https://github.com/ArchiveBox/abxpkg/issues",
            "Is git URL but is not homepage",
        ),
        (
            "https://github.com/ArchiveBox/abxpkg/tree/main",
            "Is git URL but is not homepage",
        ),
        (
            "https://gitlab.com/gitlab-org/gitlab/-/issues",
            "Is git URL but is not homepage",
        ),
        (
            "https://github.com/ArchiveBox/abxpkg/blob/main/README.md",
            "Is git URL but is not homepage",
        ),
        (
            "https://wicg.github.io/__archivebox_missing_repository__.git",
            "No git repository found",
        ),
    ],
)
def test_expected_repository_absence_exits_cleanly(tmp_path, url, message):
    output = tmp_path / "git"
    output.mkdir()
    previous = output / "previous.txt"
    previous.write_text("Preserve the previous capture until replacement.\n")
    result = subprocess.run(
        [str(GIT_HOOK), "--url", url],
        cwd=tmp_path,
        env={**os.environ, "SNAP_DIR": str(tmp_path), "GIT_TERMINAL_PROMPT": "0"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    expected = {"type": "ArchiveResult", "status": "noresults", "output_str": message}
    if message == "Is git URL but is not homepage":
        expected["output_json"] = {"repo_url": "/".join(url.split("/")[:5])}
    assert parse_jsonl_output(result.stdout) == expected
    assert previous.read_text() == "Preserve the previous capture until replacement.\n"
    if message == "Not a git URL":
        assert not (output / ".git").exists()
    assert not (output / "repository.zip").exists()


@pytest.mark.parametrize(
    ("url", "homepage"),
    [
        (
            "https://github.com/ArchiveBox/abxpkg#readme",
            "https://github.com/ArchiveBox/abxpkg",
        ),
        (
            "https://github.com/ArchiveBox/abxpkg?tab=readme-ov-file",
            "https://github.com/ArchiveBox/abxpkg",
        ),
        (
            "https://github.com/ArchiveBox/abxpkg/",
            "https://github.com/ArchiveBox/abxpkg",
        ),
        (
            "https://github.com/ArchiveBox/abxpkg.git",
            "https://github.com/ArchiveBox/abxpkg",
        ),
        (
            "https://github.com/simonw/llm/discussions/2092",
            "https://github.com/simonw/llm",
        ),
        (
            "https://gitlab.com/gitlab-org/project-templates/express/-/tree/main",
            "https://gitlab.com/gitlab-org/project-templates/express",
        ),
        (
            "https://bitbucket.org/atlassianlabs/atlassian-oauth-examples/src/master/",
            "https://bitbucket.org/atlassianlabs/atlassian-oauth-examples",
        ),
        ("https://github.com/ArchiveBox", None),
        ("https://github.com/orgs/ArchiveBox/discussions", None),
        ("https://gitlab.com/groups/gitlab-org/-/issues", None),
        ("https://bitbucket.org/atlassian/workspace/repositories/", None),
    ],
)
def test_repository_homepage(tmp_path, url, homepage):
    result = subprocess.run(
        [str(GIT_HOOK), "--url", url],
        cwd=tmp_path,
        env={**os.environ, "SNAP_DIR": str(tmp_path), "GIT_TERMINAL_PROMPT": "0"},
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record is not None, result.stdout
    assert record["status"] == "noresults"
    assert record.get("output_json") == ({"repo_url": homepage} if homepage else None)
    assert not (tmp_path / "git" / "repository.zip").exists()


def test_refused_git_connection_remains_failed(tmp_path):
    with socket.socket() as closed_service:
        closed_service.bind(("127.0.0.1", 0))
        port = closed_service.getsockname()[1]
        # A bound socket with no listener produces a real refused connection.
        result = subprocess.run(
            [str(GIT_HOOK), "--url", f"http://127.0.0.1:{port}/repository.git"],
            cwd=tmp_path,
            env={**os.environ, "SNAP_DIR": str(tmp_path), "NO_PROXY": "127.0.0.1"},
            capture_output=True,
            text=True,
            timeout=30,
        )
    assert result.returncode == 1
    record = parse_jsonl_output(result.stdout)
    assert record is not None, result.stdout
    assert record["status"] == "failed"
    assert "git fetch failed" in record["output_str"]
    assert "Failed to connect" in record["output_str"]


def test_denied_https_preserves_acquisition_error_and_previous_output(tmp_path):
    output = tmp_path / "git"
    output.mkdir()
    previous = output / "previous.txt"
    previous.write_bytes(b"Previous complete capture\n")
    result = subprocess.run(
        [str(GIT_HOOK), "--url", "https://example.com/repository.git"],
        cwd=tmp_path,
        env={
            **os.environ,
            "SNAP_DIR": str(tmp_path),
            "TMP_DIR": str(tmp_path / "runtime"),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "protocol.https.allow",
            "GIT_CONFIG_VALUE_0": "never",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert parse_jsonl_output(result.stdout) == {
        "type": "ArchiveResult",
        "status": "failed",
        "output_str": "git fetch failed (exit=128): fatal: transport 'https' not allowed",
    }
    assert previous.read_bytes() == b"Previous complete capture\n"


@pytest.mark.parametrize(
    ("git_url", "clone_any_subpath"),
    [
        ("https://github.com/ArchiveBox/abxpkg", False),
        ("https://github.com/ArchiveBox/abxpkg/issues", True),
    ],
)
def test_real_git_repo(git_url, clone_any_subpath):
    """Test that git can clone a real GitHub repository."""
    git_loaded = install_required_binary_from_config(PLUGIN_DIR, "git")
    assert git_loaded and git_loaded.abspath, "git is required for git plugin tests"
    assert Path(git_loaded.abspath).is_file(), git_loaded.abspath

    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        env = os.environ.copy()
        if clone_any_subpath:
            env["GIT_CLONE_ANY_SUBPATH"] = "True"
        env["GIT_TIMEOUT"] = "120"  # Give it time to clone
        env["GIT_BINARY"] = str(git_loaded.abspath)
        env["SNAP_DIR"] = str(tmpdir)
        env["CRAWL_DIR"] = str(tmpdir)

        start_time = time.time()
        result = subprocess.run(
            [
                str(GIT_HOOK),
                "--url",
                git_url,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
        )
        elapsed_time = time.time() - start_time

        # Should succeed
        assert result.returncode == 0, (
            f"Should clone repository successfully: {result.stderr}"
        )

        # Parse JSONL output
        result_json = parse_jsonl_output(result.stdout)

        assert result_json, (
            f"Should have ArchiveResult JSONL output. stdout: {result.stdout}"
        )
        assert result_json == {
            "type": "ArchiveResult",
            "status": "succeeded",
            "output_str": "git/repository.zip",
        }, result_json

        output_path = tmpdir / "git"
        checkout = restore_repository(output_path, tmpdir / "restored")
        assert (output_path / "README.md").read_bytes() == (
            checkout / "README.md"
        ).read_bytes()
        assert (checkout / ".git" / "HEAD").is_file()
        subprocess.run(
            [str(git_loaded.abspath), "-C", str(checkout), "fsck", "--full"],
            check=True,
            timeout=30,
        )

        print(f"Successfully cloned repository in {elapsed_time:.2f}s")


def test_git_checks_out_remote_default_branch_and_retains_other_branches(tmp_path):
    """FETCH_HEAD's first branch need not be the remote's default branch."""
    source = tmp_path / "source.git"
    source.mkdir()
    git = install_required_binary_from_config(PLUGIN_DIR, "git")
    assert git.loaded_abspath
    binary = str(git.loaded_abspath)

    def run(*args):
        return subprocess.run(
            [binary, "-C", str(source), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()

    run("init", "--initial-branch=main")
    (source / "branch.txt").write_text("default branch content\n")
    (source / "README.md").write_text("# Default branch documentation\n")
    run("add", "branch.txt", "README.md")
    run(
        "-c",
        "user.name=ArchiveBox Test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "Default branch",
    )
    default_commit = run("rev-parse", "HEAD")
    run("checkout", "-b", "aaa-other")
    (source / "branch.txt").write_text("other branch content\n")
    (source / "README.md").unlink()
    (source / "README.md").symlink_to("branch.txt")
    run("add", "branch.txt", "README.md")
    run(
        "-c",
        "user.name=ArchiveBox Test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "Other branch",
    )
    other_commit = run("rev-parse", "HEAD")
    run("checkout", "main")
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    port = unused_port()
    daemon_log = tmp_path / "git-daemon.log"
    with daemon_log.open("wb") as log:
        daemon = subprocess.Popen(
            [
                binary,
                "daemon",
                "--export-all",
                "--listen=127.0.0.1",
                f"--port={port}",
                f"--base-path={tmp_path}",
                str(tmp_path),
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        wait_for_listener(port, daemon, daemon_log)
        # Also reuse the output after the remote changes its default branch.
        # A cached local HEAD must not decide the next capture's working tree.
        for branch, expected_head, contents in (
            ("main", default_commit, "default branch content\n"),
            ("aaa-other", other_commit, "other branch content\n"),
        ):
            run("checkout", branch)
            result = subprocess.run(
                [str(GIT_HOOK), "--url", "https://archivebox.io/tests/source.git"],
                cwd=snapshot,
                env={
                    **os.environ,
                    "SNAP_DIR": str(snapshot),
                    "GIT_BINARY": binary,
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": f"url.git://127.0.0.1:{port}/.insteadOf",
                    "GIT_CONFIG_VALUE_0": "https://archivebox.io/tests/",
                },
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            record = parse_jsonl_output(result.stdout)
            assert record is not None, result.stdout
            assert record["status"] == "succeeded", result.stdout + result.stderr
            output = restore_repository(
                snapshot / "git",
                snapshot / f"restored-{branch}",
            )
            assert (output / "branch.txt").read_text() == contents
            readme = snapshot / "git" / "README.md"
            if branch == "main":
                assert readme.read_text() == "# Default branch documentation\n"
            else:
                assert (output / "README.md").readlink() == Path("branch.txt")
                assert not readme.exists()
                assert not readme.is_symlink()
            for ref, expected in (
                ("HEAD", expected_head),
                ("refs/remotes/origin/main", default_commit),
                ("refs/remotes/origin/aaa-other", other_commit),
            ):
                actual = subprocess.run(
                    [binary, "-C", str(output), "rev-parse", ref],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=10,
                )
                assert actual.stdout.strip() == expected
    finally:
        stop_owned_process(daemon)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def test_cache_reuses_original_checkout_until_fetch_expires(tmp_path):
    import json

    url = "https://github.com/example/cache-test"
    upstream = tmp_path / "upstream"
    subprocess.run(["git", "init", "-q", upstream], check=True)
    (upstream / "Readme.MD").write_text("archived bytes")
    subprocess.run(["git", "-C", upstream, "add", "Readme.MD"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            upstream,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "seed",
        ],
        check=True,
    )

    def capture(name, previous, ttl, expected=b"archived bytes"):
        snap = tmp_path / name
        snap.mkdir(exist_ok=True)
        result = subprocess.run(
            [str(GIT_HOOK), "--url", url + "/blob/main/" + name],
            cwd=snap,
            env={
                **os.environ,
                "DATA_DIR": str(tmp_path),
                "PLUGIN_CACHE_DIR": str(tmp_path / "cache/users/reader/plugins"),
                "SNAP_DIR": str(snap),
                "GIT_CLONE_ANY_SUBPATH": "True",
                "GIT_CACHE_TTL": str(ttl),
                "CACHE_CANDIDATES": json.dumps(
                    [
                        {
                            "snapdir": previous,
                            "url": url + "/issues/1",
                            "same_schedule": name == "scheduled",
                        },
                    ],
                ),
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": f"url.{upstream.as_uri()}.insteadOf",
                "GIT_CONFIG_VALUE_0": url,
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record is not None, result.stdout
        assert record["status"] == "succeeded"
        assert record and record["output_str"] == "git/repository.zip"
        assert not (snap / "git/.git").exists()
        with zipfile.ZipFile(snap / "git/repository.zip") as archive:
            assert archive.read("Readme.MD") == expected
            assert ".git/FETCH_HEAD" in archive.namelist()
        readme = snap / "git" / "README.md"
        assert readme.read_bytes() == expected
        assert not readme.is_symlink()
        return snap / "git"

    source = capture("first", "absent", 60)
    assert len(list((tmp_path / "cache/users/reader/plugins/git").glob("*.json"))) == 1
    capture("scheduled", "first", 60)
    source_zip = source / "repository.zip"
    original_mtime = source_zip.stat().st_mtime_ns
    (source / "git.jsonl").write_text("source sidecar")
    (upstream / "Readme.MD").write_text("fresh bytes")
    subprocess.run(
        [
            "git",
            "-C",
            upstream,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qam",
            "Update README",
        ],
        check=True,
    )
    for name, previous in [("second", "first"), ("third", "second")]:
        cached = capture(name, previous, 60) / "repository.zip"
        assert not cached.is_symlink()
        assert cached.read_bytes() == source_zip.read_bytes()
        assert cached.stat().st_mtime_ns == original_mtime
    capture("third", "first", 0, b"fresh bytes")
    assert (source / "git.jsonl").read_text() == "source sidecar"
    os.utime(source_zip, (1, 1))
    capture("second", "first", 60, b"fresh bytes")
    assert source_zip.stat().st_mtime == 1
    capture("forever", "first", -1)
