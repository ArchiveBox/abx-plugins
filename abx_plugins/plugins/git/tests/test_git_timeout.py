"""Real Git interruption must not poison the next capture or orphan helpers."""

import os
import signal
import socket
import subprocess
import sys
import time
import zipfile
import urllib.request
from pathlib import Path

import psutil
import pytest

from abx_plugins.plugins.base.testing import parse_jsonl_output

HOOK = next(Path(__file__).parents[1].glob("hooks/on_Snapshot__*_git.*"))


def run_git(repo, *args):
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def init_repo(repo):
    repo.mkdir()
    run_git(repo, "init")
    run_git(repo, "config", "user.name", "ArchiveBox regression")
    run_git(repo, "config", "user.email", "regression@archivebox.io")


def restore_repository(output: Path, checkout: Path) -> Path:
    archive = output / "repository.zip"
    assert archive.is_file()
    # Info-ZIP restores the Unix permissions and symlinks a working checkout needs.
    subprocess.run(
        ["unzip", "-q", str(archive), "-d", str(checkout)],
        check=True,
        timeout=30,
    )
    return checkout


def unused_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_listener(port, process, log_path):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return
        except OSError:
            time.sleep(0.01)
    raise AssertionError(
        f"Actual Git/HTTP server did not listen (exit={process.poll()}): "
        f"{log_path.read_text(errors='replace')}",
    )


def stop_owned_process(process):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=5)


@pytest.mark.parametrize("interruption", ["timeout", "kill"])
def test_timed_out_checkout_releases_its_own_index_lock(tmp_path, interruption):
    child_repo = tmp_path / "child.git"
    init_repo(child_repo)
    (child_repo / "nested.txt").write_text("Actual nested submodule data\n")
    run_git(child_repo, "add", ".")
    run_git(child_repo, "commit", "-m", "Nested content")
    nested_commit = run_git(child_repo, "rev-parse", "HEAD")
    source = tmp_path / "source.git"
    init_repo(source)
    # Enough real checkout work to observe index.lock without artificial Git
    # binaries or filters. SIGSTOP injects an OS stall into the actual reset.
    for number in range(4000):
        folder = source / str(number // 100)
        folder.mkdir(exist_ok=True)
        (folder / f"{number}.txt").write_text(f"Actual checkout entry {number}\n" * 32)
    run_git(
        source,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(child_repo),
        "nested",
    )
    executable = source / "executable.sh"
    executable.write_text("#!/bin/sh\nprintf '%s\\n' Git\n")
    executable.chmod(0o755)
    (source / "linked.txt").symlink_to("39/3999.txt")
    run_git(source, "add", ".")
    run_git(source, "commit", "-m", "Actual checkout fixture")
    expected_commit = run_git(source, "rev-parse", "HEAD")
    port = unused_port()
    daemon_log = tmp_path / "git-daemon.log"
    with daemon_log.open("wb") as output:
        daemon = subprocess.Popen(
            [
                "git",
                "daemon",
                "--export-all",
                "--reuseaddr",
                "--listen=127.0.0.1",
                f"--port={port}",
                f"--base-path={tmp_path}",
                str(tmp_path),
            ],
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    hook = None
    stopped = None
    try:
        wait_for_listener(port, daemon, daemon_log)
        snap = tmp_path / "snapshot"
        snap.mkdir()
        # Git's native URL rewrite keeps the public hook input HTTP-shaped
        # while all repository traffic goes to the real local Git daemon.
        env = {
            **os.environ,
            "SNAP_DIR": str(snap),
            "CRAWL_DIR": str(snap),
            "GIT_TIMEOUT": "10",
            "TMP_DIR": str(tmp_path / "runtime"),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.git://127.0.0.1:{port}/.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://archivebox.io/tests/",
            "GIT_ALLOW_PROTOCOL": "git:file",
        }
        command = [str(HOOK), "--url", "https://archivebox.io/tests/source.git"]
        hook = subprocess.Popen(
            command,
            cwd=snap,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        owner = psutil.Process(hook.pid)
        lock = snap / "git/.git/index.lock"
        stopped = None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and hook.poll() is None:
            for child in owner.children(recursive=True):
                try:
                    try:
                        args = child.cmdline()
                    except psutil.AccessDenied:
                        # macOS can return KERN_PROCARGS2/EINVAL while a child
                        # starts/exits, even for our own UID. An unreadable
                        # candidate is not proof that the target was observed:
                        # the assertion below still requires the real reset
                        # holding index.lock before testing interruption.
                        continue
                    if "reset" in args and "--hard" in args:
                        # Acquisition is isolated from prior output. Observe the
                        # actual reset's repository, not a guessed scratch path.
                        lock = Path(args[args.index("-C") + 1]) / ".git/index.lock"
                        if lock.exists():
                            child.send_signal(signal.SIGSTOP)
                            stopped = child
                            break
                except psutil.NoSuchProcess:
                    pass
            if stopped is not None:
                break
            time.sleep(0.001)
        assert stopped is not None, (
            "Did not observe the actual reset holding index.lock"
        )
        if interruption == "kill":
            # SIGKILL bypasses Python's finally. The actual Git reset still owns
            # its inherited lease, so another hook must not delete its scratch.
            hook.kill()
            hook.communicate(timeout=5)
            assert hook.returncode == -signal.SIGKILL
            assert lock.is_file()
            inode = lock.stat().st_ino
            competing = subprocess.run(
                command,
                cwd=snap,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert competing.returncode == 1
            failure = parse_jsonl_output(competing.stdout)
            assert failure and failure["status"] == "failed"
            assert "BlockingIOError" in failure["output_str"]
            assert lock.stat().st_ino == inode
            assert stopped.is_running()
            stopped.kill()
            stopped.wait(timeout=5)
            assert lock.exists(), "Abrupt termination must leave real stale scratch"
        else:
            interrupted_at = time.monotonic()
            stdout, stderr = hook.communicate(timeout=12)
            assert time.monotonic() - interrupted_at < 11
            assert hook.returncode == 1, stderr
            record = parse_jsonl_output(stdout)
            assert record and record["status"] == "failed"
            assert (
                record["output_str"] == "git reset failed: Timed out after 10 seconds"
            )
            assert not stopped.is_running()
            assert not lock.exists(), "Our timeout left Git's index lock behind"
        # A subsequent ordinary capture must work without deleting any lock.
        result = subprocess.run(
            command,
            cwd=snap,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        record = parse_jsonl_output(result.stdout)
        assert record and record["status"] == "succeeded"
        checkout = restore_repository(snap / "git", snap / "restored")
        assert len(list((snap / "git").iterdir())) == 1
        with zipfile.ZipFile(snap / "git/repository.zip") as archive:
            assert sum(n.endswith(".txt") for n in archive.namelist()) >= 4000
        assert (checkout / "linked.txt").readlink() == Path("39/3999.txt")
        assert os.access(checkout / "executable.sh", os.X_OK)
        assert run_git(checkout, "rev-parse", "HEAD") == expected_commit
        assert (checkout / "39/3999.txt").read_bytes() == (
            source / "39/3999.txt"
        ).read_bytes()
        assert run_git(checkout / "nested", "rev-parse", "HEAD") == nested_commit
        assert (checkout / "nested/nested.txt").read_bytes() == (
            child_repo / "nested.txt"
        ).read_bytes()
        assert not lock.exists()
        run_git(checkout, "fsck", "--full")
        run_git(checkout / "nested", "fsck", "--full")
        assert (
            run_git(checkout, "show", "HEAD:39/3999.txt")
            == (source / "39/3999.txt").read_text().strip()
        )
        submodules = run_git(checkout, "submodule", "status", "--recursive")
        assert nested_commit in submodules and "nested" in submodules
    finally:
        if stopped is not None and stopped.is_running():
            stopped.kill()
            stopped.wait(timeout=5)
        if hook is not None:
            stop_owned_process(hook)
        stop_owned_process(daemon)


def test_timeout_hard_kill_fallback_reaps_real_git_http_helper(tmp_path):
    port = unused_port()
    server_log = tmp_path / "http-server.log"
    with server_log.open("wb") as output:
        server = subprocess.Popen(
            [
                sys.executable,
                "-c",
                # HTTPServer resolves its unused CGI hostname before listening;
                # hosted macOS reverse DNS can block that startup for 30s.
                # Keep the real static-file handler without that DNS dependency.
                "import functools, http.server, socketserver, sys\n"
                "handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=sys.argv[2])\n"
                "with socketserver.TCPServer(('127.0.0.1', int(sys.argv[1])), handler) as server:\n"
                "    server.serve_forever()\n",
                str(port),
                str(tmp_path),
            ],
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    hook = None
    children = []
    try:
        wait_for_listener(port, server, server_log)
        proof = tmp_path / "proof.txt"
        proof.write_bytes(b"Real HTTP server ready\n")
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/proof.txt",
            timeout=5,
        ) as response:
            assert response.status == 200
            assert response.read() == proof.read_bytes()
        server.send_signal(signal.SIGSTOP)

        # Block SIGINT across exec to exercise forced cleanup of an actual Git
        # HTTP child that cannot acknowledge the normal interrupt signal.
        def block_interrupt():
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})

        env = {
            **os.environ,
            "SNAP_DIR": str(tmp_path / "snapshot"),
            "CRAWL_DIR": str(tmp_path),
            "GIT_TIMEOUT": "10",
            "NO_PROXY": "127.0.0.1",
            "GIT_TERMINAL_PROMPT": "0",
        }
        hook = subprocess.Popen(
            [str(HOOK), "--url", f"http://127.0.0.1:{port}/source.git"],
            cwd=tmp_path,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            preexec_fn=block_interrupt,
        )
        owner = psutil.Process(hook.pid)
        deadline = time.monotonic() + 5
        http_helper = None
        while time.monotonic() < deadline and hook.poll() is None:
            children = owner.children(recursive=True)
            for child in children:
                try:
                    try:
                        args = child.cmdline()
                    except psutil.AccessDenied:
                        # As above, macOS argv visibility races child startup
                        # and exit. Still require an identified HTTP helper;
                        # never count an unreadable process as the target.
                        continue
                    if "remote-http" in " ".join(args):
                        http_helper = child
                        break
                except psutil.NoSuchProcess:
                    # Short-lived init/config children may exit after listing.
                    # ZombieProcess also inherits NoSuchProcess on Linux.
                    continue
            if http_helper is not None:
                break
            time.sleep(0.01)
        assert http_helper is not None, "Did not observe the actual Git HTTP helper"
        started = time.monotonic()
        stdout, stderr = hook.communicate(timeout=12)
        assert time.monotonic() - started < 11
        assert hook.returncode == 1, stderr
        record = parse_jsonl_output(stdout)
        assert record and record["status"] == "failed"
        assert record["output_str"] == "git fetch failed: Timed out after 10 seconds"
        assert all(
            not child.is_running() or child.status() == psutil.STATUS_ZOMBIE
            for child in children
        )
    finally:
        if hook is not None:
            stop_owned_process(hook)
        for child in children:
            if child.is_running():
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    pass
        stop_owned_process(server)


def test_fresh_git_zip_ignores_locked_legacy_checkout_and_preserves_previous_output(
    tmp_path,
):
    """A new capture must not inherit an interrupted Git ref transaction."""
    source = tmp_path / "source.git"
    init_repo(source)
    run_git(source, "checkout", "-b", "main")
    (source / "body.txt").write_bytes(b"Original repository content\n")
    (source / "body-link.txt").symlink_to("body.txt")
    (source / "obsolete.txt").write_bytes(b"Removed by the next revision\n")
    run_git(source, "add", ".")
    run_git(source, "-c", "commit.gpgsign=false", "commit", "-m", "Original")
    original = run_git(source, "rev-parse", "HEAD")
    branch = "topic/nested-branch"
    run_git(source, "branch", branch)
    port = unused_port()
    daemon_log = tmp_path / "git-daemon.log"
    with daemon_log.open("wb") as log:
        daemon = subprocess.Popen(
            [
                "git",
                "daemon",
                "--export-all",
                "--reuseaddr",
                "--listen=127.0.0.1",
                f"--port={port}",
                f"--base-path={tmp_path}",
                str(tmp_path),
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    transaction = None
    try:
        wait_for_listener(port, daemon, daemon_log)
        snap = tmp_path / "snapshot"
        snap.mkdir()
        empty_template = tmp_path / "empty-template"
        empty_template.mkdir()
        env = {
            **os.environ,
            "SNAP_DIR": str(snap),
            "CRAWL_DIR": str(snap),
            "GIT_TIMEOUT": "10",
            "GIT_TEMPLATE_DIR": str(empty_template),
            "TMP_DIR": str(tmp_path / "runtime"),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.git://127.0.0.1:{port}/.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://archivebox.io/tests/",
        }
        command = [str(HOOK), "--url", "https://archivebox.io/tests/source.git"]
        first = subprocess.run(
            command,
            cwd=snap,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert first.returncode == 0, first.stdout + first.stderr
        first_record = parse_jsonl_output(first.stdout)
        assert first_record and first_record["status"] == "succeeded"
        output = snap / "git"
        assert not (output / ".git").exists()
        # Open a genuine interrupted legacy checkout alongside the saved archive.
        restore_repository(output, output)
        lock = output / ".git/refs/remotes/origin" / f"{branch}.lock"
        # Native Git owns and creates this lock. SIGKILL represents abrupt loss;
        # unlike the cooperative hook timeout, it cannot run Git's lock cleanup.
        transaction = subprocess.Popen(
            ["git", "-C", str(output), "update-ref", "--stdin"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert transaction.stdin is not None and transaction.stdout is not None
        transaction.stdin.write(
            f"start\nupdate refs/remotes/origin/{branch} {original} {original}\nprepare\n",
        )
        transaction.stdin.flush()
        assert transaction.stdout.readline().strip() == "start: ok"
        assert transaction.stdout.readline().strip() == "prepare: ok"
        assert lock.is_file()
        transaction.kill()
        transaction.wait(timeout=5)
        assert transaction.returncode == -signal.SIGKILL
        assert lock.is_file()

        # A failed fresh acquisition must leave even interrupted prior output
        # byte-identical; it must not delete locks or reconfigure the old repo.
        prior = {
            path.relative_to(output): path.read_bytes()
            for path in output.rglob("*")
            if path.is_file()
        }
        with socket.socket() as refused:
            refused.bind(("127.0.0.1", 0))
            failure = subprocess.run(
                [
                    str(HOOK),
                    "--url",
                    f"http://127.0.0.1:{refused.getsockname()[1]}/source.git",
                ],
                cwd=snap,
                env={**env, "NO_PROXY": "127.0.0.1"},
                capture_output=True,
                text=True,
                timeout=30,
            )
        assert failure.returncode == 1
        failed_record = parse_jsonl_output(failure.stdout)
        assert failed_record and failed_record["status"] == "failed"
        assert "git fetch failed" in failed_record["output_str"]
        assert {
            path.relative_to(output): path.read_bytes()
            for path in output.rglob("*")
            if path.is_file()
        } == prior

        # An unchanged remote can mask a leftover lock. Advance the real ref so
        # the next fetch has to publish it, and remove a formerly tracked file.
        run_git(source, "checkout", branch)
        (source / "body.txt").write_bytes(b"New default branch content\n")
        (source / "obsolete.txt").unlink()
        run_git(source, "add", "-A")
        run_git(source, "-c", "commit.gpgsign=false", "commit", "-m", "Advance")
        expected = run_git(source, "rev-parse", "HEAD")
        live_log = output / f"{HOOK.name}.{'a' * 32}.stdout.log"
        with live_log.open("w+") as log:
            inode = live_log.stat().st_ino
            result = subprocess.run(
                command,
                cwd=snap,
                env=env,
                stdout=log,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            log.flush()
            assert live_log.stat().st_ino == inode
            log.seek(0)
            stdout = log.read()
        assert result.returncode == 0, stdout + result.stderr
        record = parse_jsonl_output(stdout)
        assert record and record["status"] == "succeeded"
        restored = restore_repository(output, tmp_path / "advanced")
        run_git(restored, "fsck", "--full")
        assert (
            run_git(restored, "show", "HEAD:body.txt") == "New default branch content"
        )
        assert run_git(restored, "rev-parse", "HEAD") == expected
        assert (
            run_git(restored, "rev-parse", f"refs/remotes/origin/{branch}") == expected
        )
        assert run_git(restored, "rev-parse", "refs/remotes/origin/main") == original
        assert (restored / "body.txt").read_bytes() == (
            source / "body.txt"
        ).read_bytes()
        assert not (restored / "obsolete.txt").exists()
        assert (restored / "body-link.txt").readlink() == Path("body.txt")
        assert (restored / "body-link.txt").read_bytes() == (
            source / "body.txt"
        ).read_bytes()
        assert lock.exists()
        assert run_git(output, "rev-parse", "HEAD") == original

        # A tracked repository file now lives inside the archive and cannot
        # collide with the hook's own output metadata.
        (source / "git.jsonl").write_bytes(b"Tracked repository file\n")
        run_git(source, "add", "git.jsonl")
        run_git(
            source,
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            "Add tracked file",
        )
        capture = subprocess.run(
            command,
            cwd=snap,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert capture.returncode == 0, capture.stdout + capture.stderr
        record = parse_jsonl_output(capture.stdout)
        assert record and record["status"] == "succeeded"
        assert not (output / "git.jsonl").is_file()
        with zipfile.ZipFile(output / "repository.zip") as archive:
            assert archive.read("git.jsonl") == b"Tracked repository file\n"
    finally:
        if transaction is not None and transaction.poll() is None:
            transaction.kill()
            transaction.wait(timeout=5)
        stop_owned_process(daemon)


@pytest.mark.parametrize("linked_component", ["snapshot", "repo"])
def test_git_scratch_never_follows_a_replaced_directory(tmp_path, linked_component):
    import hashlib

    snap = tmp_path / "snapshot"
    snap.mkdir()
    runtime = tmp_path / "runtime"
    scratch = runtime / "git" / hashlib.sha256(str(snap.resolve()).encode()).hexdigest()
    outside = tmp_path / "unrelated"
    outside.mkdir()
    sentinel = outside / "preserved.txt"
    sentinel.write_bytes(b"Not this capture's scratch\n")
    link = scratch if linked_component == "snapshot" else scratch / "repo"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside, target_is_directory=True)
    with socket.socket() as refused:
        refused.bind(("127.0.0.1", 0))
        result = subprocess.run(
            [
                str(HOOK),
                "--url",
                f"http://127.0.0.1:{refused.getsockname()[1]}/source.git",
            ],
            cwd=snap,
            env={**os.environ, "SNAP_DIR": str(snap), "TMP_DIR": str(runtime)},
            capture_output=True,
            text=True,
            timeout=30,
        )
    assert result.returncode == 1, result.stdout + result.stderr
    record = parse_jsonl_output(result.stdout)
    assert record and record["status"] == "failed"
    assert "Git scratch directories must not be symlinks" in record["output_str"]
    assert link.is_symlink()
    assert list(outside.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"Not this capture's scratch\n"
